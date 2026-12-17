"""twikit / twifork (Optional: xcli[twikit]) バックエンドアダプタ"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from xcli.clients.curl_gql.parser import _parse_x_datetime, _safe_int
from xcli.core.config import ClientConfig
from xcli.core.exceptions import (
    XAccountLockedError,
    XApiError,
    XAuthExpiredError,
    XNotFoundError,
    XRateLimitError,
)
from xcli.models.auth import AccountInfo, CookieCredentials
from xcli.models.post import Post, PostMetrics, TimelinePage


class TwikitAdapterClient:
    """twikit (または2026年対応ドロップイン互換フォーク twifork) を XClientProtocol に適合させるアダプタ"""

    def __init__(self, credentials: CookieCredentials, config: ClientConfig) -> None:
        try:
            import twikit  # type: ignore[import-not-found]
        except ImportError as exc:
            raise XApiError(
                "twikit バックエンドを使用するには `uv sync --extra twikit` (または `pip install twifork`) が必要です。"
            ) from exc

        self._twikit = twikit
        self._creds = credentials
        self._config = config
        ua = credentials.user_agent or config.default_user_agent
        self._client = twikit.Client(language="ja", user_agent=ua)
        self._client.set_cookies(credentials.to_cookie_dict())

    @property
    def backend_name(self) -> str:
        return "twikit"

    def verify_session(self) -> AccountInfo:
        async def _run() -> AccountInfo:
            user = await self._client.user()
            return AccountInfo(
                account_id=str(user.id),
                screen_name=str(user.screen_name),
                display_name=str(user.name or ""),
                user_agent=self._creds.user_agent or self._config.default_user_agent,
            )

        return self._call(_run())

    def get_user_by_screen_name(self, screen_name: str) -> AccountInfo:
        clean = screen_name.strip().lstrip("@")

        async def _run() -> AccountInfo:
            user = await self._client.get_user_by_screen_name(clean)
            return AccountInfo(
                account_id=str(user.id),
                screen_name=str(user.screen_name),
                display_name=str(user.name or ""),
            )

        return self._call(_run())

    def create_post(
        self,
        text: str,
        *,
        reply_to_id: str | None = None,
        quote_post_id: str | None = None,
        media_paths: list[Path] | None = None,
    ) -> Post:
        async def _run() -> Post:
            media_ids: list[str] = []
            if media_paths:
                for mp in media_paths:
                    mid = await self._client.upload_media(str(mp))
                    media_ids.append(str(mid))

            kwargs: dict[str, Any] = {"text": text}
            if media_ids:
                kwargs["media_ids"] = media_ids
            if reply_to_id:
                kwargs["reply_to"] = reply_to_id
            if quote_post_id:
                kwargs["attachment_url"] = f"https://x.com/i/status/{quote_post_id}"

            tw = await self._client.create_tweet(**kwargs)
            return self._convert_tweet(tw)

        return self._call(_run())

    def delete_post(self, post_id: str) -> bool:
        async def _run() -> bool:
            await self._client.delete_tweet(post_id)
            return True

        return self._call(_run())

    def get_user_posts(
        self,
        user_id: str,
        *,
        limit: int = 20,
        cursor: str | None = None,
    ) -> TimelinePage:
        async def _run() -> TimelinePage:
            res = await self._client.get_user_tweets(user_id, "Tweets", count=limit, cursor=cursor)
            posts = [self._convert_tweet(t) for t in list(res)[:limit]]
            next_cur = getattr(res, "next_cursor", None)
            return TimelinePage(posts=posts, next_cursor=str(next_cur) if next_cur else None)

        return self._call(_run())

    def get_bookmarks(
        self,
        *,
        limit: int = 20,
        cursor: str | None = None,
    ) -> TimelinePage:
        async def _run() -> TimelinePage:
            res = await self._client.get_bookmarks(count=limit, cursor=cursor)
            posts = [self._convert_tweet(t) for t in list(res)[:limit]]
            next_cur = getattr(res, "next_cursor", None)
            return TimelinePage(posts=posts, next_cursor=str(next_cur) if next_cur else None)

        return self._call(_run())

    def get_post_detail(self, post_id: str) -> tuple[Post, PostMetrics]:
        async def _run() -> tuple[Post, PostMetrics]:
            tw = await self._client.get_tweet_by_id(post_id)
            post = self._convert_tweet(tw)
            return post, post.metrics

        return self._call(_run())

    def refresh_schema(self) -> bool:
        return False

    def _call(self, coro: Any) -> Any:
        try:
            return asyncio.run(coro)
        except Exception as exc:
            raise self._translate_exception(exc) from exc

    def _translate_exception(self, exc: Exception) -> XApiError:
        cls_name = exc.__class__.__name__
        msg = str(exc)
        if cls_name == "Unauthorized" or "401" in msg:
            return XAuthExpiredError(f"twikit 認証失効: {msg}", http_status=401)
        if cls_name in ("Forbidden", "AccountLocked", "AccountSuspended") or "403" in msg:
            return XAccountLockedError(f"twikit アカウント制限/403検知: {msg}", http_status=403)
        if cls_name == "TooManyRequests" or "429" in msg:
            return XRateLimitError(f"twikit レート制限到達: {msg}", http_status=429)
        if cls_name == "TweetNotAvailable" or "404" in msg:
            return XNotFoundError(f"該当データが見つかりません: {msg}", http_status=404)
        return XApiError(f"twikit 通信エラー ({cls_name}): {msg}")

    def _convert_tweet(self, tw: Any) -> Post:
        user = getattr(tw, "user", None)
        metrics = PostMetrics(
            impression_count=_safe_int(getattr(tw, "view_count", 0)) or 0,
            like_count=_safe_int(getattr(tw, "favorite_count", 0)) or 0,
            retweet_count=_safe_int(getattr(tw, "retweet_count", 0)) or 0,
            reply_count=_safe_int(getattr(tw, "reply_count", 0)) or 0,
            quote_count=_safe_int(getattr(tw, "quote_count", 0)) or 0,
            bookmark_count=_safe_int(getattr(tw, "bookmark_count", 0)) or 0,
            captured_at=datetime.now(UTC),
        )
        created_raw = getattr(tw, "created_at", None)
        created_dt = _parse_x_datetime(created_raw) if isinstance(created_raw, str) else datetime.now(UTC)

        return Post(
            post_id=str(tw.id),
            account_id=str(getattr(user, "id", "") or self._creds.extract_user_id() or ""),
            screen_name=str(getattr(user, "screen_name", "") or ""),
            content=str(getattr(tw, "full_text", None) or getattr(tw, "text", "")),
            reply_to_id=str(tw.in_reply_to) if getattr(tw, "in_reply_to", None) else None,
            created_at=created_dt,
            metrics=metrics,
        )
