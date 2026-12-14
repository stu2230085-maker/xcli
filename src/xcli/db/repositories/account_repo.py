"""アカウント情報リポジトリ"""

from __future__ import annotations

from datetime import datetime

from xcli.db.connection import Database
from xcli.models.auth import AccountInfo


class AccountRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    def upsert(self, account: AccountInfo) -> None:
        with self.db.connect() as conn:
            if account.is_default:
                conn.execute("UPDATE accounts SET is_default = 0 WHERE account_id != ?", (account.account_id,))
            conn.execute(
                """
                INSERT INTO accounts (account_id, screen_name, display_name, user_agent, is_default, verified_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    screen_name = excluded.screen_name,
                    display_name = excluded.display_name,
                    user_agent = COALESCE(excluded.user_agent, accounts.user_agent),
                    is_default = excluded.is_default,
                    verified_at = excluded.verified_at
                """,
                (
                    account.account_id,
                    account.screen_name,
                    account.display_name,
                    account.user_agent,
                    1 if account.is_default else 0,
                    account.verified_at.isoformat(),
                ),
            )

    def get(self, account_id: str) -> AccountInfo | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM accounts WHERE account_id = ?",
                (account_id,),
            ).fetchone()
        return self._to_model(row) if row else None

    def get_default(self) -> AccountInfo | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM accounts ORDER BY is_default DESC, verified_at DESC LIMIT 1"
            ).fetchone()
        return self._to_model(row) if row else None

    def list_all(self) -> list[AccountInfo]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM accounts ORDER BY is_default DESC, verified_at DESC"
            ).fetchall()
        return [self._to_model(r) for r in rows]

    def delete(self, account_id: str) -> bool:
        with self.db.connect() as conn:
            cur = conn.execute("DELETE FROM accounts WHERE account_id = ?", (account_id,))
            return cur.rowcount > 0

    @staticmethod
    def _to_model(row: object) -> AccountInfo:
        r = row  # sqlite3.Row
        return AccountInfo(
            account_id=r["account_id"],  # type: ignore[index]
            screen_name=r["screen_name"],  # type: ignore[index]
            display_name=r["display_name"],  # type: ignore[index]
            user_agent=r["user_agent"],  # type: ignore[index]
            is_default=bool(r["is_default"]),  # type: ignore[index]
            verified_at=datetime.fromisoformat(r["verified_at"]),  # type: ignore[index]
        )
