#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

DEFAULT_DB_PATH = "data/outlook_accounts.db"
RESETTABLE_STATUSES = {"available", "cooldown", "used", "frozen", "retired", "out-of-pool"}


def _connect(db_path: str) -> sqlite3.Connection:
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"数据库不存在: {db_path}")
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z"


def _claimed_caller_id(claimed_by: str | None) -> str:
    if not claimed_by:
        return ""
    return str(claimed_by).split(":", 1)[0]


def _normalize_pool_status(value: Any) -> str:
    return str(value or "NULL")


def _claimable_for_usage(row: dict[str, Any]) -> str:
    if row.get("account_status") != "active":
        return "no:account_status"
    if row.get("pool_status") != "available":
        return f"no:{_normalize_pool_status(row.get('pool_status'))}"
    if int(row.get("success_count") or 0) > 0:
        return "no:success_record"
    return "yes"


def _query_usage_rows(conn: sqlite3.Connection, project_key: str, caller_id: str | None) -> list[dict[str, Any]]:
    params: list[Any] = [project_key]
    caller_sql = ""
    if caller_id:
        caller_sql = "AND apu.consumer_key = ?"
        params.append(caller_id)

    rows = conn.execute(
        f"""
        SELECT
            apu.account_id,
            a.email,
            a.status AS account_status,
            a.pool_status,
            a.provider,
            a.account_type,
            a.claimed_by,
            a.claimed_project_key,
            a.claimed_at,
            a.lease_expires_at,
            a.last_result,
            apu.consumer_key AS caller_id,
            apu.project_key,
            apu.first_claimed_at,
            apu.last_claimed_at,
            apu.first_success_at,
            apu.last_success_at,
            apu.success_count,
            'usage' AS source
        FROM account_project_usage apu
        JOIN accounts a ON a.id = apu.account_id
        WHERE apu.project_key = ?
        {caller_sql}
        ORDER BY apu.last_claimed_at DESC, apu.account_id DESC
        """,
        params,
    ).fetchall()
    return [dict(row) for row in rows]


def _query_active_claim_rows(conn: sqlite3.Connection, project_key: str, caller_id: str | None) -> list[dict[str, Any]]:
    params: list[Any] = [project_key]
    caller_filter = ""
    if caller_id:
        caller_filter = "AND a.claimed_by LIKE ?"
        params.append(f"{caller_id}:%")

    rows = conn.execute(
        f"""
        SELECT
            a.id AS account_id,
            a.email,
            a.status AS account_status,
            a.pool_status,
            a.provider,
            a.account_type,
            a.claimed_by,
            a.claimed_project_key,
            a.claimed_at,
            a.lease_expires_at,
            a.last_result
        FROM accounts a
        WHERE a.claimed_project_key = ?
        {caller_filter}
        ORDER BY a.claimed_at DESC, a.id DESC
        """,
        params,
    ).fetchall()

    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item.update(
            {
                "caller_id": _claimed_caller_id(item.get("claimed_by")),
                "project_key": project_key,
                "first_claimed_at": "",
                "last_claimed_at": item.get("claimed_at") or "",
                "first_success_at": "",
                "last_success_at": "",
                "success_count": 0,
                "source": "active_claim",
            }
        )
        result.append(item)
    return result


def list_project_rows(conn: sqlite3.Connection, project_key: str, caller_id: str | None = None) -> list[dict[str, Any]]:
    rows = _query_usage_rows(conn, project_key, caller_id)
    seen = {(row["account_id"], row["caller_id"], row["project_key"]) for row in rows}
    for row in _query_active_claim_rows(conn, project_key, caller_id):
        key = (row["account_id"], row["caller_id"], row["project_key"])
        if key not in seen:
            rows.append(row)
            seen.add(key)

    for row in rows:
        row["claimable_for_same_caller_project"] = _claimable_for_usage(row)
    rows.sort(key=lambda item: str(item.get("last_claimed_at") or item.get("claimed_at") or ""), reverse=True)
    return rows


def _filter_rows(
    rows: Iterable[dict[str, Any]],
    *,
    only_success: bool = False,
    only_status: str | None = None,
    account_ids: set[int] | None = None,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for row in rows:
        if only_success and int(row.get("success_count") or 0) <= 0:
            continue
        if only_status is not None and _normalize_pool_status(row.get("pool_status")) != only_status:
            continue
        if account_ids is not None and int(row["account_id"]) not in account_ids:
            continue
        result.append(row)
    return result


def _account_ids(rows: Iterable[dict[str, Any]]) -> list[int]:
    return sorted({int(row["account_id"]) for row in rows})


def reset_project_accounts(
    conn: sqlite3.Connection,
    *,
    project_key: str,
    caller_id: str | None,
    target_status: str,
    clear_success: bool,
    only_success: bool,
    only_status: str | None,
    account_ids: set[int] | None,
    yes: bool,
) -> dict[str, Any]:
    if target_status not in RESETTABLE_STATUSES:
        raise ValueError(f"target_status 只能是: {', '.join(sorted(RESETTABLE_STATUSES))}")

    rows = _filter_rows(
        list_project_rows(conn, project_key, caller_id),
        only_success=only_success,
        only_status=only_status,
        account_ids=account_ids,
    )
    ids = _account_ids(rows)
    result = {
        "project_key": project_key,
        "caller_id": caller_id or "",
        "matched_accounts": len(ids),
        "target_status": target_status,
        "clear_success": clear_success,
        "dry_run": not yes,
        "account_ids": ids,
    }
    if not yes or not ids:
        return result

    now = _utc_now()
    pool_status: str | None = None if target_status == "out-of-pool" else target_status
    placeholders = ",".join("?" for _ in ids)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            f"""
            UPDATE accounts
            SET
                pool_status = ?,
                claimed_by = NULL,
                claimed_at = NULL,
                lease_expires_at = NULL,
                claim_token = NULL,
                claimed_project_key = NULL,
                updated_at = ?
            WHERE id IN ({placeholders})
            """,
            [pool_status, now, *ids],
        )

        if clear_success:
            params: list[Any] = [project_key, *ids]
            caller_sql = ""
            if caller_id:
                caller_sql = "AND consumer_key = ?"
                params.append(caller_id)
            conn.execute(
                f"""
                UPDATE account_project_usage
                SET
                    first_success_at = NULL,
                    last_success_at = NULL,
                    success_count = 0
                WHERE project_key = ?
                  AND account_id IN ({placeholders})
                  {caller_sql}
                """,
                params,
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return result


def _display_columns(verbose: bool) -> list[str]:
    base = [
        "account_id",
        "email",
        "pool_status",
        "account_status",
        "caller_id",
        "project_key",
        "success_count",
        "claimable_for_same_caller_project",
        "last_claimed_at",
        "last_success_at",
    ]
    if verbose:
        base.extend(["provider", "account_type", "claimed_by", "claimed_project_key", "claimed_at", "lease_expires_at", "last_result", "source"])
    return base


def _print_table(rows: list[dict[str, Any]], columns: Sequence[str]) -> None:
    if not rows:
        print("没有匹配记录。")
        return
    values = [[str(row.get(col) or "") for col in columns] for row in rows]
    widths = [len(col) for col in columns]
    for line in values:
        for index, value in enumerate(line):
            widths[index] = min(max(widths[index], len(value)), 42)

    def crop(value: str, width: int) -> str:
        return value if len(value) <= width else value[: width - 1] + "…"

    print("  ".join(col.ljust(widths[index]) for index, col in enumerate(columns)))
    print("  ".join("-" * width for width in widths))
    for line in values:
        print("  ".join(crop(value, widths[index]).ljust(widths[index]) for index, value in enumerate(line)))


def print_rows(rows: list[dict[str, Any]], *, output: str, verbose: bool) -> None:
    columns = _display_columns(verbose)
    if output == "json":
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    if output == "csv":
        writer = csv.DictWriter(sys.stdout, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return
    _print_table(rows, columns)


def _parse_account_ids(raw: str | None) -> set[int] | None:
    if not raw:
        return None
    result: set[int] = set()
    for item in raw.split(","):
        value = item.strip()
        if not value:
            continue
        result.add(int(value))
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="查看或重置 project_key 维度下的邮箱池状态")
    parser.add_argument("--db", default=os.getenv("DATABASE_PATH", DEFAULT_DB_PATH), help=f"SQLite 数据库路径，默认 {DEFAULT_DB_PATH}")
    sub = parser.add_subparsers(dest="command", required=True)

    list_parser = sub.add_parser("list", help="查看 project_key 下的邮箱状态")
    list_parser.add_argument("project_key")
    list_parser.add_argument("--caller-id", default=None, help="只查看指定 caller_id/consumer_key")
    list_parser.add_argument("--only-success", action="store_true", help="只显示 success_count > 0 的记录")
    list_parser.add_argument("--status", dest="only_status", default=None, help="只显示指定 pool_status；池外用 NULL")
    list_parser.add_argument("--account-ids", default=None, help="只显示指定账号 ID，逗号分隔")
    list_parser.add_argument("--output", choices=["table", "json", "csv"], default="table")
    list_parser.add_argument("--verbose", action="store_true", help="显示 claim 上下文等更多字段")

    reset_parser = sub.add_parser("reset", help="快速重置 project_key 匹配账号的池状态")
    reset_parser.add_argument("project_key")
    reset_parser.add_argument("--caller-id", default=None, help="只重置指定 caller_id/consumer_key")
    reset_parser.add_argument("--to", dest="target_status", choices=sorted(RESETTABLE_STATUSES), default="available")
    reset_parser.add_argument("--clear-success", action="store_true", help="同时清空该 project/caller 的 success_count，允许同组合重新认领")
    reset_parser.add_argument("--only-success", action="store_true", help="只重置 success_count > 0 的记录")
    reset_parser.add_argument("--status", dest="only_status", default=None, help="只重置指定 pool_status；池外用 NULL")
    reset_parser.add_argument("--account-ids", default=None, help="只重置指定账号 ID，逗号分隔")
    reset_parser.add_argument("--yes", action="store_true", help="确认执行写操作；不加时只预览")
    reset_parser.add_argument("--verbose", action="store_true", help="重置前显示匹配明细")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        account_ids = _parse_account_ids(getattr(args, "account_ids", None))
        with _connect(args.db) as conn:
            if args.command == "list":
                rows = _filter_rows(
                    list_project_rows(conn, args.project_key, args.caller_id),
                    only_success=args.only_success,
                    only_status=args.only_status,
                    account_ids=account_ids,
                )
                print_rows(rows, output=args.output, verbose=args.verbose)
                return 0

            if args.command == "reset":
                rows = _filter_rows(
                    list_project_rows(conn, args.project_key, args.caller_id),
                    only_success=args.only_success,
                    only_status=args.only_status,
                    account_ids=account_ids,
                )
                if args.verbose:
                    print_rows(rows, output="table", verbose=True)
                    print()
                result = reset_project_accounts(
                    conn,
                    project_key=args.project_key,
                    caller_id=args.caller_id,
                    target_status=args.target_status,
                    clear_success=args.clear_success,
                    only_success=args.only_success,
                    only_status=args.only_status,
                    account_ids=account_ids,
                    yes=args.yes,
                )
                action = "已执行" if args.yes else "预览"
                print(
                    f"{action}: project_key={result['project_key']} caller_id={result['caller_id'] or '*'} "
                    f"matched_accounts={result['matched_accounts']} target_status={result['target_status']} "
                    f"clear_success={result['clear_success']}"
                )
                if not args.yes:
                    print("未修改数据库；确认无误后追加 --yes 执行。")
                return 0
    except (FileNotFoundError, sqlite3.Error, ValueError) as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
