"""SQLiteキャッシュTTL・stats時系列差分・下書き投稿昇格・CLIコマンドの統合単体テスト"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from xcli.cli.app import app
from xcli.core.services import AppContext, DraftService, PostService
from xcli.models.auth import AccountInfo, CookieCredentials
from xcli.models.post import Post, PostMetrics, TimelinePage

runner = CliRunner()


class StubGuardedClient:
    def __init__(self) -> None:
        self.list_calls = 0
        self.detail_likes = 10

    @property
    def backend_name(self) -> str:
        return "stub"

    def create_post(self, text: str, **_kwargs: object) -> Post:
        return Post(
            post_id="7770001",
            account_id="42",
            screen_name="power_user",
            content=text,
            created_at=datetime(2026, 12, 14, 0, 0, tzinfo=UTC),
            metrics=PostMetrics(impression_count=1, like_count=0),
        )

    def delete_post(self, post_id: str) -> bool:
        return True

    def get_user_by_screen_name(self, screen_name: str) -> AccountInfo:
        clean = screen_name.lstrip("@")
        return AccountInfo(account_id="999", screen_name=clean, display_name=f"User {clean}")

    def get_user_posts(self, user_id: str, *, limit: int = 20, cursor: str | None = None) -> TimelinePage:
        self.list_calls += 1
        posts = [
            Post(
                post_id=f"777000{i + 1}",
                account_id=user_id,
                screen_name="power_user" if user_id == "42" else "target_user",
                content=f"Cached timeline post {i + 1}" if i > 0 else "Cached timeline post",
                created_at=datetime(2026, 12, 14, 0, i, tzinfo=UTC),
                metrics=PostMetrics(impression_count=100, like_count=10),
            )
            for i in range(min(limit, 15))
        ]
        return TimelinePage(posts=posts[:1] if user_id == "42" else posts[:limit])

    def get_bookmarks(self, *, limit: int = 20, cursor: str | None = None) -> TimelinePage:
        self.list_calls += 1
        posts = [
            Post(
                post_id=f"888000{i + 1}",
                account_id="999",
                screen_name="bookmarked_author",
                content=f"Bookmarked post {i + 1}",
                created_at=datetime(2026, 12, 17, 0, i, tzinfo=UTC),
                metrics=PostMetrics(impression_count=500, like_count=42),
            )
            for i in range(min(limit, 10))
        ]
        return TimelinePage(posts=posts[:limit], next_cursor="next_bm_cur")

    def get_post_detail(self, post_id: str) -> tuple[Post, PostMetrics]:
        m = PostMetrics(impression_count=250, like_count=self.detail_likes, retweet_count=3)
        p = Post(
            post_id=post_id,
            account_id="42",
            screen_name="power_user",
            content="Cached timeline post",
            created_at=datetime(2026, 12, 14, 0, 0, tzinfo=UTC),
            metrics=m,
        )
        return p, m


def _setup_authenticated_context(tmp_path: Path) -> AppContext:
    ctx = AppContext(app_dir=tmp_path)
    ctx.config.auth.storage_backend = "file"
    ctx.cred_store.backend_mode = "file"
    ctx.save_config()

    acc = AccountInfo(account_id="42", screen_name="power_user", display_name="Power User")
    creds = CookieCredentials(auth_token="a" * 20, ct0="c" * 20, twid="u%3D42")
    ctx.accounts.upsert(acc)
    ctx.cred_store.save("42", creds)
    ctx.config.active_account_id = "42"
    ctx.save_config()
    return ctx


def test_list_ttl_cache_and_stats_delta(tmp_path: Path) -> None:
    ctx = _setup_authenticated_context(tmp_path)
    stub = StubGuardedClient()

    with patch.object(ctx, "build_guarded_client", return_value=stub):
        service = PostService(ctx)

        # 1回目の list は API を呼び出しキャッシュに保存する
        page1 = service.list_posts(limit=10)
        assert not page1.from_cache
        assert stub.list_calls == 1

        # 2回目の list は TTL (300s) 内のため API 通信ゼロでキャッシュから返る
        page2 = service.list_posts(limit=10)
        assert page2.from_cache
        assert stub.list_calls == 1
        assert page2.posts[0].post_id == "7770001"

        # stats 計測: 前回 likes=10 -> 最新 likes=18 で delta=+8 が算出されること
        stub.detail_likes = 18
        _, diff = service.get_post_stats("7770001")
        assert diff.previous is not None
        assert diff.like_delta == 8
        assert diff.impression_delta == 150


def test_draft_lifecycle_and_publish(tmp_path: Path) -> None:
    ctx = _setup_authenticated_context(tmp_path)
    stub = StubGuardedClient()

    with patch.object(ctx, "build_guarded_client", return_value=stub):
        draft_svc = DraftService(ctx)
        d = draft_svc.add_draft("初稿テキスト", note="テストメモ")
        assert d.id is not None
        assert d.status == "draft"

        updated = draft_svc.update_draft(d.id, content="推敲後の投稿テキスト")
        assert updated.content == "推敲後の投稿テキスト"

        published_post = draft_svc.publish_draft(d.id)
        assert published_post.post_id == "7770001"

        after = draft_svc.get_draft(d.id)
        assert after.status == "published"
        assert after.published_post_id == "7770001"


def test_cli_offline_commands_and_json_output(tmp_path: Path) -> None:
    base_args = ["--data-dir", str(tmp_path)]

    # バージョン確認
    res_ver = runner.invoke(app, ["--version"])
    assert res_ver.exit_code == 0
    assert "0.1.0" in res_ver.stdout

    # post --dry-run (日本語・絵文字・JSON出力)
    res_dry = runner.invoke(app, [*base_args, "post", "PowerShellからのテスト投稿", "--dry-run", "--json"])
    assert res_dry.exit_code == 0
    dry_payload = json.loads(res_dry.stdout)
    assert dry_payload["dry_run"] is True
    assert dry_payload["content"] == "PowerShellからのテスト投稿"

    # オフライン下書きフロー: add -> list --json -> edit --text -> rm -y
    res_add = runner.invoke(app, [*base_args, "draft", "add", "下書き1号", "--note", "memo1", "--json"])
    assert res_add.exit_code == 0
    added = json.loads(res_add.stdout)
    draft_id = str(added["id"])

    res_edit = runner.invoke(app, [*base_args, "draft", "edit", draft_id, "--text", "下書き1号(改)"])
    assert res_edit.exit_code == 0

    res_list = runner.invoke(app, [*base_args, "draft", "list", "--json"])
    assert res_list.exit_code == 0
    listed = json.loads(res_list.stdout)
    assert len(listed) == 1
    assert listed[0]["content"] == "下書き1号(改)"

    res_rm = runner.invoke(app, [*base_args, "draft", "rm", draft_id, "--yes"])
    assert res_rm.exit_code == 0


def test_list_user_posts_by_screen_name(tmp_path: Path) -> None:
    ctx = _setup_authenticated_context(tmp_path)
    stub = StubGuardedClient()

    with patch.object(ctx, "build_guarded_client", return_value=stub):
        service = PostService(ctx)
        target, page = service.list_user_posts("@other_dev", limit=10)
        assert target.account_id == "999"
        assert target.screen_name == "other_dev"
        assert len(page.posts) == 10
        assert not page.from_cache
        # 他ユーザーの投稿は自分のローカルDBキャッシュには保存されないこと
        assert ctx.posts.list_posts("42", limit=20) == []


def test_list_bookmarks(tmp_path: Path) -> None:
    ctx = _setup_authenticated_context(tmp_path)
    stub = StubGuardedClient()

    with patch.object(ctx, "build_guarded_client", return_value=stub):
        service = PostService(ctx)
        page = service.list_bookmarks(limit=5)
        assert len(page.posts) == 5
        assert page.posts[0].screen_name == "bookmarked_author"
        assert page.next_cursor == "next_bm_cur"
        assert not page.from_cache
        # ブックマークは自分のローカルDBキャッシュには保存されないこと
        assert ctx.posts.list_posts("42", limit=20) == []
