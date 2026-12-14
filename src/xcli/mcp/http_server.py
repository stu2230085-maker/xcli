"""単一プロセス統合型 OAuth 2.1 + MCP Streamable HTTP サーバー（堅牢HTTP/1.1フレーミング実装）

Adapted in part from kuraneko1/gemini-desktop-commander-mcp (MIT License).
- Transfer-Encoding: chunked リクエストボディ解読（Google MCP クライアント対応）
- 未読リクエストボディの一元ドレイン & Lingering Close（HTTP/1.1 Keep-Alive desync防止）
- Windows SO_EXCLUSIVEADDRUSE（残存プロセスによるポート相乗り防止）
- GET /mcp SSE ストリーム維持とクライアント切断即時検知
"""

from __future__ import annotations

import contextlib
import json
import re
import selectors
import socket
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from xcli.mcp.oauth import HttpOutcome, OAuthEngine
from xcli.mcp.protocol_handler import McpProtocolDispatcher
from xcli.mcp.store import McpSecretStore

MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_CHUNKS = 4096
CLIENT_SOCKET_TIMEOUT = 30.0
DRAIN_TIMEOUT = 5.0
LINGER_TIMEOUT = 2.0
LINGER_MAX_BYTES = 1024 * 1024
TCP_KEEPALIVE_IDLE = 60
TCP_KEEPALIVE_INTERVAL = 15
TCP_KEEPALIVE_COUNT = 4
SSE_PING_INTERVAL = 25.0

_HEX_CHUNK_RE = re.compile(rb"^[0-9a-fA-F]{1,8}$")

_LOG_REDACT_PATTERNS = (
    "bearer",
    "code=",
    "secret",
    "access_token",
    "refresh_token",
    "owner_code",
    "xcli_at_",
    "xcli_rt_",
    "xcli_code_",
    "auth_token",
    "ct0",
)


def enable_tcp_keepalive(sock: socket.socket | None) -> None:
    """半開きTCP接続を約2分で検出できるようOS別TCP Keep-Aliveを有効化する"""
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except (OSError, AttributeError, ValueError):
        return

    idle, intvl = TCP_KEEPALIVE_IDLE, TCP_KEEPALIVE_INTERVAL
    if sys.platform == "win32":
        sio = getattr(socket, "SIO_KEEPALIVE_VALS", None)
        if sio is not None and hasattr(sock, "ioctl"):
            with contextlib.suppress(OSError, ValueError, TypeError):
                sock.ioctl(sio, (1, idle * 1000, intvl * 1000))
        opts: tuple[tuple[Any, int], ...] = (("TCP_KEEPCNT", TCP_KEEPALIVE_COUNT),)
    else:
        idle_opt = getattr(socket, "TCP_KEEPIDLE", None)
        if idle_opt is None and sys.platform == "darwin":
            idle_opt = getattr(socket, "TCP_KEEPALIVE", 0x10)
        opts = (
            (idle_opt, idle),
            ("TCP_KEEPINTVL", intvl),
            ("TCP_KEEPCNT", TCP_KEEPALIVE_COUNT),
        )

    for name, value in opts:
        opt = getattr(socket, name, None) if isinstance(name, str) else name
        if opt is None:
            continue
        with contextlib.suppress(OSError, ValueError, TypeError):
            sock.setsockopt(socket.IPPROTO_TCP, opt, value)


def lingering_close(sock: socket.socket) -> None:
    """未読バイトが残るソケットでRSTによるエラー応答消失を防ぐハーフクローズ吸収"""
    with contextlib.suppress(OSError, ValueError):
        sock.shutdown(socket.SHUT_WR)
        deadline = time.monotonic() + LINGER_TIMEOUT
        total = 0
        while total < LINGER_MAX_BYTES:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            sock.settimeout(left)
            data = sock.recv(65536)
            if not data:
                break
            total += len(data)


class XcliMcpHttpServer(ThreadingHTTPServer):
    """単一プロセス統合 OAuth 2.1 + MCP Streamable HTTP サーバー"""

    daemon_threads = True
    # Windows の SO_REUSEADDR は別プロセスによる同一ポート横取りを許すため無効化する
    allow_reuse_address = sys.platform != "win32"

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        store: McpSecretStore,
        oauth: OAuthEngine,
        mcp_dispatcher: McpProtocolDispatcher,
        quiet: bool = False,
    ) -> None:
        self.store = store
        self.oauth = oauth
        self.mcp_dispatcher = mcp_dispatcher
        self.quiet = quiet
        self.shutdown_event = threading.Event()
        super().__init__(server_address, McpHttpRequestHandler)

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            with contextlib.suppress(OSError):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def server_close(self) -> None:
        self.shutdown_event.set()
        super().server_close()


class McpHttpRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "xcli-mcp/0.1"
    sys_version = ""

    _body_state: str = "none"
    _body_error: tuple[int, str] | None = None
    _last_status: int = 0
    _final_headers_sent: bool = False
    _conn_close_sent: bool = False
    _linger: bool = False

    @property
    def app_server(self) -> XcliMcpHttpServer:
        return self.server  # type: ignore[return-value]

    def setup(self) -> None:
        super().setup()
        enable_tcp_keepalive(self.connection)
        self.connection.settimeout(CLIENT_SOCKET_TIMEOUT)

    def handle_one_request(self) -> None:
        self._body_state = "none"
        self._body_error = None
        self._last_status = 0
        self._final_headers_sent = False
        self._conn_close_sent = False
        self.connection.settimeout(CLIENT_SOCKET_TIMEOUT)
        super().handle_one_request()

    def finish(self) -> None:
        try:
            super().finish()
        finally:
            if self._linger:
                self._linger = False
                lingering_close(self.connection)

    def log_message(self, fmt: str, *args: Any) -> None:
        if self.app_server.quiet:
            return
        msg = " ".join(str(a) for a in args).replace("\r", "\\r").replace("\n", "\\n")
        low = msg.lower()
        if any(pat in low for pat in _LOG_REDACT_PATTERNS):
            msg = "[redacted]"
        print(f"[xcli-mcp] {self.address_string()} {msg}", flush=True)

    # ---- HTTP/1.1 Body Framing & Keep-Alive Drain ----

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        te_vals = self.headers.get_all("Transfer-Encoding") or []
        cl_vals = self.headers.get_all("Content-Length") or []
        if te_vals or any(v.strip() != "0" for v in cl_vals):
            self._body_state = "pending"
        return True

    def send_response_only(self, code: int, message: str | None = None) -> None:
        self._last_status = code
        super().send_response_only(code, message)

    def send_header(self, keyword: str, value: str) -> None:
        if keyword.lower() == "connection" and str(value).strip().lower() == "close":
            self._conn_close_sent = True
        super().send_header(keyword, value)

    def end_headers(self) -> None:
        if not self._final_headers_sent and self._last_status >= 200:
            self._final_headers_sent = True
            self._settle_request_body()
        super().end_headers()

    def _settle_request_body(self) -> None:
        if self._body_state == "pending":
            self._drain_body()
        if self._body_state in ("pending", "bad"):
            self.close_connection = True
            self._linger = True
        if self.close_connection and not self._conn_close_sent:
            self.send_header("Connection", "close")

    def _drain_body(self) -> None:
        prev = self.connection.gettimeout()
        try:
            self.connection.settimeout(min(DRAIN_TIMEOUT, prev) if prev else DRAIN_TIMEOUT)
            _data, err = self._read_request_body()
        except (OSError, ValueError):
            err = (400, "timeout or reset while discarding unread body")
        finally:
            with contextlib.suppress(OSError):
                self.connection.settimeout(prev)
        self._body_state = "bad" if err else "done"

    def _read_body_or_send_error(self) -> bytes | None:
        data, err = self._read_request_body()
        if err is not None:
            self._body_state = "bad"
            self._body_error = err
            self.close_connection = True
            status, _reason = err
            if status == 413:
                self._write_outcome(
                    HttpOutcome.json_resp(
                        413,
                        {
                            "error": "too_large",
                            "error_description": f"request body exceeds {MAX_BODY_BYTES} bytes",
                        },
                    )
                )
            else:
                self._write_outcome(
                    HttpOutcome.json_resp(
                        400,
                        {
                            "error": "invalid_request",
                            "error_description": "malformed request body framing",
                        },
                    )
                )
            return None
        self._body_state = "done"
        return data

    def _read_request_body(self) -> tuple[bytes | None, tuple[int, str] | None]:
        te_vals = self.headers.get_all("Transfer-Encoding") or []
        cl_vals = self.headers.get_all("Content-Length") or []
        if te_vals and cl_vals:
            return None, (400, "both Transfer-Encoding and Content-Length")
        if te_vals:
            tokens = [t.strip().lower() for v in te_vals for t in v.split(",") if t.strip()]
            if tokens != ["chunked"]:
                return None, (400, "unsupported Transfer-Encoding")
            return self._read_chunked()
        if len(cl_vals) > 1:
            return None, (400, "multiple Content-Length headers")
        if cl_vals:
            raw_cl = cl_vals[0].strip()
            if not (raw_cl.isascii() and raw_cl.isdigit()):
                return None, (400, "invalid Content-Length")
            length = int(raw_cl)
            if length > MAX_BODY_BYTES:
                return None, (413, f"Content-Length {length} over limit")
            if length == 0:
                return b"", None
            data = self.rfile.read(length)
            if len(data) != length:
                return None, (400, "body shorter than Content-Length")
            return data, None
        return b"", None

    def _read_chunked(self) -> tuple[bytes | None, tuple[int, str] | None]:
        out = bytearray()
        chunks = 0
        while True:
            chunks += 1
            if chunks > MAX_CHUNKS:
                return None, (413, "too many chunks")
            line = self.rfile.readline(4096)
            if not line or not line.endswith(b"\r\n"):
                return None, (400, "bad chunk size line")
            size_tok = line[:-2].split(b";", 1)[0].strip()
            if not _HEX_CHUNK_RE.match(size_tok):
                return None, (400, "bad chunk size")
            size = int(size_tok, 16)
            if size == 0:
                for _ in range(64):
                    trailer = self.rfile.readline(4096)
                    if trailer == b"\r\n":
                        return bytes(out), None
                    if not trailer or not trailer.endswith(b"\r\n"):
                        return None, (400, "bad chunked trailer")
                return None, (400, "too many trailer lines")
            if len(out) + size > MAX_BODY_BYTES:
                return None, (413, "chunked body over limit")
            chunk = self.rfile.read(size)
            if len(chunk) != size:
                return None, (400, "truncated chunk")
            out += chunk
            if self.rfile.read(2) != b"\r\n":
                return None, (400, "missing CRLF after chunk")

    # ---- HTTP Verb Entrypoints ----

    def do_OPTIONS(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        self.send_response(204)
        if path != "/oauth/authorize":
            self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self) -> None:
        self._route()

    def do_GET(self) -> None:
        self._route()

    def do_POST(self) -> None:
        self._route()

    def do_DELETE(self) -> None:
        self._route()

    def do_PUT(self) -> None:
        self._route()

    def do_PATCH(self) -> None:
        self._route()

    # ---- Routing ----

    def _route(self) -> None:
        try:
            self._dispatch()
        except TimeoutError:
            raise
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except Exception:
            self.close_connection = True
            if not self._final_headers_sent:
                self._headers_buffer = []  # type: ignore[attr-defined]
                with contextlib.suppress(OSError):
                    self._write_outcome(HttpOutcome.json_resp(500, {"error": "server_error"}))

    def _dispatch(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        oauth = self.app_server.oauth

        if path == "/healthz":
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
                self.wfile.flush()
            return

        if path == "/.well-known/oauth-protected-resource":
            self._write_outcome(oauth.protected_resource_metadata())
            return

        if path == "/.well-known/oauth-authorization-server":
            self._write_outcome(oauth.authorization_server_metadata())
            return

        if path == "/oauth/register":
            if self.command != "POST":
                self._write_outcome(HttpOutcome.json_resp(405, {"error": "method_not_allowed"}))
                return
            raw = self._read_body_or_send_error()
            if raw is not None:
                self._write_outcome(oauth.handle_register(raw))
            return

        if path == "/oauth/authorize":
            cookies = self.headers.get_all("Cookie") or []
            if self.command == "GET":
                outcome = oauth.handle_authorize_get(parsed.query, cookies)
                if outcome.status == 200:
                    self._record_pending_authorize(parsed.query)
                self._write_outcome(outcome)
            elif self.command == "POST":
                raw = self._read_body_or_send_error()
                if raw is not None:
                    self._write_outcome(oauth.handle_authorize_post(raw, cookies))
            else:
                self._write_outcome(HttpOutcome.json_resp(405, {"error": "method_not_allowed"}))
            return

        if path == "/oauth/token":
            if self.command != "POST":
                self._write_outcome(HttpOutcome.json_resp(405, {"error": "method_not_allowed"}))
                return
            raw = self._read_body_or_send_error()
            if raw is not None:
                ctype = self.headers.get("Content-Type") or ""
                auth_hdr = self.headers.get("Authorization") or ""
                self._write_outcome(oauth.handle_token(raw, ctype, auth_hdr))
            return

        if path == "/mcp":
            self._handle_mcp_endpoint()
            return

        self._write_outcome(HttpOutcome.json_resp(404, {"error": "not_found"}))

    # ---- /mcp Streamable HTTP Endpoint ----

    def _handle_mcp_endpoint(self) -> None:
        token = self._extract_bearer_token()
        ok, _who = self.app_server.store.check_bearer_token(token)
        if not ok:
            self._write_outcome(
                HttpOutcome.json_resp(
                    401,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32001,
                            "message": (
                                "missing or invalid Bearer token. Discover OAuth metadata at "
                                f"{self.app_server.oauth.public_base}/.well-known/oauth-protected-resource"
                            ),
                        },
                    },
                    {
                        "WWW-Authenticate": self.app_server.oauth.www_authenticate_header(),
                        "Access-Control-Allow-Origin": "*",
                    },
                )
            )
            return

        if self.command == "HEAD":
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        session_id = self.headers.get("Mcp-Session-Id")

        if self.command == "DELETE":
            self.app_server.mcp_dispatcher.delete_session(session_id)
            self.send_response(204)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if self.command == "GET":
            self._handle_mcp_sse_stream(session_id)
            return

        if self.command == "POST":
            raw = self._read_body_or_send_error()
            if raw is None:
                return
            status, extra_hdrs, resp_bytes = self.app_server.mcp_dispatcher.handle_post_jsonrpc(
                raw, session_id
            )
            self.send_response(status)
            self._send_cors_headers()
            for k, v in extra_hdrs.items():
                self.send_header(k, v)
            if resp_bytes:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if resp_bytes:
                self.wfile.write(resp_bytes)
                self.wfile.flush()
            return

        self._write_outcome(HttpOutcome.json_resp(405, {"error": "method_not_allowed"}))

    def _handle_mcp_sse_stream(self, session_id: str | None) -> None:
        """GET /mcp SSE ストリーム: 即座にヘッダと初期コメントをフラッシュし、切断検知まで維持する"""
        accept = (self.headers.get("Accept") or "").lower()
        if accept and "text/event-stream" not in accept and "*/*" not in accept:
            self._write_outcome(HttpOutcome.json_resp(406, {"error": "not_acceptable"}))
            return

        self.app_server.mcp_dispatcher.touch_session(session_id)
        self.close_connection = True
        self.send_response(200)
        self._send_cors_headers()
        if session_id:
            self.send_header("Mcp-Session-Id", session_id)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        if not self._write_sse_chunk(b": connected\n\n"):
            return

        # クライアント切断 (EOF / RST) とサーバー停止イベントを同時に監視する
        sel = selectors.DefaultSelector()
        try:
            sel.register(self.connection, selectors.EVENT_READ)
            last_ping = time.monotonic()
            while not self.app_server.shutdown_event.is_set():
                ready = sel.select(timeout=1.0)
                if ready:
                    try:
                        incoming = self.connection.recv(4096)
                    except (BlockingIOError, InterruptedError):
                        continue
                    except OSError:
                        break
                    if not incoming:
                        break
                now = time.monotonic()
                if now - last_ping >= SSE_PING_INTERVAL:
                    if not self._write_sse_chunk(b": ping\n\n"):
                        break
                    last_ping = now
        finally:
            sel.close()

    def _write_sse_chunk(self, payload: bytes) -> bool:
        frame = f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n"
        try:
            self.wfile.write(frame)
            self.wfile.flush()
            return True
        except OSError:
            return False

    # ---- Common Helpers ----

    def _extract_bearer_token(self) -> str | None:
        auth = self.headers.get("Authorization") or ""
        if not auth.lower().startswith("bearer "):
            return None
        return auth[7:].strip() or None

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, HEAD, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Authorization, Accept, Mcp-Session-Id, Last-Event-ID",
        )
        self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id")

    def _write_outcome(self, outcome: HttpOutcome) -> None:
        self.send_response(outcome.status)
        if outcome.body or outcome.status == 200:
            self.send_header("Content-Type", outcome.content_type)
        self.send_header("Content-Length", str(len(outcome.body)))
        for k, v in outcome.headers.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD" and outcome.body:
            self.wfile.write(outcome.body)
            self.wfile.flush()

    def _record_pending_authorize(self, raw_query: str) -> None:
        """承認代行補助 (approve-latest) 用に最新の未承認リクエストパラメータのみ 0600 で記録する"""
        pending_file = self.app_server.store.mcp_dir / "pending_authorize.json"
        record = {
            "recorded_at": time.time(),
            "query": raw_query,
        }
        with contextlib.suppress(OSError):
            self.app_server.store.write_secret_file(
                pending_file, json.dumps(record, ensure_ascii=False)
            )
