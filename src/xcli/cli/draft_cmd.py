"""`xcli draft` サブコマンド群（ローカルSQLiteによる完全オフライン下書き管理・投稿昇格）"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Annotated

import typer
from rich.panel import Panel
from rich.table import Table

from xcli.cli.state import console, get_app_context, print_json
from xcli.core.exceptions import XCliError
from xcli.core.services.draft_service import DraftService
from xcli.models.draft import DraftStatus

draft_app = typer.Typer(help="ローカル下書きの作成・編集・一覧・本番投稿（オフライン動作）")


@draft_app.command("add")
def draft_add(
    ctx: typer.Context,
    text: Annotated[str | None, typer.Argument(help="下書き本文（--file 指定時は省略可）")] = None,
    file: Annotated[
        Path | None,
        typer.Option("--file", "-f", help="テキストファイルから下書きを読み込む"),
    ] = None,
    note: Annotated[str, typer.Option("--note", "-n", help="管理用メモ")] = "",
    reply_to: Annotated[str | None, typer.Option("--reply-to", "-r", help="返信先投稿ID")] = None,
    quote: Annotated[str | None, typer.Option("--quote", "-q", help="引用元投稿ID")] = None,
    media: Annotated[
        list[Path] | None,
        typer.Option("--media", "-m", help="添付予定のメディアファイルパス"),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="JSON形式で出力する")] = False,
) -> None:
    """新しい下書きをローカルDBに保存する（API通信は発生しません）"""
    if file is not None:
        if not file.is_file():
            raise XCliError(f"ファイルが見つかりません: {file}")
        content = file.read_text(encoding="utf-8").strip()
    elif text is not None:
        content = text.strip()
    else:
        raise XCliError("下書き本文または `--file` を指定してください。")

    if not content:
        raise XCliError("空の下書きは保存できません。")

    app_ctx = get_app_context(ctx)
    service = DraftService(app_ctx)
    created = service.add_draft(
        content,
        note=note,
        reply_to_id=reply_to,
        quote_post_id=quote,
        media_paths=media,
    )

    if as_json:
        print_json(created.model_dump(mode="json"))
        return

    console.print(f"[bold green]下書き #{created.id} を保存しました。[/bold green]")


@draft_app.command("list")
def draft_list(
    ctx: typer.Context,
    status: Annotated[
        DraftStatus | None,
        typer.Option("--status", "-s", help="状態で絞り込み (draft / published / failed)"),
    ] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, max=200)] = 30,
    as_json: Annotated[bool, typer.Option("--json", help="JSON形式で出力する")] = False,
) -> None:
    """保存されているローカル下書き一覧を表示する"""
    app_ctx = get_app_context(ctx)
    service = DraftService(app_ctx)
    drafts = service.list_drafts(status=status, limit=limit)

    if as_json:
        print_json([d.model_dump(mode="json") for d in drafts])
        return

    if not drafts:
        console.print("[dim]保存されている下書きはありません。[/dim]")
        return

    table = Table(title=f"ローカル下書き一覧 ({len(drafts)}件)")
    table.add_column("ID", style="bold cyan", justify="right")
    table.add_column("Status", no_wrap=True)
    table.add_column("本文", overflow="fold")
    table.add_column("メモ", style="dim")
    table.add_column("更新日時 (UTC)", style="dim", no_wrap=True)

    for d in drafts:
        st_color = (
            "yellow"
            if d.status == "draft"
            else "green"
            if d.status == "published"
            else "red"
        )
        snippet = d.content.replace("\n", " ")
        if len(snippet) > 55:
            snippet = snippet[:52] + "..."
        table.add_row(
            str(d.id),
            f"[{st_color}]{d.status}[/{st_color}]",
            snippet,
            d.note,
            d.updated_at.strftime("%Y-%m-%d %H:%M"),
        )
    console.print(table)


@draft_app.command("edit")
def draft_edit(
    ctx: typer.Context,
    draft_id: Annotated[int, typer.Argument(help="編集する下書きID")],
    text: Annotated[
        str | None,
        typer.Option("--text", "-t", help="エディタを開かず直接本文を上書きする"),
    ] = None,
    note: Annotated[str | None, typer.Option("--note", "-n", help="管理用メモを更新する")] = None,
) -> None:
    """下書きを編集する（--text 省略時は $EDITOR または Windows の notepad.exe を起動）"""
    app_ctx = get_app_context(ctx)
    service = DraftService(app_ctx)
    draft = service.get_draft(draft_id)

    new_content = text.strip() if text is not None else _open_external_editor(draft.content)
    if not new_content:
        raise XCliError("空の本文には更新できません。")

    updated = service.update_draft(draft_id, content=new_content, note=note)
    console.print(f"[bold green]下書き #{updated.id} を更新しました。[/bold green]")


@draft_app.command("publish")
def draft_publish(
    ctx: typer.Context,
    draft_id: Annotated[int, typer.Argument(help="投稿する下書きID")],
    force: Annotated[
        bool,
        typer.Option("--force", help="既に published 状態の下書きも強制的に再投稿する"),
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="確認プロンプトをスキップする")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="結果をJSON形式で出力する")] = False,
) -> None:
    """ローカル下書きをXへ投稿し、ステータスを published に更新する"""
    app_ctx = get_app_context(ctx)
    service = DraftService(app_ctx)
    draft = service.get_draft(draft_id)

    if not yes:
        console.print(Panel(draft.content, title=f"下書き #{draft_id} プレビュー", border_style="cyan"))
        typer.confirm("この下書きを投稿しますか？", abort=True)

    with console.status(f"[cyan]下書き #{draft_id} を投稿しています...[/cyan]"):
        post = service.publish_draft(draft_id, force_republish=force)

    if as_json:
        print_json(post.model_dump(mode="json"))
        return

    console.print(
        Panel(
            f"[bold green]下書き #{draft_id} を投稿しました![/bold green]\n"
            f"Post ID: {post.post_id}\n"
            f"URL: {post.url}",
            border_style="green",
        )
    )


@draft_app.command("rm")
def draft_rm(
    ctx: typer.Context,
    draft_id: Annotated[int, typer.Argument(help="削除する下書きID")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="確認プロンプトをスキップする")] = False,
) -> None:
    """ローカル下書きを削除する"""
    app_ctx = get_app_context(ctx)
    service = DraftService(app_ctx)
    if not yes:
        typer.confirm(f"ローカル下書き #{draft_id} を削除しますか？", abort=True)
    if service.remove_draft(draft_id):
        console.print(f"[green]下書き #{draft_id} を削除しました。[/green]")
    else:
        raise XCliError(f"下書き #{draft_id} が見つかりません。")


def _open_external_editor(initial_text: str) -> str:
    editor = os.environ.get("EDITOR") or ("notepad.exe" if sys.platform == "win32" else "vi")
    with tempfile.NamedTemporaryFile(
        mode="w+",
        suffix=".txt",
        encoding="utf-8",
        delete=False,
    ) as tmp:
        tmp.write(initial_text)
        tmp_path = Path(tmp.name)

    try:
        subprocess.run([editor, str(tmp_path)], check=True)
        return tmp_path.read_text(encoding="utf-8").strip()
    finally:
        tmp_path.unlink(missing_ok=True)
