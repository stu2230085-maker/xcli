"""認証セッション・アカウント情報のドメインモデル"""

from __future__ import annotations

import urllib.parse
from datetime import UTC, datetime

from pydantic import BaseModel, Field


class CookieCredentials(BaseModel):
    """Xの内部API通信に必要なCookieおよびブラウザ環境情報"""

    auth_token: str = Field(min_length=10)
    ct0: str = Field(min_length=10)
    twid: str | None = None
    user_agent: str | None = None
    captured_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    def extract_user_id(self) -> str | None:
        """twid Cookie (例: 'u%3D123456789' または 'u=123456789') から数値ユーザーIDを抽出する"""
        if not self.twid:
            return None
        decoded = urllib.parse.unquote(self.twid).strip('"')
        if decoded.startswith("u="):
            uid = decoded[2:]
            return uid if uid.isdigit() else None
        return decoded if decoded.isdigit() else None

    def to_cookie_dict(self) -> dict[str, str]:
        cookies = {
            "auth_token": self.auth_token,
            "ct0": self.ct0,
        }
        if self.twid:
            cookies["twid"] = self.twid
        return cookies


class AccountInfo(BaseModel):
    """ログイン済みXアカウントのプロフィール情報"""

    account_id: str
    screen_name: str
    display_name: str = ""
    user_agent: str | None = None
    is_default: bool = True
    verified_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
