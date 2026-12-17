"""投稿・削除・TTLキャッシュ一覧・エンゲージメント差分計測ユースケースサービス"""

from __future__ import annotations

from pathlib import Path

from xcli.core.exceptions import XCliError
from xcli.core.services.auth_service import AuthService
from xcli.core.services.context import AppContext
from xcli.models.auth import AccountInfo
from xcli.models.post import Post, PostMetricsDiff, TimelinePage


class PostService:
    def __init__(self, ctx: AppContext, auth_service: AuthService | None = None) -> None:
        self.ctx = ctx
        self.auth = auth_service or AuthService(ctx)

    def create_post(
        self,
        text: str,
        *,
        reply_to_id: str | None = None,
        quote_post_id: str | None = None,
        media_paths: list[Path] | None = None,
    ) -> Post:
        account, creds = self.auth.require_active_session()
        client = self.ctx.build_guarded_client(account.account_id, creds)
        post = client.create_post(
            text,
            reply_to_id=reply_to_id,
            quote_post_id=quote_post_id,
            media_paths=media_paths,
        )
        if not post.account_id:
            post.account_id = account.account_id
        if not post.screen_name:
            post.screen_name = account.screen_name
        self.ctx.posts.upsert_post(post, record_snapshot=True)
        return post

    def delete_post(self, post_id: str) -> bool:
        account, creds = self.auth.require_active_session()
        client = self.ctx.build_guarded_client(account.account_id, creds)
        deleted = client.delete_post(post_id)
        if deleted:
            self.ctx.posts.mark_deleted(post_id)
        return deleted

    def list_posts(
        self,
        *,
        limit: int = 20,
        refresh: bool = False,
        cursor: str | None = None,
    ) -> TimelinePage:
        """TTL内であればSQLiteキャッシュから即座に返却し、無駄なAPI通信を削減する"""
        account, creds = self.auth.require_active_session()
        ttl = self.ctx.config.cache.list_ttl_sec

        if not refresh and cursor is None and self.ctx.posts.is_cache_fresh(account.account_id, ttl):
            cached = self.ctx.posts.list_posts(account.account_id, limit=limit)
            if cached:
                return TimelinePage(posts=cached, next_cursor=None, from_cache=True)

        client = self.ctx.build_guarded_client(account.account_id, creds)
        page = client.get_user_posts(account.account_id, limit=limit, cursor=cursor)
        for p in page.posts:
            if not p.account_id:
                p.account_id = account.account_id
            if not p.screen_name:
                p.screen_name = account.screen_name
        self.ctx.posts.upsert_many(page.posts, record_snapshot=True)
        page.from_cache = False
        return page

    def list_user_posts(
        self,
        screen_name: str,
        *,
        limit: int = 10,
        cursor: str | None = None,
    ) -> tuple[AccountInfo, TimelinePage]:
        """指定ユーザー（@screen_name）の直近投稿を取得する（他ユーザー投稿はローカルDBへは保存しない）"""
        clean = screen_name.strip().lstrip("@")
        if not clean:
            raise XCliError("ユーザー名 (screen_name) を指定してください。")
        capped_limit = max(1, min(limit, 40))

        account, creds = self.auth.require_active_session()
        client = self.ctx.build_guarded_client(account.account_id, creds)

        if clean.lower() == account.screen_name.lower():
            target_user = account
        else:
            target_user = client.get_user_by_screen_name(clean)

        page = client.get_user_posts(target_user.account_id, limit=capped_limit, cursor=cursor)
        for p in page.posts:
            if not p.account_id:
                p.account_id = target_user.account_id
            if not p.screen_name:
                p.screen_name = target_user.screen_name
        page.from_cache = False
        return target_user, page

    def list_bookmarks(
        self,
        *,
        limit: int = 20,
        cursor: str | None = None,
    ) -> TimelinePage:
        """ログイン中アカウントのブックマーク一覧を取得する（他ユーザーの投稿を含むためローカルDBへは保存しない）"""
        capped_limit = max(1, min(limit, 40))
        account, creds = self.auth.require_active_session()
        client = self.ctx.build_guarded_client(account.account_id, creds)
        page = client.get_bookmarks(limit=capped_limit, cursor=cursor)
        page.from_cache = False
        return page

    def get_post_stats(
        self,
        post_id: str,
        *,
        offline_only: bool = False,
    ) -> tuple[Post, PostMetricsDiff]:
        """指定投稿の最新インプレッション・エンゲージメントを取得し、前回計測時との増分を算出する"""
        prev_snapshot = self.ctx.posts.get_latest_snapshot(post_id)

        if offline_only:
            cached_post = self.ctx.posts.get_post(post_id)
            if not cached_post:
                raise ValueError(f"ローカルキャッシュに投稿 {post_id} が存在しません。")
            history = self.ctx.posts.get_metrics_history(post_id, limit=2)
            older = history[1] if len(history) >= 2 else None
            return cached_post, PostMetricsDiff(current=cached_post.metrics, previous=older)

        account, creds = self.auth.require_active_session()
        client = self.ctx.build_guarded_client(account.account_id, creds)
        post, fresh_metrics = client.get_post_detail(post_id)
        if not post.account_id:
            post.account_id = account.account_id
        # 外部アカウントの投稿を stats した場合に外部キー制約エラーにならないよう自分の投稿のみDB保存
        if post.account_id == account.account_id:
            self.ctx.posts.upsert_post(post, record_snapshot=True)
        return post, PostMetricsDiff(current=fresh_metrics, previous=prev_snapshot)

    def get_recent_stats(
        self,
        *,
        limit: int = 5,
        refresh: bool = True,
    ) -> list[tuple[Post, PostMetricsDiff]]:
        """自分の直近投稿まとめてエンゲージメント推移を取得する"""
        account, creds = self.auth.require_active_session()
        if not refresh:
            posts = self.ctx.posts.list_posts(account.account_id, limit=limit)
            results: list[tuple[Post, PostMetricsDiff]] = []
            for p in posts:
                hist = self.ctx.posts.get_metrics_history(p.post_id, limit=2)
                older = hist[1] if len(hist) >= 2 else None
                results.append((p, PostMetricsDiff(current=p.metrics, previous=older)))
            return results

        # 既存スナップショット辞書を先に退避してから一覧API 1回でまとめて更新（API節約）
        existing = self.ctx.posts.list_posts(account.account_id, limit=max(limit, 20))
        prev_map = {p.post_id: p.metrics for p in existing}

        client = self.ctx.build_guarded_client(account.account_id, creds)
        page = client.get_user_posts(account.account_id, limit=limit)
        for p in page.posts:
            if not p.account_id:
                p.account_id = account.account_id
            if not p.screen_name:
                p.screen_name = account.screen_name
        self.ctx.posts.upsert_many(page.posts, record_snapshot=True)

        return [
            (p, PostMetricsDiff(current=p.metrics, previous=prev_map.get(p.post_id)))
            for p in page.posts[:limit]
        ]
