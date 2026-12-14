"""投稿キャッシュおよび時系列エンゲージメント履歴リポジトリ"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

from xcli.db.connection import Database
from xcli.models.post import Post, PostMetrics


class PostRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    def upsert_post(self, post: Post, *, record_snapshot: bool = True) -> None:
        now_iso = datetime.now(UTC).isoformat()
        with self.db.connect() as conn:
            self._upsert_in_tx(conn, post, now_iso=now_iso, record_snapshot=record_snapshot)

    def upsert_many(self, posts: list[Post], *, record_snapshot: bool = True) -> None:
        now_iso = datetime.now(UTC).isoformat()
        with self.db.connect() as conn:
            for post in posts:
                self._upsert_in_tx(conn, post, now_iso=now_iso, record_snapshot=record_snapshot)

    def _upsert_in_tx(
        self,
        conn: sqlite3.Connection,
        post: Post,
        *,
        now_iso: str,
        record_snapshot: bool,
    ) -> None:
        conn.execute(
            """
            INSERT INTO posts (
                post_id, account_id, screen_name, content, reply_to_id, quote_post_id,
                media_json, created_at, is_deleted, raw_json, cached_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(post_id) DO UPDATE SET
                screen_name = CASE WHEN excluded.screen_name != '' THEN excluded.screen_name ELSE posts.screen_name END,
                content = excluded.content,
                reply_to_id = COALESCE(excluded.reply_to_id, posts.reply_to_id),
                quote_post_id = COALESCE(excluded.quote_post_id, posts.quote_post_id),
                media_json = excluded.media_json,
                is_deleted = excluded.is_deleted,
                raw_json = COALESCE(excluded.raw_json, posts.raw_json),
                cached_at = excluded.cached_at
            """,
            (
                post.post_id,
                post.account_id,
                post.screen_name,
                post.content,
                post.reply_to_id,
                post.quote_post_id,
                json.dumps(post.media_urls, ensure_ascii=False),
                post.created_at.isoformat(),
                1 if post.is_deleted else 0,
                json.dumps(post.raw_data, ensure_ascii=False) if post.raw_data else None,
                now_iso,
            ),
        )
        if record_snapshot:
            m = post.metrics
            conn.execute(
                """
                INSERT INTO post_metrics_snapshots (
                    post_id, impression_count, like_count, retweet_count,
                    reply_count, quote_count, bookmark_count, captured_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    post.post_id,
                    m.impression_count,
                    m.like_count,
                    m.retweet_count,
                    m.reply_count,
                    m.quote_count,
                    m.bookmark_count,
                    m.captured_at.isoformat(),
                ),
            )

    def get_post(self, post_id: str) -> Post | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM posts WHERE post_id = ?",
                (post_id,),
            ).fetchone()
            if not row:
                return None
            metrics = self._fetch_latest_metrics(conn, post_id)
        return self._to_post(row, metrics)

    def list_posts(
        self,
        account_id: str,
        *,
        limit: int = 20,
        include_deleted: bool = False,
    ) -> list[Post]:
        query = "SELECT * FROM posts WHERE account_id = ?"
        params: list[object] = [account_id]
        if not include_deleted:
            query += " AND is_deleted = 0"
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)

        with self.db.connect() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
            result: list[Post] = []
            for r in rows:
                metrics = self._fetch_latest_metrics(conn, r["post_id"])
                result.append(self._to_post(r, metrics))
        return result

    def is_cache_fresh(self, account_id: str, ttl_sec: int) -> bool:
        if ttl_sec <= 0:
            return False
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT MAX(cached_at) AS latest FROM posts WHERE account_id = ? AND is_deleted = 0",
                (account_id,),
            ).fetchone()
        if not row or not row["latest"]:
            return False
        latest_dt = datetime.fromisoformat(row["latest"])
        if latest_dt.tzinfo is None:
            latest_dt = latest_dt.replace(tzinfo=UTC)
        return datetime.now(UTC) - latest_dt <= timedelta(seconds=ttl_sec)

    def mark_deleted(self, post_id: str) -> bool:
        with self.db.connect() as conn:
            cur = conn.execute(
                "UPDATE posts SET is_deleted = 1, cached_at = ? WHERE post_id = ?",
                (datetime.now(UTC).isoformat(), post_id),
            )
            return cur.rowcount > 0

    def get_latest_snapshot(self, post_id: str) -> PostMetrics | None:
        with self.db.connect() as conn:
            return self._fetch_latest_metrics(conn, post_id)

    def get_metrics_history(self, post_id: str, *, limit: int = 10) -> list[PostMetrics]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM post_metrics_snapshots
                WHERE post_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (post_id, limit),
            ).fetchall()
        return [self._to_metrics(r) for r in rows]

    def _fetch_latest_metrics(self, conn: sqlite3.Connection, post_id: str) -> PostMetrics | None:
        row = conn.execute(
            """
            SELECT * FROM post_metrics_snapshots
            WHERE post_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (post_id,),
        ).fetchone()
        return self._to_metrics(row) if row else None

    @staticmethod
    def _to_metrics(row: sqlite3.Row) -> PostMetrics:
        return PostMetrics(
            impression_count=int(row["impression_count"]),
            like_count=int(row["like_count"]),
            retweet_count=int(row["retweet_count"]),
            reply_count=int(row["reply_count"]),
            quote_count=int(row["quote_count"]),
            bookmark_count=int(row["bookmark_count"]),
            captured_at=datetime.fromisoformat(row["captured_at"]),
        )

    @staticmethod
    def _to_post(row: sqlite3.Row, metrics: PostMetrics | None) -> Post:
        return Post(
            post_id=row["post_id"],
            account_id=row["account_id"],
            screen_name=row["screen_name"] or "",
            content=row["content"],
            reply_to_id=row["reply_to_id"],
            quote_post_id=row["quote_post_id"],
            media_urls=json.loads(row["media_json"]) if row["media_json"] else [],
            created_at=datetime.fromisoformat(row["created_at"]),
            is_deleted=bool(row["is_deleted"]),
            metrics=metrics or PostMetrics(),
            raw_data=json.loads(row["raw_json"]) if row["raw_json"] else None,
            cached_at=datetime.fromisoformat(row["cached_at"]),
        )
