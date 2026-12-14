"""リポジトリ外データ領域 (~/.xcli/) と config.toml の管理"""

from __future__ import annotations

import contextlib
import os
import stat
import tomllib
from pathlib import Path
from typing import Literal

import tomli_w
from pydantic import BaseModel, Field

from xcli.core.exceptions import ConfigError

DEFAULT_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/133.0.0.0 Safari/537.36"
)


class SafetyConfig(BaseModel):
    """レート制限・ジッター・サーキットブレーカー設定"""

    enabled: bool = True
    read_jitter_min_sec: float = Field(default=1.2, ge=0.0)
    read_jitter_max_sec: float = Field(default=3.5, ge=0.0)
    write_jitter_min_sec: float = Field(default=3.0, ge=0.0)
    write_jitter_max_sec: float = Field(default=7.5, ge=0.0)
    default_cooldown_minutes: int = Field(default=15, ge=1)


class CacheConfig(BaseModel):
    """ローカルSQLiteキャッシュ設定"""

    list_ttl_sec: int = Field(default=300, ge=0)


class AuthConfig(BaseModel):
    """認証プロバイダ・ストレージ設定"""

    default_provider: Literal["cdp", "playwright", "manual"] = "cdp"
    storage_backend: Literal["auto", "keyring", "file"] = "auto"
    cdp_timeout_sec: int = Field(default=300, ge=10)
    preferred_browser: Literal["auto", "edge", "chrome"] = "auto"


class ClientConfig(BaseModel):
    """通信バックエンド設定"""

    backend: Literal["curl_gql", "twikit", "playwright"] = "curl_gql"
    impersonate: str = "chrome"
    timeout_sec: float = Field(default=20.0, gt=0.0)
    default_user_agent: str = DEFAULT_CHROME_UA


McpMode = Literal["read-only", "draft-only", "full"]

DEFAULT_TRUSTED_REDIRECT_HOSTS = [
    "oauth-redirect.googleusercontent.com",
    "gemini.google.com",
]


class McpConfig(BaseModel):
    """Web版Gemini等向け 単一プロセス OAuth 2.1 + MCP Streamable HTTP サーバー設定"""

    listen_host: str = "127.0.0.1"
    listen_port: int = Field(default=8020, ge=1, le=65535)
    public_url: str | None = None
    mode: McpMode = "draft-only"
    allow_delete: bool = False
    access_ttl_sec: int = Field(default=30 * 86400, ge=60)
    refresh_ttl_sec: int = Field(default=0, ge=0)  # 0 = 無期限
    refresh_rotate: bool = False
    owner_cookie_ttl_sec: int = Field(default=30 * 86400, ge=60)
    trusted_redirect_hosts: list[str] = Field(
        default_factory=lambda: list(DEFAULT_TRUSTED_REDIRECT_HOSTS)
    )
    auth_fail_window_sec: int = Field(default=300, ge=10)
    auth_fail_max: int = Field(default=5, ge=1)
    dcr_window_sec: int = Field(default=3600, ge=10)
    dcr_max_per_window: int = Field(default=30, ge=1)
    dcr_max_clients: int = Field(default=200, ge=1)


class AppConfig(BaseModel):
    """~/.xcli/config.toml 全体スキーマ（機密情報は一切含めない）"""

    active_account_id: str | None = None
    client: ClientConfig = Field(default_factory=ClientConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)
    mcp: McpConfig = Field(default_factory=McpConfig)


def get_app_dir() -> Path:
    """データ保存先ディレクトリを取得（デフォルト: ~/.xcli、環境変数 XCLI_HOME で上書き可）

    セキュリティ上、カレントリポジトリ配下が指定された場合は警告・拒否できるように分離する。
    """
    override = os.environ.get("XCLI_HOME")
    app_dir = Path(override).expanduser().resolve() if override else (Path.home() / ".xcli").resolve()

    app_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(app_dir, stat.S_IRWXU)  # 0700
    return app_dir


def get_config_path(app_dir: Path | None = None) -> Path:
    return (app_dir or get_app_dir()) / "config.toml"


def get_db_path(app_dir: Path | None = None) -> Path:
    return (app_dir or get_app_dir()) / "xcli.db"


def get_browser_profile_dir(app_dir: Path | None = None) -> Path:
    profile_dir = (app_dir or get_app_dir()) / "browser-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    return profile_dir


def get_gql_cache_path(app_dir: Path | None = None) -> Path:
    return (app_dir or get_app_dir()) / "gql_endpoints.json"


def get_mcp_dir(app_dir: Path | None = None) -> Path:
    mcp_dir = (app_dir or get_app_dir()) / "mcp"
    mcp_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(mcp_dir, stat.S_IRWXU)  # 0700
    return mcp_dir


def load_config(app_dir: Path | None = None) -> AppConfig:
    """config.toml を読み込む。未作成時はデフォルト設定で自動生成する。"""
    cfg_path = get_config_path(app_dir)
    if not cfg_path.exists():
        cfg = AppConfig()
        save_config(cfg, app_dir)
        return cfg

    try:
        with cfg_path.open("rb") as f:
            raw = tomllib.load(f)
        return AppConfig.model_validate(raw)
    except Exception as exc:
        raise ConfigError(f"設定ファイルの読み込みに失敗しました ({cfg_path}): {exc}") from exc


def save_config(config: AppConfig, app_dir: Path | None = None) -> Path:
    """config.toml を保存する（NoneフィールドはTOML仕様に合わせて除外）。"""
    cfg_path = get_config_path(app_dir)
    data = config.model_dump(exclude_none=True)
    with cfg_path.open("wb") as f:
        tomli_w.dump(data, f)
    return cfg_path
