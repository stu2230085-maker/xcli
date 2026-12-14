"""設定に応じた通信バックエンドの遅延インポート生成ファクトリ"""

from __future__ import annotations

from xcli.clients.guarded import GuardedXClient
from xcli.clients.protocol import XClientProtocol
from xcli.core.config import AppConfig
from xcli.core.exceptions import ConfigError
from xcli.core.safety import SafetyGuard
from xcli.db.repositories.guard_repo import GuardRepository
from xcli.models.auth import CookieCredentials


def create_raw_client(
    credentials: CookieCredentials,
    config: AppConfig,
    *,
    backend_override: str | None = None,
) -> XClientProtocol:
    """重たい通信ライブラリは必要になった瞬間にのみ遅延インポートし、CLI起動速度を保つ"""
    backend = backend_override or config.client.backend

    if backend == "curl_gql":
        from xcli.clients.curl_gql.client import CurlCffiGraphQLClient

        return CurlCffiGraphQLClient(credentials, config.client)

    if backend == "twikit":
        from xcli.clients.twikit_client import TwikitAdapterClient

        return TwikitAdapterClient(credentials, config.client)

    if backend == "playwright":
        from xcli.clients.playwright_client import PlaywrightBackendClient

        return PlaywrightBackendClient(credentials, config.client)

    raise ConfigError(f"未対応の通信バックエンドが指定されています: {backend}")


def create_guarded_client(
    *,
    account_id: str,
    credentials: CookieCredentials,
    config: AppConfig,
    guard_repo: GuardRepository,
    backend_override: str | None = None,
) -> GuardedXClient:
    """SafetyGuard（ジッター＋サーキットブレーカー）を装着した安全なクライアントを生成する"""
    inner = create_raw_client(credentials, config, backend_override=backend_override)
    guard = SafetyGuard(
        account_id=account_id,
        repo=guard_repo,
        config=config.safety,
    )
    return GuardedXClient(inner, guard)
