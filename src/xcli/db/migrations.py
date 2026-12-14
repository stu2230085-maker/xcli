"""SQLiteマイグレーション管理 (PRAGMA user_version ベース)"""

from __future__ import annotations

import sqlite3

MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS accounts (
            account_id TEXT PRIMARY KEY,
            screen_name TEXT NOT NULL,
            display_name TEXT NOT NULL DEFAULT '',
            user_agent TEXT,
            is_default INTEGER NOT NULL DEFAULT 1,
            verified_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS posts (
            post_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            screen_name TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL,
            reply_to_id TEXT,
            quote_post_id TEXT,
            media_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            is_deleted INTEGER NOT NULL DEFAULT 0,
            raw_json TEXT,
            cached_at TEXT NOT NULL,
            FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_posts_account_created
            ON posts(account_id, is_deleted, created_at DESC);

        CREATE TABLE IF NOT EXISTS post_metrics_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id TEXT NOT NULL,
            impression_count INTEGER NOT NULL DEFAULT 0,
            like_count INTEGER NOT NULL DEFAULT 0,
            retweet_count INTEGER NOT NULL DEFAULT 0,
            reply_count INTEGER NOT NULL DEFAULT 0,
            quote_count INTEGER NOT NULL DEFAULT 0,
            bookmark_count INTEGER NOT NULL DEFAULT 0,
            captured_at TEXT NOT NULL,
            FOREIGN KEY (post_id) REFERENCES posts(post_id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_metrics_post_captured
            ON post_metrics_snapshots(post_id, id DESC);

        CREATE TABLE IF NOT EXISTS drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT NOT NULL,
            content TEXT NOT NULL,
            reply_to_id TEXT,
            quote_post_id TEXT,
            media_paths_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'draft',
            published_post_id TEXT,
            note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_drafts_account_status
            ON drafts(account_id, status, updated_at DESC);

        CREATE TABLE IF NOT EXISTS guard_states (
            account_id TEXT PRIMARY KEY,
            circuit_status TEXT NOT NULL DEFAULT 'CLOSED',
            trip_reason TEXT,
            cooldown_until TEXT,
            last_request_at TEXT,
            last_write_at TEXT,
            consecutive_errors INTEGER NOT NULL DEFAULT 0
        );
        """,
    ),
]


def run_migrations(conn: sqlite3.Connection) -> None:
    """未適用のスキーママイグレーションを順番に適用する"""
    row = conn.execute("PRAGMA user_version;").fetchone()
    current_version = int(row[0]) if row else 0

    for version, sql in MIGRATIONS:
        if version > current_version:
            with conn:
                conn.executescript(sql)
                conn.execute(f"PRAGMA user_version = {version};")
