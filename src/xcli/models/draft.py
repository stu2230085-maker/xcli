"""ローカル下書き管理モデルとサーキットブレーカー状態モデル"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field

DraftStatus = Literal["draft", "published", "failed"]
CircuitStatus = Literal["CLOSED", "COOLDOWN", "TRIPPED_AUTH", "TRIPPED_LOCK"]


class Draft(BaseModel):
    """ローカルSQLiteで管理する投稿下書き"""

    id: int | None = None
    account_id: str
    content: str
    reply_to_id: str | None = None
    quote_post_id: str | None = None
    media_paths: list[str] = Field(default_factory=list)
    status: DraftStatus = "draft"
    published_post_id: str | None = None
    note: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class GuardState(BaseModel):
    """プロセスを跨いでSQLiteに永続化されるサーキットブレーカー・レート制御状態"""

    account_id: str
    circuit_status: CircuitStatus = "CLOSED"
    trip_reason: str | None = None
    cooldown_until: datetime | None = None
    last_request_at: datetime | None = None
    last_write_at: datetime | None = None
    consecutive_errors: int = 0
