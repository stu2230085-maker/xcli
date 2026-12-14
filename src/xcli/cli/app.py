"""Typer ルートCLIアプリケーション構築"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from xcli import __version__
from xcli.cli.auth_cmd import auth_app
from xcli.cli.draft_cmd import draft_app
from xcli.cli.mcp_cmd import mcp_app
from xcli.cli.post_cmd import register_post_commands
from xcli.cli.state import CliOptions, console

app = typer.Typer(
    name="xcli",
    help="API不要・ブラウザCookie認証でXの投稿を安全に管理するCLIツール",
    no_args_is_help=True,
    add_completion=True,
)


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"xcli version {__version__}")
        raise typer.Exit()


@app.callback()
def main_callback(
    ctx: typer.Context,
    account: Annotated[
        str | None,
        typer.Option("--account", "-a", help="操作対象のアカウントIDまたは @screen_name を指定"),
    ] = None,
    backend: Annotated[
        str | None,
        typer.Option("--backend", help="通信バックエンドを一時上書き (curl_gql / twikit / playwright)"),
    ] = None,
    data_dir: Annotated[
        Path | None,
        typer.Option("--data-dir", envvar="XCLI_HOME", help="データ保存ディレクトリ (デフォルト: ~/.xcli)"),
    ] = None,
    version: Annotated[
        bool | None,
        typer.Option("--version", "-V", callback=_version_callback, is_eager=True, help="バージョンを表示"),
    ] = None,
) -> None:
    ctx.obj = CliOptions(app_dir=data_dir, account=account, backend=backend)


app.add_typer(auth_app, name="auth")
app.add_typer(draft_app, name="draft")
app.add_typer(mcp_app, name="mcp")
register_post_commands(app)
