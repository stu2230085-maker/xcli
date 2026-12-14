"""CLI共通状態と出力ヘルパー"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from xcli.core.services.context import AppContext

console = Console()
err_console = Console(stderr=True)


@dataclass
class CliOptions:
    app_dir: Path | None = None
    account: str | None = None
    backend: str | None = None


def get_app_context(ctx: typer.Context) -> AppContext:
    opts: CliOptions = ctx.obj or CliOptions()
    return AppContext(
        app_dir=opts.app_dir,
        account_override=opts.account,
        backend_override=opts.backend,
    )


def print_json(data: Any) -> None:
    """PowerShell の ConvertFrom-Json と連携しやすい純粋なUTF-8 JSONを標準出力に出す"""
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2, default=str))
