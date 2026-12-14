"""SQLiteコネクション管理（WALモード・外部キー制約有効化）"""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from xcli.core.config import get_db_path
from xcli.db.migrations import run_migrations


class Database:
    """ローカルSQLiteデータベース接続ファサード"""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or get_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialized = False

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        conn = self._open_raw()
        try:
            run_migrations(conn)
        finally:
            conn.close()
        if os.name != "nt" and self.db_path.exists():
            from contextlib import suppress

            with suppress(OSError):
                os.chmod(self.db_path, stat.S_IRUSR | stat.S_IWUSR)  # 0600
        self._initialized = True

    def _open_raw(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        return conn

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self._ensure_initialized()
        conn = self._open_raw()
        try:
            with conn:
                yield conn
        finally:
            conn.close()
