"""`xcli auth` サブコマンド群（login / status / unlock / logout）"""

from __future__ import annotations

from typing import Annotated, Literal

import typer
from rich.panel import Panel
from rich.table import Table

from xcli.cli.state import console, get_app_context, print_json
from xcli.core.services.auth_service import AuthService

auth_app = typer.Typer(help="ブラウザCookie認証（CDP自動回収・手動入力）とセッション状態の管理")


@auth_app.command("login")
def auth_login(
    ctx: typer.Context,
    manual: Annotated[
        bool,
        typer.Option("--manual", "-m", help="SSH環境等向けに対話型マスク入力でCookieを登録する"),
    ] = False,
    provider: Annotated[
        Literal["cdp", "playwright", "manual"] | None,
        typer.Option("--provider", "-p", help="認証プロバイダを指定 (cdp / playwright / manual)"),
    ] = None,
    browser: Annotated[
        Literal["auto", "edge", "chrome"],
        typer.Option("--browser", "-b", help="CDP起動時に優先するブラウザ (Windows標準はedge優先)"),
    ] = "auto",
    verify: Annotated[
        bool,
        typer.Option("--verify/--no-verify", help="保存前にX内部APIへ疎通してアカウント情報を検証する"),
    ] = True,
) -> None:
    """ブラウザ（CDP / Playwright）または手動入力でXのCookieを安全に取得・保存する"""
    app_ctx = get_app_context(ctx)
    service = AuthService(app_ctx)

    chosen = "manual" if manual else (provider or app_ctx.config.auth.default_provider)

    if chosen == "manual":
        from xcli.auth.manual_provider import prompt_manual_cookies

        creds = prompt_manual_cookies(console)
    elif chosen == "cdp":
        from xcli.auth.cdp_provider import capture_cookies_via_cdp
        from xcli.core.config import get_browser_profile_dir

        pref_browser = browser if browser != "auto" else app_ctx.config.auth.preferred_browser
        profile_dir = get_browser_profile_dir(app_ctx.app_dir)
        console.print(
            Panel(
                "専用プロファイルでブラウザを起動します。\n"
                "開いたウィンドウで X にログインしてください（完了すると自動でウィンドウが閉じます）。",
                title="[bold cyan]CDP ブラウザ認証[/bold cyan]",
                border_style="cyan",
            )
        )
        creds = capture_cookies_via_cdp(
            profile_dir=profile_dir,
            preferred_browser=pref_browser,
            timeout_sec=app_ctx.config.auth.cdp_timeout_sec,
        )
    elif chosen == "playwright":
        from xcli.auth.playwright_provider import capture_cookies_via_playwright

        console.print("[cyan]Playwright ブラウザを起動しています... X にログインしてください。[/cyan]")
        creds = capture_cookies_via_playwright(
            profile_dir=app_ctx.app_dir / "playwright-profile",
            timeout_sec=app_ctx.config.auth.cdp_timeout_sec,
        )
    else:
        raise typer.BadParameter(f"未対応のプロバイダです: {chosen}")

    with console.status("[cyan]セッションを検証・暗号化保存しています...[/cyan]"):
        account, storage_used = service.complete_login(creds, verify_online=verify)

    storage_label = (
        "Windows 資格情報マネージャー / OS Keyring"
        if storage_used == "keyring"
        else f"ローカル制限ファイル ({app_ctx.app_dir / 'credentials.json'})"
    )
    console.print(
        Panel(
            f"[bold green]ログイン成功![/bold green]\n"
            f"アカウント: [bold]@{account.screen_name}[/bold] ({account.display_name})\n"
            f"ユーザーID: [dim]{account.account_id}[/dim]\n"
            f"保存先: {storage_label}",
            border_style="green",
        )
    )


@auth_app.command("status")
def auth_status(
    ctx: typer.Context,
    verify: Annotated[
        bool,
        typer.Option("--verify", "-v", help="実際にAPIリクエストを1回送信してCookie有効性を確認する"),
    ] = False,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="結果をJSON形式で出力する"),
    ] = False,
) -> None:
    """現在のログインアカウント・Cookie有無・サーキットブレーカー状態を表示する"""
    app_ctx = get_app_context(ctx)
    service = AuthService(app_ctx)
    report = service.get_status(verify_online=verify)

    if as_json:
        print_json(
            {
                "logged_in": report.account is not None and report.has_credentials,
                "account": report.account.model_dump(mode="json") if report.account else None,
                "has_credentials": report.has_credentials,
                "backend": report.backend_name,
                "online_verified": report.online_verified,
                "guard_state": report.guard_state.model_dump(mode="json")
                if report.guard_state
                else None,
                "data_dir": str(app_ctx.app_dir),
            }
        )
        return

    if not report.account:
        console.print("[yellow]未ログイン状態です。`xcli auth login` を実行してください。[/yellow]")
        raise typer.Exit(code=1)

    guard = report.guard_state
    circuit = guard.circuit_status if guard else "CLOSED"
    circuit_style = "green" if circuit == "CLOSED" else "bold red"

    table = Table(title="xcli 認証・保護ステータス", show_header=False, box=None, pad_edge=True)
    table.add_column("Key", style="bold cyan", width=22)
    table.add_column("Value")

    table.add_row("アカウント", f"@{report.account.screen_name} ({report.account.display_name})")
    table.add_row("ユーザーID", report.account.account_id)
    table.add_row(
        "Cookie保存状態",
        "[green]有効 (保存済み)[/green]" if report.has_credentials else "[red]未検出[/red]",
    )
    table.add_row("通信バックエンド", report.backend_name)
    table.add_row("サーキットブレーカー", f"[{circuit_style}]{circuit}[/{circuit_style}]")
    if guard and guard.trip_reason:
        table.add_row("遮断理由", f"[red]{guard.trip_reason}[/red]")
    if guard and guard.cooldown_until:
        table.add_row("再開予定時刻", guard.cooldown_until.isoformat())
    if report.online_verified:
        table.add_row("オンライン疎通確認", "[bold green]OK (セッション有効)[/bold green]")
    table.add_row("データディレクトリ", f"[dim]{app_ctx.app_dir}[/dim]")

    console.print(Panel(table, border_style="cyan"))


@auth_app.command("unlock")
def auth_unlock(ctx: typer.Context) -> None:
    """403や429で遮断（TRIPPED_LOCK / COOLDOWN）されたサーキットブレーカーを手動リセットする"""
    app_ctx = get_app_context(ctx)
    service = AuthService(app_ctx)
    state = service.unlock_circuit_breaker()
    console.print(
        f"[bold green]サーキットブレーカーを解除しました[/bold green] "
        f"(account_id={state.account_id}, status={state.circuit_status})"
    )


@auth_app.command("logout")
def auth_logout(
    ctx: typer.Context,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="確認プロンプトをスキップする")] = False,
) -> None:
    """保存されているCookie認証情報を削除する"""
    app_ctx = get_app_context(ctx)
    service = AuthService(app_ctx)
    if not yes:
        typer.confirm("現在アクティブなアカウントの保存済みCookieを削除しますか？", abort=True)
    removed = service.logout()
    if removed:
        console.print(f"[green]@{removed.screen_name} の認証情報を削除しました。[/green]")
    else:
        console.print("[yellow]削除対象のログインアカウントはありませんでした。[/yellow]")
