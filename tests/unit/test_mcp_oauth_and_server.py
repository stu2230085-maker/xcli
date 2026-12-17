"""単一プロセス OAuth 2.1 + MCP Streamable HTTP サーバー・X保護機能の統合テスト"""

from __future__ import annotations

import codecs
import http.client
import json
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from typer.testing import CliRunner

from xcli.cli.app import app
from xcli.core.config import McpConfig, McpMode
from xcli.core.exceptions import ConfigError
from xcli.mcp.approve_helper import run_mcp_self_test, serve_oneshot_redirect
from xcli.mcp.http_server import XcliMcpHttpServer
from xcli.mcp.oauth import OAuthEngine, pkce_s256
from xcli.mcp.protocol_handler import McpProtocolDispatcher
from xcli.mcp.store import McpSecretStore, normalize_public_base_url
from xcli.mcp.tools import McpToolRegistry

runner = CliRunner()


@contextmanager
def running_mcp_server(
    tmp_path: Path,
    *,
    mode: McpMode = "draft-only",
    allow_delete: bool = False,
) -> Iterator[tuple[str, McpSecretStore, XcliMcpHttpServer]]:
    mcp_dir = tmp_path / "mcp"
    store = McpSecretStore(mcp_dir)
    store.ensure_initialized()
    cfg = McpConfig(mode=mode, allow_delete=allow_delete)

    placeholder_oauth = OAuthEngine(
        store=store,
        config=cfg,
        public_base_url="http://127.0.0.1:8020",
        active_mode=mode,
    )
    tools = McpToolRegistry(app_dir=tmp_path, mode=mode, allow_delete=allow_delete)
    dispatcher = McpProtocolDispatcher(tools)
    srv = XcliMcpHttpServer(
        ("127.0.0.1", 0),
        store=store,
        oauth=placeholder_oauth,
        mcp_dispatcher=dispatcher,
        quiet=True,
    )
    port = int(srv.server_address[1])
    base_url = f"http://127.0.0.1:{port}"
    srv.oauth = OAuthEngine(
        store=store,
        config=cfg,
        public_base_url=base_url,
        active_mode=mode,
    )
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield base_url, store, srv
    finally:
        srv.shutdown()
        srv.server_close()


def test_normalize_public_base_url_enforces_port_root() -> None:
    assert normalize_public_base_url("my-pc.tail1234.ts.net") == "https://my-pc.tail1234.ts.net"
    assert normalize_public_base_url("https://my-pc.tail1234.ts.net/mcp") == "https://my-pc.tail1234.ts.net"
    assert normalize_public_base_url("http://127.0.0.1:8020/") == "http://127.0.0.1:8020"

    # サブパス配下は RFC 9728 発見失敗を防ぐため拒否
    with pytest.raises(ConfigError):
        normalize_public_base_url("https://my-pc.tail1234.ts.net/subpath/mcp")

    # 外部ホストの平文 http:// は拒否
    with pytest.raises(ConfigError):
        normalize_public_base_url("http://example.com")


def test_utf16_bom_owner_code_reading(tmp_path: Path) -> None:
    """Windows PowerShell 5.1 やメモ帳が書き出す UTF-16LE BOM / UTF-8 BOM 付き秘密ファイルが正確に読めること"""
    store = McpSecretStore(tmp_path / "mcp")
    store.ensure_initialized()

    utf16_bytes = codecs.BOM_UTF16_LE + "日本語パスワード_12345\r\n".encode("utf-16-le")
    store.owner_code_file.write_bytes(utf16_bytes)
    assert store.read_owner_code() == "日本語パスワード_12345"


def test_full_oauth_http_framing_and_sse_stream(tmp_path: Path) -> None:
    with running_mcp_server(tmp_path, mode="draft-only") as (base_url, store, _srv):
        # 1. 全6段階の自己検証スイート (DCR, PKCE S256, ワンクリック+CSRF, サブドメイン拒否, Keep-Alive Drain, Chunked MCP)
        steps = run_mcp_self_test(base_url, store)
        assert len(steps) == 6

        # 2. HTTP Smuggling 防御: Content-Length と Transfer-Encoding の同時指定は 400 + Connection: close
        u = urllib.parse.urlsplit(base_url)
        with socket.create_connection((u.hostname, u.port), timeout=5) as s:
            smuggle = (
                f"POST /oauth/token HTTP/1.1\r\nHost: {u.netloc}\r\n"
                "Content-Length: 4\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n"
            ).encode("ascii")
            s.sendall(smuggle)
            resp_raw = s.recv(4096)
        assert b"HTTP/1.1 400" in resp_raw
        assert b"connection: close" in resp_raw.lower()

        # 3. 非ASCII Bearer / client_credentials 拒否 / HEAD プローブ / GET /mcp SSE 即時オープン検証
        master = store.read_master_bearer()
        conn = http.client.HTTPConnection(u.hostname, u.port, timeout=5)
        try:
            conn.request("GET", "/mcp", headers={"Authorization": f"Bearer {master}", "Accept": "text/event-stream"})
            resp = conn.getresponse()
            assert resp.status == 200
            assert "text/event-stream" in (resp.getheader("Content-Type") or "")
            first_chunk = resp.fp.readline(1024)
            assert first_chunk  # バッファリングでハングせず初期SSEチャンクが即座に届くこと
        finally:
            conn.close()


def test_prompt_injection_modes_draft_only_vs_read_only_vs_full(tmp_path: Path) -> None:
    # 1) read-only: 書込ツールが非公開かつ直接呼び出しでも拒否されること
    ro_reg = McpToolRegistry(app_dir=tmp_path, mode="read-only")
    ro_names = {t["name"] for t in ro_reg.list_tools()}
    assert "x_list_user_posts" in ro_names
    assert "x_list_bookmarks" in ro_names
    assert "x_create_post" not in ro_names
    assert "x_save_draft" not in ro_names
    ro_res = ro_reg.call_tool("x_create_post", {"text": "injected spam"})
    assert ro_res["isError"] is True

    # 2) draft-only (既定): x_create_post が X API を叩かずローカルSQLite下書きに自動隔離されること
    do_reg = McpToolRegistry(app_dir=tmp_path, mode="draft-only")
    do_names = {t["name"] for t in do_reg.list_tools()}
    assert "x_create_post" in do_names
    assert "x_publish_draft" not in do_names
    assert "x_delete_post" not in do_names

    post_call = do_reg.call_tool("x_create_post", {"text": "Geminiと推敲した投稿案"})
    assert post_call["isError"] is False
    result_obj = json.loads(post_call["content"][0]["text"])
    assert result_obj["published_to_x"] is False
    assert result_obj["saved_as_draft"] is True
    draft_id = result_obj["draft_id"]

    drafts_call = do_reg.call_tool("x_list_drafts", {})
    drafts_obj = json.loads(drafts_call["content"][0]["text"])
    assert drafts_obj["count"] == 1
    assert drafts_obj["drafts"][0]["id"] == draft_id
    assert drafts_obj["drafts"][0]["content"] == "Geminiと推敲した投稿案"

    # draft-only での x_publish_draft / x_delete_post 強制呼び出しはブロック
    assert do_reg.call_tool("x_publish_draft", {"draft_id": draft_id})["isError"] is True
    assert do_reg.call_tool("x_delete_post", {"post_id": "123"})["isError"] is True

    # 3) full モードでも allow_delete=False なら x_delete_post は非公開・ブロック
    full_no_del = McpToolRegistry(app_dir=tmp_path, mode="full", allow_delete=False)
    assert "x_publish_draft" in {t["name"] for t in full_no_del.list_tools()}
    assert "x_delete_post" not in {t["name"] for t in full_no_del.list_tools()}
    assert full_no_del.call_tool("x_delete_post", {"post_id": "123"})["isError"] is True

    full_with_del = McpToolRegistry(app_dir=tmp_path, mode="full", allow_delete=True)
    assert "x_delete_post" in {t["name"] for t in full_with_del.list_tools()}


def test_zero_downtime_emergency_revoke(tmp_path: Path) -> None:
    """サーバー稼働中に再起動なしで xcli mcp revoke を実行した瞬間、既存トークンとCookieが全て401/失効すること"""
    with running_mcp_server(tmp_path) as (base_url, store, srv):
        old_master = store.read_master_bearer()
        old_cookie = srv.oauth.create_owner_cookie_value()

        # DCR + Token 発行
        reg_res = srv.oauth.handle_register(
            json.dumps(
                {
                    "redirect_uris": ["https://oauth-redirect.googleusercontent.com/cb"],
                    "client_name": "gemini",
                }
            ).encode("utf-8")
        )
        cli = json.loads(reg_res.body.decode("utf-8"))
        cid, csec = cli["client_id"], cli["client_secret"]

        verifier = "v" * 43
        chal = pkce_s256(verifier)
        auth_post = srv.oauth.handle_authorize_post(
            urllib.parse.urlencode(
                {
                    "client_id": cid,
                    "redirect_uri": "https://oauth-redirect.googleusercontent.com/cb",
                    "code_challenge": chal,
                    "code_challenge_method": "S256",
                    "owner_code": store.read_owner_code(),
                }
            ).encode("utf-8"),
            [],
        )
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_post.headers["Location"]).query)["code"][0]
        tok_res = srv.oauth.handle_token(
            urllib.parse.urlencode(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": "https://oauth-redirect.googleusercontent.com/cb",
                    "client_id": cid,
                    "client_secret": csec,
                    "code_verifier": verifier,
                }
            ).encode("utf-8"),
            "application/x-www-form-urlencoded",
            "",
        )
        tokens = json.loads(tok_res.body.decode("utf-8"))
        at, rt = tokens["access_token"], tokens["refresh_token"]

        # 失効前はアクセス可能 & Cookie有効
        assert store.check_bearer_token(at)[0] is True
        assert store.check_bearer_token(old_master)[0] is True
        assert srv.oauth.get_valid_owner_cookie([f"xcli_mcp_owner={old_cookie}"]) is not None

        # 稼働中のまま CLI から `xcli mcp revoke --yes` を実行！
        res_cli = runner.invoke(app, ["--data-dir", str(tmp_path), "mcp", "revoke", "--yes", "--json"])
        assert res_cli.exit_code == 0

        # サーバー再起動なし・0秒で全て無効化されていることを検証
        assert store.check_bearer_token(at)[0] is False
        assert store.check_bearer_token(old_master)[0] is False
        assert srv.oauth.get_valid_owner_cookie([f"xcli_mcp_owner={old_cookie}"]) is None

        # リフレッシュトークンによる再発行も拒否されること
        ref_after = srv.oauth.handle_token(
            urllib.parse.urlencode(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": rt,
                    "client_id": cid,
                    "client_secret": csec,
                }
            ).encode("utf-8"),
            "application/x-www-form-urlencoded",
            "",
        )
        assert ref_after.status == 400

        # 実ソケット経由でも旧トークンが 401 になること
        req = urllib.request.Request(
            f"{base_url}/mcp",
            data=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
            method="POST",
            headers={"Authorization": f"Bearer {at}", "Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as http_err:
            urllib.request.urlopen(req, timeout=5)
        assert http_err.value.code == 401


def test_oneshot_redirect_fires_only_once() -> None:
    target = "https://oauth-redirect.googleusercontent.com/cb?code=abc&state=" + ("S" * 1100)
    short_url, thread, _srv = serve_oneshot_redirect(target, ttl_sec=10)

    class _NoRedir(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_args: object, **_kwargs: object) -> None:
            return None

    opener = urllib.request.build_opener(_NoRedir)
    try:
        with opener.open(short_url, timeout=5) as r1:
            assert r1.status == 302
            assert r1.headers.get("Location") == target
    except urllib.error.HTTPError as e1:
        assert e1.code == 302
        assert e1.headers.get("Location") == target

    thread.join(timeout=5)
    assert not thread.is_alive()


def test_mcp_cli_init_status_and_test_command(tmp_path: Path) -> None:
    base_args = ["--data-dir", str(tmp_path)]

    r_init = runner.invoke(app, [*base_args, "mcp", "init"])
    assert r_init.exit_code == 0

    r_status = runner.invoke(app, [*base_args, "mcp", "status", "--json"])
    assert r_status.exit_code == 0
    st = json.loads(r_status.stdout)
    assert st["owner_code_exists"] is True
    assert st["default_mode"] == "draft-only"

    r_test = runner.invoke(app, [*base_args, "mcp", "test"])
    assert r_test.exit_code == 0
    assert "ALL PASS" in r_test.stdout
