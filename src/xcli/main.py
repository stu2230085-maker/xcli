"""CLI実行エントリポイント（Windows PowerShell UTF-8対応・グローバル例外ハンドリング）"""

from __future__ import annotations

import contextlib
import sys

from rich.panel import Panel

from xcli.cli.app import app
from xcli.cli.state import err_console
from xcli.core.exceptions import (
    AuthNotConfiguredError,
    CircuitBreakerOpenError,
    XAccountLockedError,
    XAuthExpiredError,
    XCliError,
    XRateLimitError,
)


def _configure_windows_utf8() -> None:
    """Windows PowerShell (cp932等) で日本語・絵文字出力がクラッシュ・文字化けしないようUTF-8に再構成する"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(Exception):
                reconfigure(encoding="utf-8")


def run() -> None:
    _configure_windows_utf8()
    try:
        app()
    except CircuitBreakerOpenError as exc:
        err_console.print(
            Panel(
                f"[bold red]{exc}[/bold red]\n\n"
                "[dim]アカウントBAN・ロックを防ぐためリクエストを送信せずに停止しました。[/dim]",
                title="[bold red]Circuit Breaker Blocked[/bold red]",
                border_style="red",
            )
        )
        sys.exit(3)
    except (XAccountLockedError, XAuthExpiredError, XRateLimitError) as exc:
        err_console.print(
            Panel(
                f"[bold red]{exc}[/bold red]\n\n"
                "[dim]サーキットブレーカー状態を更新し、以降の自動通信を保護遮断しました。"
                "`xcli auth status` で状態を確認してください。[/dim]",
                title="[bold red]X API Safety Halt[/bold red]",
                border_style="red",
            )
        )
        sys.exit(2)
    except AuthNotConfiguredError as exc:
        err_console.print(f"[bold yellow]未認証:[/bold yellow] {exc}")
        sys.exit(1)
    except XCliError as exc:
        err_console.print(f"[bold red]エラー:[/bold red] {exc}")
        sys.exit(1)


if __name__ == "__main__":
    run()
