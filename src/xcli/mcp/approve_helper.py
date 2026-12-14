"""MCP / OAuth 2.1 エンドツーエンド自己検証ランナー (xcli mcp test) & 承認代行補助

Adapted in part from kuraneko1/gemini-desktop-commander-mcp (MIT License).
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from xcli.core.exceptions import XCliError
from xcli.mcp.store import McpSecretStore


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def run_mcp_self_test(base_url: str, store: McpSecretStore) -> list[str]:
    """稼働中または一時起動した xcli mcp サーバーに対し、OAuth 2.1 + HTTP堅牢性 + MCP全フローを検証する"""
    base = base_url.rstrip("/")
    opener = urllib.request.build_opener(_NoRedirectHandler)
    owner = store.read_owner_code()
    if not owner:
        raise XCliError("owner_code が未生成です。先に `xcli mcp init` を実行してください。")

    passed_steps: list[str] = []

    def http_req(
        method: str,
        url: str,
        *,
        data: bytes | dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        raw: bool = False,
    ) -> tuple[int, dict[str, str], str]:
        hdrs = dict(headers or {})
        body_bytes: bytes | None = None
        if data is not None:
            if raw:
                assert isinstance(data, bytes)
                body_bytes = data
            else:
                assert isinstance(data, dict)
                body_bytes = urllib.parse.urlencode(data).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
        req = urllib.request.Request(url, data=body_bytes, method=method, headers=hdrs)
        try:
            with opener.open(req, timeout=15) as resp:
                return resp.status, dict(resp.headers.items()), resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers.items()), exc.read().decode("utf-8", "replace")

    untrusted_redirect = "https://example.com/callback"
    trusted_redirect = "https://oauth-redirect.googleusercontent.com/callback"
    subdomain_redirect = "https://unrelated.googleusercontent.com/callback"

    # 1. Discovery Metadata
    st, _, body = http_req("GET", f"{base}/.well-known/oauth-protected-resource")
    if st != 200 or "/mcp" not in body:
        raise XCliError(f"Step 1 Failed: protected-resource metadata ({st})")
    st, _, body = http_req("GET", f"{base}/.well-known/oauth-authorization-server")
    meta = json.loads(body)
    if st != 200 or "client_credentials" in meta.get("grant_types_supported", []):
        raise XCliError("Step 1 Failed: authorization-server metadata invalid")
    passed_steps.append("1. RFC 9728 / RFC 8414 メタデータ発見 & client_credentials 無効化確認 OK")

    # 2. DCR
    st, _, body = http_req(
        "POST",
        f"{base}/oauth/register",
        data=json.dumps(
            {
                "redirect_uris": [untrusted_redirect, trusted_redirect, subdomain_redirect],
                "client_name": "xcli-self-test",
            }
        ).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        raw=True,
    )
    if st != 201:
        raise XCliError(f"Step 2 Failed: DCR returned {st}: {body}")
    cli = json.loads(body)
    cid, csec = cli["client_id"], cli["client_secret"]
    passed_steps.append(f"2. Dynamic Client Registration (DCR) OK ({cid})")

    # 3. PKCE S256 + owner_code authorize
    verifier = secrets.token_urlsafe(32)
    chal = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    q = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": cid,
            "redirect_uri": untrusted_redirect,
            "state": "state123",
            "code_challenge": chal,
            "code_challenge_method": "S256",
            "scope": "mcp:read mcp:write",
        }
    )
    st, hdrs, body = http_req("GET", f"{base}/oauth/authorize?{q}")
    if st != 200 or 'name="owner_code"' not in body:
        raise XCliError(f"Step 3 Failed: authorize form ({st})")
    csp = next((v for k, v in hdrs.items() if k.lower() == "content-security-policy"), "")
    if "https:" not in csp or "frame-ancestors 'none'" not in csp:
        raise XCliError(f"Step 3 Failed: CSP header check ({csp})")

    st, hdrs, body = http_req(
        "POST",
        f"{base}/oauth/authorize",
        data={
            "client_id": cid,
            "redirect_uri": untrusted_redirect,
            "state": "state123",
            "scope": "mcp:read mcp:write",
            "code_challenge": chal,
            "code_challenge_method": "S256",
            "owner_code": owner,
        },
    )
    if st != 302:
        raise XCliError(f"Step 3 Failed: authorize POST ({st}: {body})")
    loc = next((v for k, v in hdrs.items() if k.lower() == "location"), "")
    code = urllib.parse.parse_qs(urllib.parse.urlsplit(loc).query)["code"][0]
    set_cookie = next((v for k, v in hdrs.items() if k.lower() == "set-cookie"), "")
    if "xcli_mcp_owner=" not in set_cookie:
        raise XCliError("Step 3 Failed: signed owner cookie not issued")
    cookie_pair = set_cookie.split(";", 1)[0]
    passed_steps.append("3. PKCE (S256) + owner_code 認可 & 署名付きCookie発行 OK")

    # 4. Token Exchange & Non-rotating Refresh x2
    st, _, body = http_req(
        "POST",
        f"{base}/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": untrusted_redirect,
            "client_id": cid,
            "client_secret": csec,
            "code_verifier": verifier,
        },
    )
    if st != 200:
        raise XCliError(f"Step 4 Failed: token exchange ({st}: {body})")
    tok = json.loads(body)
    at, rt = tok["access_token"], tok["refresh_token"]

    for idx in (1, 2):
        st_ref, _, body_ref = http_req(
            "POST",
            f"{base}/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": rt,
                "client_id": cid,
                "client_secret": csec,
            },
        )
        if st_ref != 200:
            raise XCliError(f"Step 4 Failed: non-rotating refresh #{idx} ({st_ref}: {body_ref})")
    passed_steps.append("4. トークン交換 & 非ローテーション同一Refreshトークン連続更新 x2 OK")

    # 5. Trusted One-Click vs Untrusted Subdomain Protection
    qt = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": cid,
            "redirect_uri": trusted_redirect,
            "state": "st2",
            "code_challenge": chal,
            "code_challenge_method": "S256",
        }
    )
    st, _, body = http_req("GET", f"{base}/oauth/authorize?{qt}", headers={"Cookie": cookie_pair})
    if st != 200 or "ログイン済みです" not in body:
        raise XCliError("Step 5 Failed: trusted host did not render one-click UI")
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', body)
    if not m:
        raise XCliError("Step 5 Failed: csrf_token missing")

    # CSRF無しワンクリックは403拒否
    st_no_csrf, _, _ = http_req(
        "POST",
        f"{base}/oauth/authorize",
        data={
            "client_id": cid,
            "redirect_uri": trusted_redirect,
            "state": "st2",
            "code_challenge": chal,
            "code_challenge_method": "S256",
        },
        headers={"Cookie": cookie_pair},
    )
    if st_no_csrf != 403:
        raise XCliError(f"Step 5 Failed: missing CSRF was not rejected ({st_no_csrf})")

    # 正当なCookie+CSRFワンクリックは302成功
    st_ok, _, _ = http_req(
        "POST",
        f"{base}/oauth/authorize",
        data={
            "client_id": cid,
            "redirect_uri": trusted_redirect,
            "state": "st2",
            "code_challenge": chal,
            "code_challenge_method": "S256",
            "csrf_token": m.group(1),
        },
        headers={"Cookie": cookie_pair},
    )
    if st_ok != 302:
        raise XCliError(f"Step 5 Failed: trusted one-click approval returned {st_ok}")

    # 未登録サブドメイン (*.googleusercontent.com) は完全一致でないためワンクリック拒否
    q_sub = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": cid,
            "redirect_uri": subdomain_redirect,
            "state": "st3",
            "code_challenge": chal,
            "code_challenge_method": "S256",
        }
    )
    st_sub, _, body_sub = http_req(
        "GET", f"{base}/oauth/authorize?{q_sub}", headers={"Cookie": cookie_pair}
    )
    if st_sub != 200 or "ログイン済みです" in body_sub or "信頼リスト" not in body_sub:
        raise XCliError("Step 5 Failed: untrusted subdomain was not warned/blocked")
    passed_steps.append("5. 信頼ホスト限定ワンクリック承認 & Cookie紐付きCSRF & サブドメイン厳格拒否 OK")

    # 6. HTTP/1.1 Keep-Alive Unread Body Drain + Chunked MCP JSON-RPC
    u = urllib.parse.urlsplit(base)
    host = u.hostname or "127.0.0.1"
    port = u.port or 80
    with socket.create_connection((host, port), timeout=10) as sock:
        # 同一Keep-Alive接続上で未認証POST(ボディ付き) -> 401 の直後に /healthz が正常応答するか検証
        unauth_body = b'{"jsonrpc":"2.0","id":99,"method":"ping"}'
        pipelined = (
            f"POST /mcp HTTP/1.1\r\nHost: {host}:{port}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(unauth_body)}\r\n\r\n"
        ).encode("ascii") + unauth_body + (
            f"GET /healthz HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n"
        ).encode("ascii")
        sock.sendall(pipelined)
        raw_reply = b""
        while True:
            chunk = sock.recv(8192)
            if not chunk:
                break
            raw_reply += chunk
    if b"HTTP/1.1 401" not in raw_reply or b"HTTP/1.1 200" not in raw_reply:
        raise XCliError("Step 6 Failed: HTTP/1.1 keep-alive unread body drain failed")

    # Google MCP クライアント形式の Transfer-Encoding: chunked POST /mcp 検証
    conn = http.client.HTTPConnection(host, port, timeout=10)
    try:
        init_payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "xcli-self-test", "version": "0.1"},
                },
            }
        ).encode("utf-8")
        chunk_frame = f"{len(init_payload):x}\r\n".encode("ascii") + init_payload + b"\r\n0\r\n\r\n"
        conn.putrequest("POST", "/mcp")
        conn.putheader("Authorization", f"Bearer {at}")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        conn.send(chunk_frame)
        resp = conn.getresponse()
        init_body = json.loads(resp.read().decode("utf-8"))
        sess_id = resp.getheader("Mcp-Session-Id") or ""
        if resp.status != 200 or "serverInfo" not in init_body.get("result", {}):
            raise XCliError(f"Step 6 Failed: chunked MCP initialize ({resp.status})")

        list_payload = json.dumps(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        ).encode("utf-8")
        conn.request(
            "POST",
            "/mcp",
            body=list_payload,
            headers={
                "Authorization": f"Bearer {at}",
                "Content-Type": "application/json",
                "Mcp-Session-Id": sess_id,
            },
        )
        resp2 = conn.getresponse()
        tools_data = json.loads(resp2.read().decode("utf-8"))
        tool_names = [t["name"] for t in tools_data.get("result", {}).get("tools", [])]
        if resp2.status != 200 or "x_auth_status" not in tool_names:
            raise XCliError("Step 6 Failed: MCP tools/list did not return expected tools")
    finally:
        conn.close()

    passed_steps.append(
        f"6. HTTP/1.1 Keep-Alive 未読ボディドレイン & Chunked MCP JSON-RPC ({len(tool_names)} tools) OK"
    )
    return passed_steps


def approve_latest_pending(base_url: str, store: McpSecretStore) -> str:
    """保留中の最新 /oauth/authorize リクエストをホスト内部で owner_code 承認し、302遷移先URLを返す"""
    pending_file = store.mcp_dir / "pending_authorize.json"
    if not pending_file.exists():
        raise XCliError("保留中の OAuth 承認リクエストが見つかりません。先に Gemini 側で「接続」を押してください。")

    data = json.loads(pending_file.read_text(encoding="utf-8"))
    age = time.time() - float(data.get("recorded_at", 0))
    if age > 900:
        raise XCliError("保留中の承認リクエストが15分以上前のため期限切れです。Gemini側で再度接続を開始してください。")

    q = urllib.parse.parse_qs(str(data.get("query") or ""))
    g = lambda k: (q.get(k) or [""])[0]  # noqa: E731
    owner = store.read_owner_code()
    if not owner:
        raise XCliError("owner_code が読み取れません。")

    form_bytes = urllib.parse.urlencode(
        {
            "client_id": g("client_id"),
            "redirect_uri": g("redirect_uri"),
            "state": g("state"),
            "scope": g("scope") or "mcp:read mcp:write",
            "code_challenge": g("code_challenge"),
            "code_challenge_method": g("code_challenge_method") or "S256",
            "resource": g("resource"),
            "owner_code": owner,
        }
    ).encode("utf-8")

    opener = urllib.request.build_opener(_NoRedirectHandler)
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/oauth/authorize",
        data=form_bytes,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with opener.open(req, timeout=10) as resp:
        location = resp.headers.get("Location") or ""
    if not location:
        raise XCliError("承認POSTからリダイレクト先 Location を取得できませんでした。")

    pending_file.unlink(missing_ok=True)
    return location


def serve_oneshot_redirect(
    target_location: str,
    *,
    bind_host: str = "127.0.0.1",
    bind_port: int = 0,
    ttl_sec: int = 180,
) -> tuple[str, threading.Thread, ThreadingHTTPServer]:
    """約1,200文字の Google OAuth state 転記破損を防ぐ、192bitトークン付きワンショット302リダイレクタ"""
    token = secrets.token_urlsafe(24)
    expected_path = f"/go-{token}"
    fired = threading.Event()
    lock = threading.Lock()

    class _OneShotHandler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(10.0)

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            if self.path != expected_path:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            with lock:
                if fired.is_set():
                    self.send_response(410)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                fired.set()

            self.send_response(302)
            self.send_header("Location", target_location)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", "0")
            self.end_headers()
            threading.Thread(target=self.server.shutdown, daemon=True).start()

    srv = ThreadingHTTPServer((bind_host, bind_port), _OneShotHandler)
    actual_port = int(srv.server_address[1])
    short_url = f"http://{bind_host}:{actual_port}{expected_path}"

    def _run() -> None:
        timer = threading.Timer(ttl_sec, srv.shutdown)
        timer.daemon = True
        timer.start()
        try:
            srv.serve_forever()
        finally:
            timer.cancel()
            srv.server_close()

    t = threading.Thread(target=_run, daemon=True, name="xcli-oneshot-redirect")
    t.start()
    return short_url, t, srv
