"""全通信バックエンドに共通の安全装置（Jitter + Circuit Breaker + Schema自己修復）を適用するDecorator"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from xcli.clients.protocol import XClientProtocol
from xcli.core.exceptions import XSchemaChangedError
from xcli.core.safety import SafetyGuard
from xcli.models.auth import AccountInfo
from xcli.models.post import Post, PostMetrics, TimelinePage

T = TypeVar("T")


class GuardedXClient:
    """任意の XClientProtocol 実装を SafetyGuard でラップするプロキシクライアント"""

    def __init__(self, inner: XClientProtocol, guard: SafetyGuard) -> None:
        self._inner = inner
        self._guard = guard

    @property
    def backend_name(self) -> str:
        return self._inner.backend_name

    def verify_session(self, *, bypass_guard: bool = False) -> AccountInfo:
        return self._execute(
            lambda: self._inner.verify_session(),
            is_write=False,
            bypass_guard=bypass_guard,
        )

    def get_user_by_screen_name(self, screen_name: str) -> AccountInfo:
        return self._execute(
            lambda: self._inner.get_user_by_screen_name(screen_name),
            is_write=False,
        )

    def create_post(
        self,
        text: str,
        *,
        reply_to_id: str | None = None,
        quote_post_id: str | None = None,
        media_paths: list[Path] | None = None,
    ) -> Post:
        return self._execute(
            lambda: self._inner.create_post(
                text,
                reply_to_id=reply_to_id,
                quote_post_id=quote_post_id,
                media_paths=media_paths,
            ),
            is_write=True,
        )

    def delete_post(self, post_id: str) -> bool:
        return self._execute(
            lambda: self._inner.delete_post(post_id),
            is_write=True,
        )

    def get_user_posts(
        self,
        user_id: str,
        *,
        limit: int = 20,
        cursor: str | None = None,
    ) -> TimelinePage:
        return self._execute(
            lambda: self._inner.get_user_posts(user_id, limit=limit, cursor=cursor),
            is_write=False,
        )

    def get_bookmarks(
        self,
        *,
        limit: int = 20,
        cursor: str | None = None,
    ) -> TimelinePage:
        return self._execute(
            lambda: self._inner.get_bookmarks(limit=limit, cursor=cursor),
            is_write=False,
        )

    def get_post_detail(self, post_id: str) -> tuple[Post, PostMetrics]:
        return self._execute(
            lambda: self._inner.get_post_detail(post_id),
            is_write=False,
        )

    def refresh_schema(self) -> bool:
        return self._inner.refresh_schema()

    def _execute(
        self,
        fn: Callable[[], T],
        *,
        is_write: bool,
        bypass_guard: bool = False,
    ) -> T:
        self._guard.before_request(is_write=is_write, bypass_guard=bypass_guard)
        try:
            result = fn()
        except XSchemaChangedError as first_err:
            # Webビルド更新による queryId 変更時は1回だけ動的再取得を試みる
            if self._inner.refresh_schema():
                self._guard.before_request(is_write=is_write, bypass_guard=bypass_guard)
                try:
                    result = fn()
                except Exception as retry_err:
                    self._guard.record_failure(retry_err)
                    raise
                else:
                    self._guard.record_success(is_write=is_write)
                    return result
            self._guard.record_failure(first_err)
            raise
        except Exception as exc:
            self._guard.record_failure(exc)
            raise
        else:
            self._guard.record_success(is_write=is_write)
            return result
