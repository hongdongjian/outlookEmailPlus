from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

import pool_project_key_tool as tool


class PoolProjectKeyToolTests(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(prefix="pool_project_key_", suffix=".db")
        os.close(fd)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self._create_schema()

    def tearDown(self):
        self.conn.close()
        os.unlink(self.db_path)

    def _create_schema(self):
        self.conn.executescript(
            """
            CREATE TABLE accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL,
                status TEXT DEFAULT 'active',
                pool_status TEXT,
                provider TEXT DEFAULT 'outlook',
                account_type TEXT DEFAULT 'outlook',
                claimed_by TEXT,
                claimed_at TEXT,
                lease_expires_at TEXT,
                claim_token TEXT,
                claimed_project_key TEXT,
                last_result TEXT,
                last_result_detail TEXT,
                created_at TEXT,
                updated_at TEXT
            );
            CREATE TABLE account_project_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                consumer_key TEXT NOT NULL,
                project_key TEXT NOT NULL,
                first_claimed_at TEXT NOT NULL,
                last_claimed_at TEXT NOT NULL,
                first_success_at TEXT,
                last_success_at TEXT,
                success_count INTEGER NOT NULL DEFAULT 0,
                UNIQUE(account_id, consumer_key, project_key)
            );
            """
        )
        self.conn.commit()

    def _account(self, email: str, pool_status: str = "available", **extra):
        columns = ["email", "pool_status", *extra.keys()]
        values = [email, pool_status, *extra.values()]
        placeholders = ",".join("?" for _ in values)
        cursor = self.conn.execute(
            f"INSERT INTO accounts ({','.join(columns)}) VALUES ({placeholders})",
            values,
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def _usage(self, account_id: int, *, caller_id: str = "bot", project_key: str = "gpt", success_count: int = 0):
        self.conn.execute(
            """
            INSERT INTO account_project_usage (
                account_id, consumer_key, project_key,
                first_claimed_at, last_claimed_at, first_success_at, last_success_at, success_count
            )
            VALUES (?, ?, ?, '2026-05-01T00:00:00Z', '2026-05-02T00:00:00Z',
                    '2026-05-02T00:00:00Z', '2026-05-02T00:00:00Z', ?)
            """,
            (account_id, caller_id, project_key, success_count),
        )
        self.conn.commit()

    def test_list_project_rows_reports_claimability(self):
        used_id = self._account("used@example.com", pool_status="available")
        self._usage(used_id, success_count=1)
        fresh_id = self._account("fresh@example.com", pool_status="available")
        self._usage(fresh_id, success_count=0)

        rows = tool.list_project_rows(self.conn, "gpt", "bot")
        by_email = {row["email"]: row for row in rows}

        self.assertEqual(by_email["used@example.com"]["claimable_for_same_caller_project"], "no:success_record")
        self.assertEqual(by_email["fresh@example.com"]["claimable_for_same_caller_project"], "yes")

    def test_list_project_rows_includes_active_claim_without_usage_row(self):
        self._account(
            "claimed@example.com",
            pool_status="claimed",
            claimed_by="bot:task-1",
            claimed_project_key="gpt",
            claimed_at="2026-05-03T00:00:00Z",
            lease_expires_at="2026-05-03T00:10:00Z",
        )

        rows = tool.list_project_rows(self.conn, "gpt", "bot")

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["email"], "claimed@example.com")
        self.assertEqual(rows[0]["source"], "active_claim")

    def test_reset_without_yes_is_dry_run(self):
        account_id = self._account("cooldown@example.com", pool_status="cooldown")
        self._usage(account_id, success_count=1)

        result = tool.reset_project_accounts(
            self.conn,
            project_key="gpt",
            caller_id="bot",
            target_status="available",
            clear_success=True,
            only_success=False,
            only_status=None,
            account_ids=None,
            yes=False,
        )

        row = self.conn.execute("SELECT pool_status FROM accounts WHERE id = ?", (account_id,)).fetchone()
        usage = self.conn.execute("SELECT success_count FROM account_project_usage WHERE account_id = ?", (account_id,)).fetchone()
        self.assertTrue(result["dry_run"])
        self.assertEqual(row["pool_status"], "cooldown")
        self.assertEqual(usage["success_count"], 1)

    def test_reset_to_available_clears_claim_context_and_success(self):
        account_id = self._account(
            "claimed@example.com",
            pool_status="claimed",
            claimed_by="bot:task-1",
            claimed_project_key="gpt",
            claim_token="clm_test",
            claimed_at="2026-05-03T00:00:00Z",
            lease_expires_at="2026-05-03T00:10:00Z",
        )
        self._usage(account_id, success_count=1)

        result = tool.reset_project_accounts(
            self.conn,
            project_key="gpt",
            caller_id="bot",
            target_status="available",
            clear_success=True,
            only_success=False,
            only_status=None,
            account_ids=None,
            yes=True,
        )

        row = self.conn.execute(
            "SELECT pool_status, claimed_by, claimed_project_key, claim_token FROM accounts WHERE id = ?",
            (account_id,),
        ).fetchone()
        usage = self.conn.execute(
            "SELECT success_count, first_success_at, last_success_at FROM account_project_usage WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        self.assertFalse(result["dry_run"])
        self.assertEqual(row["pool_status"], "available")
        self.assertIsNone(row["claimed_by"])
        self.assertIsNone(row["claimed_project_key"])
        self.assertIsNone(row["claim_token"])
        self.assertEqual(usage["success_count"], 0)
        self.assertIsNone(usage["first_success_at"])
        self.assertIsNone(usage["last_success_at"])


if __name__ == "__main__":
    unittest.main()
