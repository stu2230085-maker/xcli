"""ローカル下書き（Draft）リポジトリ"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

from xcli.db.connection import Database
from xcli.models.draft import Draft, DraftStatus


class DraftRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    def create(self, draft: Draft) -> Draft:
        now_iso = datetime.now(UTC).isoformat()
        with self.db.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO drafts (
                    account_id, content, reply_to_id, quote_post_id,
                    media_paths_json, status, published_post_id, note,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft.account_id,
                    draft.content,
                    draft.reply_to_id,
                    draft.quote_post_id,
                    json.dumps(draft.media_paths, ensure_ascii=False),
                    draft.status,
                    draft.published_post_id,
                    draft.note,
                    now_iso,
                    now_iso,
                ),
            )
            draft_id = int(cur.lastrowid)  # type: ignore[arg-type]
        fetched = self.get(draft_id)
        assert fetched is not None
        return fetched

    def get(self, draft_id: int) -> Draft | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
        return self._to_model(row) if row else None

    def list_by_account(
        self,
        account_id: str,
        *,
        status: DraftStatus | None = None,
        limit: int = 50,
    ) -> list[Draft]:
        query = "SELECT * FROM drafts WHERE account_id = ?"
        params: list[object] = [account_id]
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY updated_at DESC, id DESC LIMIT ?"
        params.append(limit)
        with self.db.connect() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
        return [self._to_model(r) for r in rows]

    def update_content(
        self,
        draft_id: int,
        *,
        content: str,
        note: str | None = None,
        media_paths: list[str] | None = None,
    ) -> Draft | None:
        existing = self.get(draft_id)
        if not existing:
            return None
        now_iso = datetime.now(UTC).isoformat()
        new_note = existing.note if note is None else note
        new_media = existing.media_paths if media_paths is None else media_paths
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE drafts
                SET content = ?, note = ?, media_paths_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    content,
                    new_note,
                    json.dumps(new_media, ensure_ascii=False),
                    now_iso,
                    draft_id,
                ),
            )
        return self.get(draft_id)

    def mark_status(
        self,
        draft_id: int,
        status: DraftStatus,
        *,
        published_post_id: str | None = None,
    ) -> Draft | None:
        now_iso = datetime.now(UTC).isoformat()
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE drafts
                SET status = ?, published_post_id = COALESCE(?, published_post_id), updated_at = ?
                WHERE id = ?
                """,
                (status, published_post_id, now_iso, draft_id),
            )
        return self.get(draft_id)

    def delete(self, draft_id: int) -> bool:
        with self.db.connect() as conn:
            cur = conn.execute("DELETE FROM drafts WHERE id = ?", (draft_id,))
            return cur.rowcount > 0

    @staticmethod
    def _to_model(row: sqlite3.Row) -> Draft:
        return Draft(
            id=int(row["id"]),
            account_id=row["account_id"],
            content=row["content"],
            reply_to_id=row["reply_to_id"],
            quote_post_id=row["quote_post_id"],
            media_paths=json.loads(row["media_paths_json"]) if row["media_paths_json"] else [],
            status=row["status"],
            published_post_id=row["published_post_id"],
            note=row["note"] or "",
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )
