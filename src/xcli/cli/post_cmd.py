"""投稿・削除・一覧・エンゲージメント確認コマンド（post / del / list / stats）"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.panel import Panel
from rich.table import Table

from xcli.cli.state import console, get_app_context, print_json
from xcli.core.exceptions import XCliError
from xcli.core.services.post_service import PostService
from xcli.models.post import Post, PostMetricsDiff


def register_post_commands(app: typer.Typer) -> None:
    """ルートアプリ直下に `post`, `del`, `list`, `stats` コマンドを登録する"""

    @app.command("post")
    def cmd_post(
        ctx: typer.Context,
        text: Annotated[
            str | None,
            typer.Argument(help="投稿本文（--file 指定時は省略可）"),
        ] = None,
        file: Annotated[
            Path | None,
            typer.Option("--file", "-f", help="UTF-8テキストファイルから投稿本文を読み込む"),
        ] = None,
        reply_to: Annotated[
            str | None,
            typer.Option("--reply-to", "-r", help="返信先の投稿ID"),
        ] = None,
        quote: Annotated[
            str | None,
            typer.Option("--quote", "-q", help="引用リポスト元の投稿ID"),
        ] = None,
        media: Annotated[
            list[Path] | None,
            typer.Option("--media", "-m", help="添付する画像・動画ファイルパス（最大4つ）"),
        ] = None,
        dry_run: Annotated[
            bool,
            typer.Option("--dry-run", help="API送信を行わず文字数・添付ファイルの検証のみ行う"),
        ] = False,
        as_json: Annotated[
            bool,
            typer.Option("--json", help="結果をJSON形式で出力する"),
        ] = False,
    ) -> None:
        """新規投稿を作成する（ジッター待機・サーキットブレーカー保護付き）"""
        body = _resolve_post_body(text, file)
        if media and len(media) > 4:
            raise XCliError("添付メディアは最大4ファイルまでです。")
        for mp in media or []:
            if not mp.is_file():
                raise XCliError(f"メディアファイルが存在しません: {mp}")

        if dry_run:
            if as_json:
                print_json(
                    {
                        "dry_run": True,
                        "length": len(body),
                        "content": body,
                        "media": [str(p) for p in (media or [])],
                    }
                )
            else:
                console.print(
                    Panel(
                        f"{body}\n\n[dim]文字数: {len(body)} / 添付: {len(media or [])}件[/dim]",
                        title="[yellow]Dry-Run プレビュー (未送信)[/yellow]",
                        border_style="yellow",
                    )
                )
            return

        app_ctx = get_app_context(ctx)
        service = PostService(app_ctx)
        with console.status("[cyan]投稿を送信中（安全ジッター制御適用）...[/cyan]"):
            created = service.create_post(
                body,
                reply_to_id=reply_to,
                quote_post_id=quote,
                media_paths=media,
            )

        if as_json:
            print_json(created.model_dump(mode="json"))
            return

        console.print(
            Panel(
                f"{created.content}\n\n"
                f"[bold cyan]ID:[/bold cyan] {created.post_id}\n"
                f"[bold cyan]URL:[/bold cyan] {created.url}",
                title="[bold green]投稿完了[/bold green]",
                border_style="green",
            )
        )

    @app.command("del")
    def cmd_delete(
        ctx: typer.Context,
        post_id: Annotated[str, typer.Argument(help="削除する投稿のID")],
        yes: Annotated[
            bool,
            typer.Option("--yes", "-y", help="確認プロンプトをスキップして削除する"),
        ] = False,
        as_json: Annotated[
            bool,
            typer.Option("--json", help="結果をJSON形式で出力する"),
        ] = False,
    ) -> None:
        """指定IDの投稿を削除する"""
        app_ctx = get_app_context(ctx)
        service = PostService(app_ctx)

        cached = app_ctx.posts.get_post(post_id)
        if not yes:
            preview = f" ({cached.content[:40]}...)" if cached else ""
            typer.confirm(f"投稿 {post_id}{preview} を削除しますか？", abort=True)

        with console.status(f"[cyan]投稿 {post_id} を削除しています...[/cyan]"):
            ok = service.delete_post(post_id)

        if as_json:
            print_json({"post_id": post_id, "deleted": ok})
            return

        console.print(f"[bold green]投稿を削除しました:[/bold green] {post_id}")

    @app.command("list")
    def cmd_list(
        ctx: typer.Context,
        user: Annotated[
            str | None,
            typer.Option("--user", "-u", help="特定ユーザーの投稿を取得する場合のユーザー名（@あり・なし両対応）"),
        ] = None,
        limit: Annotated[
            int | None,
            typer.Option("--limit", "-n", min=1, max=100, help="表示する投稿件数（既定: 自分20件 / --user指定時10件）"),
        ] = None,
        refresh: Annotated[
            bool,
            typer.Option("--refresh", "-R", help="ローカルキャッシュTTLを無視して最新一覧をAPI取得する"),
        ] = False,
        cursor: Annotated[
            str | None,
            typer.Option("--cursor", help="次ページ取得用のページネーションカーソル"),
        ] = None,
        as_json: Annotated[
            bool,
            typer.Option("--json", help="PowerShell連携しやすいJSON形式で出力する"),
        ] = False,
    ) -> None:
        """投稿一覧を取得する（--user 未指定時は自分の投稿をキャッシュ優先で表示、指定時は対象ユーザーの直近投稿を取得）"""
        app_ctx = get_app_context(ctx)
        service = PostService(app_ctx)

        if user:
            effective_limit = limit if limit is not None else 10
            target_user, page = service.list_user_posts(user, limit=effective_limit, cursor=cursor)
            if as_json:
                data = page.model_dump(mode="json")
                data["user"] = {
                    "account_id": target_user.account_id,
                    "screen_name": target_user.screen_name,
                    "display_name": target_user.display_name,
                }
                print_json(data)
                return
            title = (
                f"@{target_user.screen_name} ({target_user.display_name}) の投稿一覧 "
                f"({len(page.posts)}件) - [cyan]Live API[/cyan]"
            )
        else:
            effective_limit = limit if limit is not None else 20
            page = service.list_posts(limit=effective_limit, refresh=refresh, cursor=cursor)
            if as_json:
                print_json(page.model_dump(mode="json"))
                return
            source_badge = (
                "[green]SQLite Cache (通信なし)[/green]"
                if page.from_cache
                else "[cyan]Live API (キャッシュ更新済)[/cyan]"
            )
            title = f"投稿一覧 ({len(page.posts)}件) - {source_badge}"

        table = Table(title=title)
        table.add_column("Post ID", style="cyan", no_wrap=True)
        table.add_column("投稿日時 (UTC)", style="dim", no_wrap=True)
        table.add_column("本文", overflow="fold")
        table.add_column("Views", justify="right")
        table.add_column("Likes", justify="right")
        table.add_column("RP", justify="right")

        for p in page.posts:
            snippet = p.content.replace("\n", " ")
            if len(snippet) > 60:
                snippet = snippet[:57] + "..."
            table.add_row(
                p.post_id,
                p.created_at.strftime("%Y-%m-%d %H:%M"),
                snippet,
                str(p.metrics.impression_count),
                str(p.metrics.like_count),
                str(p.metrics.retweet_count),
            )

        console.print(table)
        if page.next_cursor:
            console.print(f"[dim]次ページカーソル: --cursor \"{page.next_cursor}\"[/dim]")

    @app.command("bookmarks")
    def cmd_bookmarks(
        ctx: typer.Context,
        limit: Annotated[
            int,
            typer.Option("--limit", "-n", min=1, max=40, help="表示するブックマーク件数"),
        ] = 20,
        cursor: Annotated[
            str | None,
            typer.Option("--cursor", help="次ページ取得用のページネーションカーソル"),
        ] = None,
        as_json: Annotated[
            bool,
            typer.Option("--json", help="PowerShell連携しやすいJSON形式で出力する"),
        ] = False,
    ) -> None:
        """ログイン中アカウントのブックマーク一覧を取得する"""
        app_ctx = get_app_context(ctx)
        service = PostService(app_ctx)
        page = service.list_bookmarks(limit=limit, cursor=cursor)

        if as_json:
            print_json(page.model_dump(mode="json"))
            return

        table = Table(title=f"ブックマーク一覧 ({len(page.posts)}件) - [cyan]Live API[/cyan]")
        table.add_column("Post ID", style="cyan", no_wrap=True)
        table.add_column("投稿者", style="magenta", no_wrap=True)
        table.add_column("投稿日時 (UTC)", style="dim", no_wrap=True)
        table.add_column("本文", overflow="fold")
        table.add_column("Views", justify="right")
        table.add_column("Likes", justify="right")
        table.add_column("RP", justify="right")

        for p in page.posts:
            snippet = p.content.replace("\n", " ")
            if len(snippet) > 60:
                snippet = snippet[:57] + "..."
            author = f"@{p.screen_name}" if p.screen_name else p.account_id
            table.add_row(
                p.post_id,
                author,
                p.created_at.strftime("%Y-%m-%d %H:%M"),
                snippet,
                str(p.metrics.impression_count),
                str(p.metrics.like_count),
                str(p.metrics.retweet_count),
            )

        console.print(table)
        if page.next_cursor:
            console.print(f"[dim]次ページカーソル: --cursor \"{page.next_cursor}\"[/dim]")

    @app.command("stats")
    def cmd_stats(
        ctx: typer.Context,
        post_id: Annotated[
            str | None,
            typer.Argument(help="確認したい投稿ID（省略時は直近投稿の推移を表示）"),
        ] = None,
        recent: Annotated[
            int,
            typer.Option("--recent", "-n", min=1, max=40, help="post_id省略時に取得する直近投稿数"),
        ] = 5,
        offline: Annotated[
            bool,
            typer.Option("--offline", help="API通信を行わずローカルに蓄積されたスナップショットのみ表示"),
        ] = False,
        as_json: Annotated[
            bool,
            typer.Option("--json", help="結果をJSON形式で出力する"),
        ] = False,
    ) -> None:
        """投稿のインプレッション・いいね・RP等の推移と前回計測時からの増分を表示する"""
        app_ctx = get_app_context(ctx)
        service = PostService(app_ctx)

        if post_id:
            post, diff = service.get_post_stats(post_id, offline_only=offline)
            items = [(post, diff)]
        else:
            items = service.get_recent_stats(limit=recent, refresh=not offline)

        if as_json:
            print_json(
                [
                    {
                        "post_id": p.post_id,
                        "content": p.content,
                        "created_at": p.created_at.isoformat(),
                        "metrics": d.current.model_dump(mode="json"),
                        "delta": {
                            "impressions": d.impression_delta,
                            "likes": d.like_delta,
                            "retweets": d.retweet_delta,
                            "replies": d.reply_delta,
                            "bookmarks": d.bookmark_delta,
                        }
                        if d.previous
                        else None,
                    }
                    for p, d in items
                ]
            )
            return

        _render_stats_table(items)


def _resolve_post_body(text: str | None, file: Path | None) -> str:
    if file is not None:
        if not file.is_file():
            raise XCliError(f"指定されたテキストファイルが見つかりません: {file}")
        body = file.read_text(encoding="utf-8").strip()
    elif text is not None:
        body = text.strip()
    else:
        raise XCliError("投稿本文を引数で指定するか、`--file` オプションを指定してください。")

    if not body:
        raise XCliError("空の本文は投稿できません。")
    return body


def _fmt_metric(value: int, delta: int, has_prev: bool) -> str:
    if not has_prev or delta == 0:
        return f"{value:,}"
    sign = "+" if delta > 0 else ""
    color = "green" if delta > 0 else "red"
    return f"{value:,} [{color}]({sign}{delta:,})[/{color}]"


def _render_stats_table(items: list[tuple[Post, PostMetricsDiff]]) -> None:
    table = Table(title="エンゲージメント計測 (カッコ内は前回計測からの増分)")
    table.add_column("Post ID", style="cyan", no_wrap=True)
    table.add_column("本文", overflow="fold")
    table.add_column("Impressions", justify="right")
    table.add_column("Likes", justify="right")
    table.add_column("RP", justify="right")
    table.add_column("Replies", justify="right")
    table.add_column("Bookmarks", justify="right")

    for p, d in items:
        has_prev = d.previous is not None
        snippet = p.content.replace("\n", " ")
        if len(snippet) > 42:
            snippet = snippet[:39] + "..."
        table.add_row(
            p.post_id,
            snippet,
            _fmt_metric(d.current.impression_count, d.impression_delta, has_prev),
            _fmt_metric(d.current.like_count, d.like_delta, has_prev),
            _fmt_metric(d.current.retweet_count, d.retweet_delta, has_prev),
            _fmt_metric(d.current.reply_count, d.reply_delta, has_prev),
            _fmt_metric(d.current.bookmark_count, d.bookmark_delta, has_prev),
        )
    console.print(table)
