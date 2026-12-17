"""X通信バックエンド差し替え用の抽象プロトコル定義"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from xcli.models.auth import AccountInfo
from xcli.models.post import Post, PostMetrics, TimelinePage


@runtime_checkable
class XClientProtocol(Protocol):
    """通信バックエンド層（curl_gql / twikit / playwright 等）の統一インターフェース"""

    @property
    def backend_name(self) -> str:
        """使用中のバックエンド識別名を返す"""
        ...

    def verify_session(self) -> AccountInfo:
        """現在のCookieで認証状態を検証し、自分のアカウント情報を返す"""
        ...

    def get_user_by_screen_name(self, screen_name: str) -> AccountInfo:
        """指定スクリーンネーム（@なし）のユーザー情報を取得する"""
        ...

    def create_post(
        self,
        text: str,
        *,
        reply_to_id: str | None = None,
        quote_post_id: str | None = None,
        media_paths: list[Path] | None = None,
    ) -> Post:
        """新規投稿を作成する"""
        ...

    def delete_post(self, post_id: str) -> bool:
        """指定IDの投稿を削除する"""
        ...

    def get_user_posts(
        self,
        user_id: str,
        *,
        limit: int = 20,
        cursor: str | None = None,
    ) -> TimelinePage:
        """指定ユーザーの投稿一覧を取得する"""
        ...

    def get_bookmarks(
        self,
        *,
        limit: int = 20,
        cursor: str | None = None,
    ) -> TimelinePage:
        """ログイン中アカウントのブックマーク一覧を取得する"""
        ...

    def get_post_detail(self, post_id: str) -> tuple[Post, PostMetrics]:
        """単一投稿の詳細と最新エンゲージメント数値（インプレッション含む）を取得する"""
        ...

    def refresh_schema(self) -> bool:
        """GraphQL queryId 等のスキーマキャッシュを再取得する（非対応バックエンドはFalse）"""
        ...
