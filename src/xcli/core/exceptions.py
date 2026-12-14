"""xcli 共通ドメイン例外階層"""

from __future__ import annotations

from datetime import datetime


class XCliError(Exception):
    """xcli の基底例外"""


class ConfigError(XCliError):
    """設定ファイルやデータディレクトリのエラー"""


class AuthNotConfiguredError(XCliError):
    """ログイン情報が存在しない場合のエラー"""


class AuthLoginFailedError(XCliError):
    """ブラウザまたは手動でのログイン取得に失敗した場合のエラー"""


class CircuitBreakerOpenError(XCliError):
    """サーキットブレーカー遮断中（通信実行前にブロック）"""

    def __init__(
        self,
        status: str,
        reason: str,
        cooldown_until: datetime | None = None,
    ) -> None:
        self.status = status
        self.reason = reason
        self.cooldown_until = cooldown_until
        msg = f"サーキットブレーカー作動中 [{status}]: {reason}"
        if cooldown_until is not None:
            msg += f" (再開可能時刻: {cooldown_until.isoformat()})"
        super().__init__(msg)


class XApiError(XCliError):
    """X内部API通信に関する基底例外"""

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        gql_code: int | None = None,
    ) -> None:
        self.http_status = http_status
        self.gql_code = gql_code
        super().__init__(message)


class XAuthExpiredError(XApiError):
    """401 または GraphQL code 32/89: Cookieセッション失効（TRIPPED_AUTHへ遷移）"""


class XAccountLockedError(XApiError):
    """403 / code 326(ロック) / code 64(凍結) / Botチャレンジ検知（TRIPPED_LOCKへ遷移）"""


class XRateLimitError(XApiError):
    """429 または GraphQL code 88: レートリミット到達（COOLDOWNへ遷移）"""

    def __init__(
        self,
        message: str,
        *,
        reset_at: datetime | None = None,
        http_status: int | None = 429,
        gql_code: int | None = None,
    ) -> None:
        super().__init__(message, http_status=http_status, gql_code=gql_code)
        self.reset_at = reset_at


class XSchemaChangedError(XApiError):
    """XのWebビルド更新による GraphQL queryId / features / transaction-id 不整合エラー"""


class XNotFoundError(XApiError):
    """指定された投稿やユーザーが存在しない場合のエラー"""
