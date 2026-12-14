"""`xcli mcp` サブコマンド群（serve / init / status / revoke / test / approve-latest）"""

from __future__ import annotations

import threading
import urllib.request
from typing import Annotated

import typer
from rich.panel import Panel
from rich.table import Table

from xcli.cli.state import CliOptions, console, get_app_context, print_json
from xcli.core.config import McpMode, get_mcp_dir
from xcli.core.exceptions import ConfigError, XCliError
from xcli.mcp.approve_helper import (
    approve_latest_pending,
    run_mcp_self_test,
    serve_oneshot_redirect,
)
from xcli.mcp.http_server import XcliMcpHttpServer
from xcli.mcp.oauth import OAuthEngine
from xcli.mcp.protocol_handler import McpProtocolDispatcher
from xcli.mcp.store import McpSecretStore, normalize_public_base_url
from xcli.mcp.tools import McpToolRegistry
from xcli.mcp.tunnel import ExposeProvider, TunnelSession, start_exposure_tunnel

mcp_app = typer.Typer(
    help="Web版Gemini等向け 単一プロセス統合 OAuth 2.1 + MCP Streamable HTTP サーバー管理"
)


@mcp_app.command("init")
def mcp_init(
    ctx: typer.Context,
    show_owner_code: Annotated[
        bool,
        typer.Option(
            "--show-owner-code",
            help="生成済みの owner_code を端末に表示する（※AIエージェント実行時は使用禁止）",
        ),
    ] = False,
) -> None:
    """~/.xcli/mcp/ に OAuth 秘密鍵ファイル群 (0600) を初期生成する"""
    app_ctx = get_app_context(ctx)
    store = McpSecretStore(get_mcp_dir(app_ctx.app_dir))
    created = store.ensure_initialized()

    lines = [
        f"MCP秘密ディレクトリ: [dim]{store.mcp_dir}[/dim]",
        f"新規作成ファイル数: [bold]{len(created)}[/bold]",
        f"owner_code パス: [cyan]{store.owner_code_file}[/cyan]",
    ]
    if show_owner_code:
        lines.append(f"owner_code (秘密値): [bold yellow]{store.read_owner_code()}[/bold yellow]")

    console.print(Panel("\n".join(lines), title="[bold green]MCP 初期化完了[/bold green]", border_style="green"))


@mcp_app.command("status")
def mcp_status(
    ctx: typer.Context,
    as_json: Annotated[bool, typer.Option("--json", help="JSON形式で出力する")] = False,
) -> None:
    """MCPサーバーの設定・発行済みトークン数・ローカル死活状態を表示する（秘密値は非表示）"""
    app_ctx = get_app_context(ctx)
    mcp_cfg = app_ctx.config.mcp
    store = McpSecretStore(get_mcp_dir(app_ctx.app_dir))
    data = store.load_store()
    store.purge_expired(data)

    health_url = f"http://{mcp_cfg.listen_host}:{mcp_cfg.listen_port}/healthz"
    running = _probe_healthz(health_url)

    summary = {
        "running": running,
        "listen": f"{mcp_cfg.listen_host}:{mcp_cfg.listen_port}",
        "public_url": mcp_cfg.public_url,
        "default_mode": mcp_cfg.mode,
        "allow_delete": mcp_cfg.allow_delete,
        "owner_code_exists": store.owner_code_file.exists(),
        "registered_clients": len(data.get("clients", {})),
        "active_access_tokens": len(data.get("access", {})),
        "active_refresh_tokens": len(data.get("refresh", {})),
        "mcp_dir": str(store.mcp_dir),
    }

    if as_json:
        print_json(summary)
        return

    table = Table(title="xcli MCP サーバーステータス", show_header=False, box=None)
    table.add_column("Key", style="bold cyan", width=24)
    table.add_column("Value")

    table.add_row("稼働状態 (/healthz)", "[bold green]稼働中 (ok)[/bold green]" if running else "[dim]停止中[/dim]")
    table.add_row("ローカル待ち受け", summary["listen"])
    table.add_row("設定済み公開URL", mcp_cfg.public_url or "[dim](未設定 / 起動時指定)[/dim]")
    table.add_row("既定の保護モード", f"[bold]{mcp_cfg.mode}[/bold]")
    table.add_row("owner_code ファイル", str(store.owner_code_file) if summary["owner_code_exists"] else "[yellow]未生成[/yellow]")
    table.add_row("登録済みDCRクライアント", f"{summary['registered_clients']} 件")
    table.add_row("有効アクセストークン", f"{summary['active_access_tokens']} 件 (TTL: {mcp_cfg.access_ttl_sec // 86400}日)")
    table.add_row("有効リフレッシュトークン", f"{summary['active_refresh_tokens']} 件 (非ローテーション: {not mcp_cfg.refresh_rotate})")
    console.print(Panel(table, border_style="cyan"))


@mcp_app.command("serve")
def mcp_serve(
    ctx: typer.Context,
    public_url: Annotated[
        str | None,
        typer.Option(
            "--public-url",
            envvar="XCLI_MCP_PUBLIC_URL",
            help="外部公開用のポートルートHTTPS URL (例: https://my-pc.tailxxxx.ts.net)",
        ),
    ] = None,
    expose: Annotated[
        ExposeProvider | None,
        typer.Option(
            "--expose",
            help="トンネルを自動起動・検出して公開 (お試し: ssh / cloudflared, 常用: tailscale)",
        ),
    ] = None,
    host: Annotated[
        str | None,
        typer.Option("--host", help="待ち受けホスト（原則 127.0.0.1 固定）"),
    ] = None,
    port: Annotated[
        int | None,
        typer.Option("--port", "-p", min=1, max=65535, help="待ち受けポート（既定: 8020）"),
    ] = None,
    mode: Annotated[
        McpMode | None,
        typer.Option("--mode", help="権限モード (read-only / draft-only / full)"),
    ] = None,
    read_only: Annotated[
        bool,
        typer.Option("--read-only", help="--mode read-only のショートカット（閲覧専用）"),
    ] = False,
    draft_only: Annotated[
        bool,
        typer.Option("--draft-only", help="--mode draft-only のショートカット（投稿を下書き止まりに隔離）"),
    ] = False,
    allow_delete: Annotated[
        bool,
        typer.Option("--allow-delete", help="--mode full 時に公開済み投稿の削除ツール (x_delete_post) も解禁する"),
    ] = False,
    allow_non_loopback: Annotated[
        bool,
        typer.Option("--allow-non-loopback", help="非推奨: 127.0.0.1 以外へのバインドを明示許可する"),
    ] = False,
) -> None:
    """単一プロセス統合 OAuth 2.1 + MCP Streamable HTTP サーバーを起動する"""
    app_ctx = get_app_context(ctx)
    opts: CliOptions = ctx.obj or CliOptions()
    mcp_cfg = app_ctx.config.mcp

    bind_host = host or mcp_cfg.listen_host
    bind_port = port or mcp_cfg.listen_port
    if bind_host not in ("127.0.0.1", "localhost", "::1") and not allow_non_loopback:
        raise ConfigError(
            f"セキュリティ保護のため `{bind_host}` への直接バインドは拒否されました。"
            "必ず `127.0.0.1` で待ち受け、HTTPSトンネル経由で公開してください。"
        )

    effective_mode = _resolve_mode(mode, read_only=read_only, draft_only=draft_only, default=mcp_cfg.mode)
    effective_delete = allow_delete or mcp_cfg.allow_delete

    store = McpSecretStore(get_mcp_dir(app_ctx.app_dir))
    store.ensure_initialized()

    tunnel_session: TunnelSession | None = None
    try:
        if expose is not None:
            console.print(f"[cyan]公開トンネル ({expose}) を起動・検出しています...[/cyan]")
            tunnel_session = start_exposure_tunnel(expose, bind_port)
            resolved_public = tunnel_session.public_url
        else:
            raw_pub = public_url or mcp_cfg.public_url or f"http://127.0.0.1:{bind_port}"
            resolved_public = normalize_public_base_url(raw_pub)

        oauth = OAuthEngine(
            store=store,
            config=mcp_cfg,
            public_base_url=resolved_public,
            active_mode=effective_mode,
        )
        tool_registry = McpToolRegistry(
            app_dir=app_ctx.app_dir,
            account_override=opts.account,
            backend_override=opts.backend,
            mode=effective_mode,
            allow_delete=effective_delete,
        )
        dispatcher = McpProtocolDispatcher(tool_registry)
        server = XcliMcpHttpServer(
            (bind_host, bind_port),
            store=store,
            oauth=oauth,
            mcp_dispatcher=dispatcher,
        )

        ephemeral_note = (
            "\n[yellow]※ お試しトンネルのため起動ごとにURLが変わります。常用時は Tailscale Funnel 等の固定URLを推奨します。[/yellow]"
            if expose in ("ssh", "cloudflared")
            else ""
        )
        console.print(
            Panel(
                f"[bold green]xcli MCP サーバー起動完了 (単一プロセス統合)[/bold green]\n"
                f"ローカル待ち受け : [cyan]http://{bind_host}:{bind_port}[/cyan]\n"
                f"Gemini 登録用URL : [bold yellow]{oauth.resource_url}[/bold yellow]\n"
                f"保護モード       : [bold]{effective_mode}[/bold] (allow_delete={effective_delete})\n"
                f"owner_code パス  : [dim]{store.owner_code_file}[/dim]"
                f"{ephemeral_note}",
                border_style="green",
            )
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            console.print("\n[yellow]サーバーを停止しています...[/yellow]")
        finally:
            server.server_close()
    finally:
        if tunnel_session is not None:
            tunnel_session.close()


@mcp_app.command("revoke")
def mcp_revoke(
    ctx: typer.Context,
    all_clients: Annotated[
        bool,
        typer.Option("--all", help="トークンだけでなく登録済みDCRクライアント定義もすべて削除する"),
    ] = False,
    rotate_owner_code: Annotated[
        bool,
        typer.Option("--rotate-owner-code", help="owner_code パスワード自体も新しい乱数へ再生成する"),
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="確認プロンプトをスキップする")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="JSON形式で出力する")] = False,
) -> None:
    """緊急全失効: 発行済みアクセストークン・リフレッシュトークン・承認Cookieを即座に全無効化する"""
    app_ctx = get_app_context(ctx)
    store = McpSecretStore(get_mcp_dir(app_ctx.app_dir))

    if not yes:
        typer.confirm(
            "発行済みの全MCPトークンとワンクリック承認Cookieを即座に失効させますか？（Gemini側で再承認が必要になります）",
            abort=True,
        )

    summary = store.revoke_all(clear_clients=all_clients, rotate_owner_code=rotate_owner_code)

    if as_json:
        print_json(summary.__dict__)
        return

    console.print(
        Panel(
            f"[bold green]全トークン・Cookie署名鍵を即時失効・ローテーションしました[/bold green]\n"
            f"破棄アクセストークン   : {summary.revoked_access_tokens} 件\n"
            f"破棄リフレッシュトークン: {summary.revoked_refresh_tokens} 件\n"
            f"破棄認可コード         : {summary.revoked_codes} 件\n"
            f"削除DCRクライアント    : {summary.cleared_clients} 件\n"
            f"cookie_secret / master_bearer 再生成: 完了\n"
            f"owner_code 再生成      : {'完了' if summary.rotated_owner_code else '維持'}",
            title="[bold red]Emergency Revoke Completed[/bold red]",
            border_style="green",
        )
    )


@mcp_app.command("test")
def mcp_test(
    ctx: typer.Context,
    url: Annotated[
        str | None,
        typer.Option("--url", help="稼働中のローカルMCPサーバーURL（省略時は一時サーバーを自動起動して検証）"),
    ] = None,
) -> None:
    """OAuth 2.1 (DCR/PKCE/ワンクリック/非信頼ホスト拒否) + HTTP Keep-Alive/Chunked + MCP の全フロー自己検証を実行する"""
    app_ctx = get_app_context(ctx)
    store = McpSecretStore(get_mcp_dir(app_ctx.app_dir))
    store.ensure_initialized()

    temp_server: XcliMcpHttpServer | None = None
    try:
        if url:
            target_url = url.rstrip("/")
        else:
            default_local = f"http://{app_ctx.config.mcp.listen_host}:{app_ctx.config.mcp.listen_port}"
            if _probe_healthz(f"{default_local}/healthz"):
                target_url = default_local
            else:
                temp_server, target_url = _start_ephemeral_test_server(app_ctx, store)

        console.print(f"[cyan]MCP 全フロー自己検証を実行中 ({target_url})...[/cyan]")
        steps = run_mcp_self_test(target_url, store)
        for s in steps:
            console.print(f"  [green]✓[/green] {s}")
        console.print("\n[bold green]ALL PASS: OAuth 2.1・HTTPフレーミング・MCPツール連携すべて正常です！[/bold green]")
    finally:
        if temp_server is not None:
            temp_server.shutdown()
            temp_server.server_close()


@mcp_app.command("approve-latest")
def mcp_approve_latest(
    ctx: typer.Context,
    redirect_port: Annotated[
        int,
        typer.Option("--redirect-port", help="ワンショット短縮リダイレクト用ローカルポート (0=自動割当)"),
    ] = 18799,
) -> None:
    """【要ユーザー明示同意】保留中の最新OAuth承認をホスト内で解決し、長大state破損を防ぐワンショットURLを発行する"""
    app_ctx = get_app_context(ctx)
    store = McpSecretStore(get_mcp_dir(app_ctx.app_dir))
    local_base = f"http://{app_ctx.config.mcp.listen_host}:{app_ctx.config.mcp.listen_port}"

    typer.confirm(
        "保留中の OAuth 接続要求をこのマシンの owner_code で承認しますか？（心当たりのない接続要求には No を選んでください）",
        abort=True,
    )
    location = approve_latest_pending(local_base, store)
    short_url, thread, _srv = serve_oneshot_redirect(location, bind_port=redirect_port, ttl_sec=180)
    console.print(
        Panel(
            f"以下のワンショットURLを接続開始したブラウザで開いてください（初回アクセスまたは180秒で自動消滅します）:\n\n"
            f"[bold yellow]{short_url}[/bold yellow]\n\n"
            "[dim]※ リモート公開経由で開く場合は Tailscale Funnel 等で一時ポート転送してください。Ctrl+C で中断できます。[/dim]",
            title="[bold green]ワンショット承認リダイレクト待機中[/bold green]",
            border_style="green",
        )
    )
    thread.join(timeout=185)


def _resolve_mode(
    explicit: McpMode | None,
    *,
    read_only: bool,
    draft_only: bool,
    default: McpMode,
) -> McpMode:
    flags = sum([explicit is not None, read_only, draft_only])
    if flags > 1:
        raise XCliError("`--mode`、`--read-only`、`--draft-only` は同時に複数指定できません。")
    if read_only:
        return "read-only"
    if draft_only:
        return "draft-only"
    return explicit or default


def _probe_healthz(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1.5) as resp:
            return resp.status == 200 and resp.read().strip() == b"ok"
    except Exception:
        return False


def _start_ephemeral_test_server(
    app_ctx: object,
    store: McpSecretStore,
) -> tuple[XcliMcpHttpServer, str]:
    from xcli.core.services.context import AppContext

    assert isinstance(app_ctx, AppContext)
    # ポートを先に確保するため一旦ダミー公開URLでバインドしてから実ポート番号でOAuthEngineを更新する
    dummy_oauth = OAuthEngine(
        store=store,
        config=app_ctx.config.mcp,
        public_base_url="http://127.0.0.1:8020",
    )
    tools = McpToolRegistry(app_dir=app_ctx.app_dir, mode="draft-only")
    dispatcher = McpProtocolDispatcher(tools)
    srv = XcliMcpHttpServer(
        ("127.0.0.1", 0),
        store=store,
        oauth=dummy_oauth,
        mcp_dispatcher=dispatcher,
        quiet=True,
    )
    actual_port = int(srv.server_address[1])
    base_url = f"http://127.0.0.1:{actual_port}"
    srv.oauth = OAuthEngine(
        store=store,
        config=app_ctx.config.mcp,
        public_base_url=base_url,
    )
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, base_url
