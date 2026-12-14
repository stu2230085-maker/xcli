"""サーキットブレーカー状態・リクエスト時刻のプロセス間永続化リポジトリ"""

from __future__ import annotations

from datetime import datetime

from xcli.db.connection import Database
from xcli.models.draft import GuardState


class GuardRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    def get(self, account_id: str) -> GuardState:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM guard_states WHERE account_id = ?",
                (account_id,),
            ).fetchone()
        if not row:
            return GuardState(account_id=account_id)
        return GuardState(
            account_id=row["account_id"],
            circuit_status=row["circuit_status"],
            trip_reason=row["trip_reason"],
            cooldown_until=datetime.fromisoformat(row["cooldown_until"])
            if row["cooldown_until"]
            else None,
            last_request_at=datetime.fromisoformat(row["last_request_at"])
            if row["last_request_at"]
            else None,
            last_write_at=datetime.fromisoformat(row["last_write_at"])
            if row["last_write_at"]
            else None,
            consecutive_errors=int(row["consecutive_errors"]),
        )

    def save(self, state: GuardState) -> None:
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO guard_states (
                    account_id, circuit_status, trip_reason, cooldown_until,
                    last_request_at, last_write_at, consecutive_errors
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    circuit_status = excluded.circuit_status,
                    trip_reason = excluded.trip_reason,
                    cooldown_until = excluded.cooldown_until,
                    last_request_at = excluded.last_request_at,
                    last_write_at = excluded.last_write_at,
                    consecutive_errors = excluded.consecutive_errors
                """,
                (
                    state.account_id,
                    state.circuit_status,
                    state.trip_reason,
                    state.cooldown_until.isoformat() if state.cooldown_until else None,
                    state.last_request_at.isoformat() if state.last_request_at else None,
                    state.last_write_at.isoformat() if state.last_write_at else None,
                    state.consecutive_errors,
                ),
            )
