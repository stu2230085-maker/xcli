"""アプリケーションコンテキスト（DIコンテナ）"""

from __future__ import annotations

from pathlib import Path

from xcli.auth.store import CredentialStore
from xcli.clients.factory import create_guarded_client
from xcli.clients.guarded import GuardedXClient
from xcli.core.config import AppConfig, get_app_dir, get_db_path, load_config, save_config
from xcli.db.connection import Database
from xcli.db.repositories import (
    AccountRepository,
    DraftRepository,
    GuardRepository,
    PostRepository,
)
from xcli.models.auth import CookieCredentials


class AppContext:
    """設定・SQLiteリポジトリ・認証ストアを束ねる実行コンテキスト"""

    def __init__(
        self,
        *,
        app_dir: Path | None = None,
        account_override: str | None = None,
        backend_override: str | None = None,
    ) -> None:
        self.app_dir = app_dir or get_app_dir()
        self.config: AppConfig = load_config(self.app_dir)
        self.account_override = account_override
        self.backend_override = backend_override

        self.db = Database(get_db_path(self.app_dir))
        self.accounts = AccountRepository(self.db)
        self.posts = PostRepository(self.db)
        self.drafts = DraftRepository(self.db)
        self.guards = GuardRepository(self.db)
        self.cred_store = CredentialStore(
            app_dir=self.app_dir,
            backend_mode=self.config.auth.storage_backend,
        )

    def save_config(self) -> None:
        save_config(self.config, self.app_dir)

    def build_guarded_client(
        self,
        account_id: str,
        credentials: CookieCredentials,
    ) -> GuardedXClient:
        return create_guarded_client(
            account_id=account_id,
            credentials=credentials,
            config=self.config,
            guard_repo=self.guards,
            backend_override=self.backend_override,
        )
