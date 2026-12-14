"""ローカル下書き管理・投稿昇格ユースケースサービス"""

from __future__ import annotations

from pathlib import Path

from xcli.core.exceptions import XCliError
from xcli.core.services.auth_service import AuthService
from xcli.core.services.context import AppContext
from xcli.core.services.post_service import PostService
from xcli.models.draft import Draft, DraftStatus
from xcli.models.post import Post


class DraftService:
    """完全オフラインで動作する下書きCRUDと、本番投稿への昇格サービス"""

    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self.auth = AuthService(ctx)
        self.posts = PostService(ctx, self.auth)

    def add_draft(
        self,
        content: str,
        *,
        note: str = "",
        reply_to_id: str | None = None,
        quote_post_id: str | None = None,
        media_paths: list[Path] | None = None,
    ) -> Draft:
        account_id = self._resolve_account_id_offline()
        draft = Draft(
            account_id=account_id,
            content=content,
            reply_to_id=reply_to_id,
            quote_post_id=quote_post_id,
            media_paths=[str(p.resolve()) for p in (media_paths or [])],
            note=note,
        )
        return self.ctx.drafts.create(draft)

    def list_drafts(
        self,
        *,
        status: DraftStatus | None = None,
        limit: int = 50,
    ) -> list[Draft]:
        account_id = self._resolve_account_id_offline()
        return self.ctx.drafts.list_by_account(account_id, status=status, limit=limit)

    def get_draft(self, draft_id: int) -> Draft:
        draft = self.ctx.drafts.get(draft_id)
        if not draft:
            raise XCliError(f"下書き (ID: {draft_id}) が見つかりません。")
        return draft

    def update_draft(
        self,
        draft_id: int,
        *,
        content: str,
        note: str | None = None,
    ) -> Draft:
        updated = self.ctx.drafts.update_content(draft_id, content=content, note=note)
        if not updated:
            raise XCliError(f"下書き (ID: {draft_id}) が見つかりません。")
        return updated

    def remove_draft(self, draft_id: int) -> bool:
        return self.ctx.drafts.delete(draft_id)

    def publish_draft(self, draft_id: int, *, force_republish: bool = False) -> Post:
        draft = self.get_draft(draft_id)
        if draft.status == "published" and not force_republish:
            raise XCliError(
                f"下書き #{draft_id} は既に投稿済みです (post_id={draft.published_post_id})。"
                "再投稿する場合は `--force` を指定してください。"
            )

        media = [Path(p) for p in draft.media_paths] if draft.media_paths else None
        try:
            post = self.posts.create_post(
                draft.content,
                reply_to_id=draft.reply_to_id,
                quote_post_id=draft.quote_post_id,
                media_paths=media,
            )
        except Exception:
            self.ctx.drafts.mark_status(draft_id, "failed")
            raise

        self.ctx.drafts.mark_status(draft_id, "published", published_post_id=post.post_id)
        return post

    def _resolve_account_id_offline(self) -> str:
        """未ログイン状態でもローカル下書きを作成・一覧できるようアカウントIDを柔軟に解決する"""
        if self.ctx.account_override:
            return self.ctx.account_override
        if self.ctx.config.active_account_id:
            return self.ctx.config.active_account_id
        default_acc = self.ctx.accounts.get_default()
        return default_acc.account_id if default_acc else "default"
