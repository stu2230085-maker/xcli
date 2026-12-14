"""投稿（Post）およびエンゲージメント計測（PostMetrics）のドメインモデル"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field


class PostMetrics(BaseModel):
    """投稿のエンゲージメント数値"""

    impression_count: int = 0
    like_count: int = 0
    retweet_count: int = 0
    reply_count: int = 0
    quote_count: int = 0
    bookmark_count: int = 0
    captured_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class PostMetricsDiff(BaseModel):
    """前回スナップショットからのエンゲージメント増分"""

    current: PostMetrics
    previous: PostMetrics | None = None

    @property
    def impression_delta(self) -> int:
        return self.current.impression_count - (self.previous.impression_count if self.previous else 0)

    @property
    def like_delta(self) -> int:
        return self.current.like_count - (self.previous.like_count if self.previous else 0)

    @property
    def retweet_delta(self) -> int:
        return self.current.retweet_count - (self.previous.retweet_count if self.previous else 0)

    @property
    def reply_delta(self) -> int:
        return self.current.reply_count - (self.previous.reply_count if self.previous else 0)

    @property
    def bookmark_delta(self) -> int:
        return self.current.bookmark_count - (self.previous.bookmark_count if self.previous else 0)


class Post(BaseModel):
    """正規化された単一投稿モデル"""

    post_id: str
    account_id: str
    screen_name: str = ""
    content: str
    reply_to_id: str | None = None
    quote_post_id: str | None = None
    media_urls: list[str] = Field(default_factory=list)
    created_at: datetime
    is_deleted: bool = False
    metrics: PostMetrics = Field(default_factory=PostMetrics)
    raw_data: dict[str, Any] | None = None
    cached_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @property
    def url(self) -> str:
        handle = self.screen_name or "i/web"
        return f"https://x.com/{handle}/status/{self.post_id}"


class TimelinePage(BaseModel):
    """ページネーション付き投稿一覧"""

    posts: list[Post]
    next_cursor: str | None = None
    from_cache: bool = False
