"""OAuth 2.1 認可サーバーエンジン（DCR, PKCE S256必須, 信頼ホスト限定ワンクリック承認, CookieバインドCSRF）

Adapted in part from kuraneko1/gemini-desktop-commander-mcp (MIT License).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import secrets
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

from xcli.core.config import McpConfig, McpMode
from xcli.mcp.store import McpSecretStore, ct_eq, new_prefixed_token, normalize_public_base_url

SCOPES = ["mcp:read", "mcp:write"]
OWNER_COOKIE_NAME = "xcli_mcp_owner"
CODE_TTL_SEC = 600   # 10分・単回使用
CSRF_TTL_SEC = 900   # 15分
MAX_REDIRECT_URIS = 10
MAX_REDIRECT_URI_LEN = 2048


@dataclass
class HttpOutcome:
    """HTTPフレームワーク非依存のレスポンス表現"""

    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    content_type: str = "application/json"

    @classmethod
    def json_resp(
        cls,
        status: int,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> HttpOutcome:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs = {
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
        }
        if extra_headers:
            hdrs.update(extra_headers)
        return cls(status=status, headers=hdrs, body=raw, content_type="application/json")


def is_valid_redirect_uri(uri: Any) -> bool:
    """RFC 3986 ASCII限定・https必須(loopbackのみhttp可)・フラグメント/userinfo禁止の厳格検証"""
    if not isinstance(uri, str) or not uri or "#" in uri or "\\" in uri:
        return False
    if len(uri) > MAX_REDIRECT_URI_LEN:
        return False
    if any(c.isspace() or ord(c) < 0x20 or ord(c) >= 0x7F for c in uri):
        return False
    try:
        u = urllib.parse.urlsplit(uri)
        _ = u.port
    except ValueError:
        return False
    if u.fragment or u.username is not None or u.password is not None:
        return False
    if u.scheme == "https" and u.hostname:
        return True
    return bool(u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1"))


def extract_redirect_host(uri: str) -> str:
    try:
        return (urllib.parse.urlsplit(uri).hostname or "").lower()
    except ValueError:
        return ""


def pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii", errors="strict")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class OAuthEngine:
    """Web版Gemini等のMCPクライアント向け OAuth 2.1 認可・トークン管理エンジン"""

    def __init__(
        self,
        *,
        store: McpSecretStore,
        config: McpConfig,
        public_base_url: str,
        active_mode: McpMode | None = None,
    ) -> None:
        self.store = store
        self.config = config
        self.public_base = normalize_public_base_url(public_base_url)
        self.resource_url = f"{self.public_base}/mcp"
        self.active_mode: McpMode = active_mode or config.mode
        self.trusted_hosts = {
            h.strip().lower() for h in config.trusted_redirect_hosts if h.strip()
        }

        self._rate_lock = threading.Lock()
        self._auth_fails: list[float] = []
        self._dcr_times: list[float] = []

    def www_authenticate_header(self) -> str:
        return f'Bearer resource_metadata="{self.public_base}/.well-known/oauth-protected-resource"'

    # ---- Metadata (RFC 9728 & RFC 8414) ----

    def protected_resource_metadata(self) -> HttpOutcome:
        return HttpOutcome.json_resp(
            200,
            {
                "resource": self.resource_url,
                "authorization_servers": [self.public_base],
                "scopes_supported": SCOPES,
                "bearer_methods_supported": ["header"],
            },
            {"Access-Control-Allow-Origin": "*"},
        )

    def authorization_server_metadata(self) -> HttpOutcome:
        return HttpOutcome.json_resp(
            200,
            {
                "issuer": self.public_base,
                "authorization_endpoint": f"{self.public_base}/oauth/authorize",
                "token_endpoint": f"{self.public_base}/oauth/token",
                "registration_endpoint": f"{self.public_base}/oauth/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": [
                    "client_secret_basic",
                    "client_secret_post",
                    "none",
                ],
                "scopes_supported": SCOPES,
            },
            {"Access-Control-Allow-Origin": "*"},
        )

    # ---- Dynamic Client Registration (RFC 7591) ----

    def handle_register(self, raw_body: bytes) -> HttpOutcome:
        ok_rate, retry_after = self._check_dcr_rate()
        if not ok_rate:
            return HttpOutcome.json_resp(
                429,
                {"error": "too_many_requests"},
                {"Retry-After": str(retry_after)},
            )

        try:
            req = json.loads(raw_body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return HttpOutcome.json_resp(400, {"error": "invalid_request"})
        if not isinstance(req, dict):
            return HttpOutcome.json_resp(400, {"error": "invalid_request"})

        redirect_uris = req.get("redirect_uris") or []
        if not isinstance(redirect_uris, list) or not redirect_uris:
            return HttpOutcome.json_resp(400, {"error": "invalid_redirect_uri"})
        if len(redirect_uris) > MAX_REDIRECT_URIS:
            return HttpOutcome.json_resp(
                400,
                {
                    "error": "invalid_redirect_uri",
                    "error_description": "too many redirect_uris",
                },
            )
        for u in redirect_uris:
            if not is_valid_redirect_uri(u):
                return HttpOutcome.json_resp(
                    400,
                    {
                        "error": "invalid_redirect_uri",
                        "error_description": f"bad redirect_uri: {str(u)[:200]}",
                    },
                )

        auth_method = str(req.get("token_endpoint_auth_method") or "client_secret_post")
        client_id = new_prefixed_token("xcli_cli", 12)
        client_secret = "" if auth_method == "none" else secrets.token_urlsafe(32)

        with self.store.lock:
            data = self.store.load_store()
            self.store.purge_expired(data)
            max_clients = self.config.dcr_max_clients
            if len(data["clients"]) >= max_clients:
                active_cids = {v.get("client_id") for v in data["access"].values()} | {
                    v.get("client_id") for v in data["refresh"].values()
                }
                evictable = sorted(
                    (int(v.get("created", 0)), k)
                    for k, v in data["clients"].items()
                    if k not in active_cids
                )
                while len(data["clients"]) >= max_clients and evictable:
                    _, old_cid = evictable.pop(0)
                    del data["clients"][old_cid]
                if len(data["clients"]) >= max_clients:
                    return HttpOutcome.json_resp(
                        429,
                        {
                            "error": "too_many_requests",
                            "error_description": "client registration limit reached",
                        },
                    )

            data["clients"][client_id] = {
                "secret": client_secret,
                "redirect_uris": redirect_uris,
                "name": str(req.get("client_name", ""))[:120],
                "created": int(time.time()),
            }
            self.store.save_store(data)

        resp_payload: dict[str, Any] = {
            "client_id": client_id,
            "redirect_uris": redirect_uris,
            "token_endpoint_auth_method": "none" if not client_secret else "client_secret_post",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": " ".join(SCOPES),
        }
        if client_secret:
            resp_payload["client_secret"] = client_secret
        return HttpOutcome.json_resp(201, resp_payload)

    # ---- Authorization Form & Submit ----

    def handle_authorize_get(self, query_string: str, cookie_headers: list[str]) -> HttpOutcome:
        q = urllib.parse.parse_qs(query_string)
        client_id = (q.get("client_id") or [""])[0]
        redirect_uri = (q.get("redirect_uri") or [""])[0]
        state = (q.get("state") or [""])[0]
        scope = (q.get("scope") or [" ".join(SCOPES)])[0]
        challenge = (q.get("code_challenge") or [""])[0]
        method = (q.get("code_challenge_method") or [""])[0]
        rtype = (q.get("response_type") or [""])[0]
        resource = (q.get("resource") or [""])[0]

        if rtype != "code" or not client_id or not redirect_uri:
            return HttpOutcome.json_resp(400, {"error": "invalid_request"})

        with self.store.lock:
            data = self.store.load_store()
            cli = data["clients"].get(client_id)

        if cli is None:
            return HttpOutcome.json_resp(
                400,
                {"error": "invalid_client", "error_description": "client is not registered"},
            )
        if redirect_uri not in cli.get("redirect_uris", []) or not is_valid_redirect_uri(
            redirect_uri
        ):
            return HttpOutcome.json_resp(400, {"error": "invalid_redirect_uri"})

        # OAuth 2.1 セキュリティ要件: 全クライアントに対し PKCE (S256) を必須化
        if not challenge or (method or "S256") != "S256":
            return HttpOutcome.json_resp(
                400,
                {
                    "error": "invalid_request",
                    "error_description": "PKCE (S256) code_challenge is required",
                },
            )
        method = "S256"

        esc = lambda v: html.escape(v or "", quote=True)  # noqa: E731
        cli_name = str(cli.get("name") or "").strip()
        who = (
            f"{esc(cli_name)}（<code>{esc(client_id)}</code>）"
            if cli_name
            else f"<code>{esc(client_id)}</code>"
        )

        cookie_val = self.get_valid_owner_cookie(cookie_headers)
        trusted = self.is_trusted_redirect(redirect_uri)
        rhost = extract_redirect_host(redirect_uri)

        if cookie_val and trusted:
            auth_block = "<p>ログイン済みです。ボタンを押すだけで承認できます。</p>"
        else:
            auth_block = (
                "<p>承認するにはこのマシンの <code>owner_code</code> を入力してください。</p>\n"
                '<p><input type="password" name="owner_code" placeholder="owner code" '
                'style="width:100%;padding:8px;box-sizing:border-box"></p>'
            )

        warn = ""
        if not trusted:
            warn = (
                '<p style="border:2px solid #c00;padding:10px;color:#900;background:#fff5f5">'
                f"⚠ リダイレクト先 <b>{esc(rhost)}</b> は信頼リスト"
                "（trusted_redirect_hosts）にありません。"
                "心当たりがなければ承認しないでください。承認すると、"
                "このマシンの X 操作権限がそのサイトに渡ります。</p>"
            )

        mode_badge = self._render_mode_badge()
        csrf = self.generate_csrf_token(cookie_val, client_id, redirect_uri)

        page_bytes = f"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>xcli MCP 接続の承認</title></head>
<body style="font-family:sans-serif;max-width:560px;margin:40px auto;padding:0 16px;line-height:1.5">
<h2>xcli MCP 接続の承認</h2>
<p>{mode_badge}</p>
<p>クライアント {who}（名前は自己申告で未検証）が <code>/mcp</code> へのアクセスを求めています。</p>
<p style="word-break:break-all">リダイレクト先: <b>{esc(rhost)}</b><br>
<span style="font-size:0.85em;color:#555"><code>{esc(redirect_uri)}</code></span></p>
{warn}
<form method="post" action="/oauth/authorize">
{auth_block}
<input type="hidden" name="csrf_token" value="{esc(csrf)}">
<input type="hidden" name="client_id" value="{esc(client_id)}">
<input type="hidden" name="redirect_uri" value="{esc(redirect_uri)}">
<input type="hidden" name="state" value="{esc(state)}">
<input type="hidden" name="scope" value="{esc(scope)}">
<input type="hidden" name="code_challenge" value="{esc(challenge)}">
<input type="hidden" name="code_challenge_method" value="{esc(method)}">
<input type="hidden" name="resource" value="{esc(resource)}">
<p><button type="submit" style="padding:10px 28px;font-size:1em;cursor:pointer">承認する</button></p>
</form></body></html>""".encode()

        # Chromiumは302リダイレクト連鎖の全ホップに form-action を適用するため https: を許可する
        ru_parts = urllib.parse.urlsplit(redirect_uri)
        form_action = "'self'"
        if ru_parts.scheme == "http" and ru_parts.netloc:
            form_action += f" http://{ru_parts.netloc}"
        form_action += " https:"

        headers = {
            "Cache-Control": "no-store",
            "Content-Security-Policy": (
                f"default-src 'none'; style-src 'unsafe-inline'; "
                f"form-action {form_action}; base-uri 'none'; frame-ancestors 'none'"
            ),
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }
        return HttpOutcome(
            status=200,
            headers=headers,
            body=page_bytes,
            content_type="text/html; charset=utf-8",
        )

    def handle_authorize_post(self, raw_body: bytes, cookie_headers: list[str]) -> HttpOutcome:
        form = urllib.parse.parse_qs(raw_body.decode("utf-8", errors="replace"))
        g = lambda k: (form.get(k) or [""])[0]  # noqa: E731

        client_id, redirect_uri = g("client_id"), g("redirect_uri")
        state = g("state")
        scope = g("scope") or " ".join(SCOPES)
        challenge = g("code_challenge")
        method = g("code_challenge_method") or "S256"
        resource = g("resource")

        cookie_val = self.get_valid_owner_cookie(cookie_headers)
        trusted = self.is_trusted_redirect(redirect_uri)
        one_click_ok = (
            bool(cookie_val)
            and trusted
            and self.verify_csrf_token(g("csrf_token"), cookie_val, client_id, redirect_uri)
        )

        if one_click_ok:
            via = "cookie"
        else:
            stale_one_click = bool(cookie_val) and trusted
            supplied = g("owner_code")
            if stale_one_click and not supplied:
                return HttpOutcome.json_resp(
                    403,
                    {
                        "error": "invalid_csrf",
                        "error_description": (
                            "approval page is stale or was not issued for this login; "
                            "reload it and try again"
                        ),
                    },
                )

            limited, retry_after = self._is_auth_rate_limited()
            if limited:
                return HttpOutcome.json_resp(
                    429,
                    {"error": "too_many_requests"},
                    {"Retry-After": str(retry_after)},
                )

            owner = self.store.read_owner_code()
            if owner and ct_eq(supplied, owner):
                self._clear_auth_fails()
                via = "owner_code"
            else:
                self._record_auth_fail()
                return HttpOutcome.json_resp(403, {"error": "access_denied"})

        with self.store.lock:
            data = self.store.load_store()
            cli = data["clients"].get(client_id)
            if (
                cli is None
                or redirect_uri not in cli.get("redirect_uris", [])
                or not is_valid_redirect_uri(redirect_uri)
            ):
                return HttpOutcome.json_resp(400, {"error": "invalid_request"})

            if not challenge or method != "S256":
                return HttpOutcome.json_resp(
                    400,
                    {
                        "error": "invalid_request",
                        "error_description": "PKCE (S256) is required",
                    },
                )

            code = new_prefixed_token("xcli_code", 24)
            data["codes"][code] = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "challenge": challenge,
                "method": "S256",
                "scope": scope,
                "resource": resource,
                "exp": time.time() + CODE_TTL_SEC,
                "used": False,
            }
            self.store.save_store(data)

        query_sep = "&" if "?" in redirect_uri else "?"
        params = {"code": code, "state": state} if state else {"code": code}
        dest = redirect_uri + query_sep + urllib.parse.urlencode(params)

        # ワンクリック承認では残り寿命が半分未満のときのみCookieを再発行（同一画面再送信でのCSRF紐付け破壊を防ぐ）
        ttl = self.config.owner_cookie_ttl_sec
        resp_headers = {
            "Location": dest,
            "Cache-Control": "no-store",
        }
        if via == "owner_code" or (self._owner_cookie_exp(cookie_val) - time.time() < ttl / 2):
            new_cookie = self.create_owner_cookie_value()
            resp_headers["Set-Cookie"] = (
                f"{OWNER_COOKIE_NAME}={new_cookie}; "
                f"Max-Age={ttl}; Path=/oauth; HttpOnly; Secure; SameSite=Lax"
            )

        return HttpOutcome(status=302, headers=resp_headers, body=b"", content_type="text/plain")

    # ---- Token Endpoint ----

    def handle_token(
        self,
        raw_body: bytes,
        content_type: str,
        authorization_header: str,
    ) -> HttpOutcome:
        ctype = content_type.split(";")[0].strip().lower()
        if ctype == "application/json":
            try:
                j = json.loads(raw_body.decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError):
                return HttpOutcome.json_resp(400, {"error": "invalid_request"})
            if not isinstance(j, dict):
                return HttpOutcome.json_resp(400, {"error": "invalid_request"})
            form = {k: [str(v)] for k, v in j.items()}
        else:
            form = urllib.parse.parse_qs(raw_body.decode("utf-8", errors="replace"))

        g = lambda k: (form.get(k) or [""])[0]  # noqa: E731
        grant = g("grant_type")
        if grant == "authorization_code":
            return self._grant_authorization_code(form, g, authorization_header)
        if grant == "refresh_token":
            return self._grant_refresh_token(form, g, authorization_header)
        # client_credentials は owner 承認を迂回できるため不許可
        return HttpOutcome.json_resp(400, {"error": "unsupported_grant_type"})

    def _grant_authorization_code(
        self,
        form: dict[str, list[str]],
        g: Any,
        authorization_header: str,
    ) -> HttpOutcome:
        code = g("code")
        verifier = g("code_verifier")
        redirect_uri = g("redirect_uri")
        cid, authed = self._authenticate_client(form, authorization_header)
        if not code or not redirect_uri or not verifier:
            return HttpOutcome.json_resp(400, {"error": "invalid_request"})

        with self.store.lock:
            data = self.store.load_store()
            self.store.purge_expired(data)
            rec = data["codes"].get(code)
            if rec is None or rec.get("used"):
                return HttpOutcome.json_resp(400, {"error": "invalid_grant"})
            if rec.get("client_id") != cid or not authed:
                return HttpOutcome.json_resp(400, {"error": "invalid_client"})
            if rec.get("redirect_uri") != redirect_uri:
                return HttpOutcome.json_resp(400, {"error": "invalid_grant"})

            chal = str(rec.get("challenge") or "")
            if not chal or rec.get("method") != "S256":
                return HttpOutcome.json_resp(400, {"error": "invalid_grant"})
            try:
                computed = pkce_s256(verifier)
            except (ValueError, UnicodeError):
                return HttpOutcome.json_resp(400, {"error": "invalid_grant"})
            if not ct_eq(computed, chal):
                return HttpOutcome.json_resp(400, {"error": "invalid_grant"})

            # 単回使用: 即座に削除
            rec["used"] = True
            del data["codes"][code]

            scope = str(rec.get("scope") or " ".join(SCOPES))
            at = self._issue_access_token(data, cid, scope)
            rt = new_prefixed_token("xcli_rt", 32)
            data["refresh"][rt] = {
                "client_id": cid,
                "scope": scope,
                "exp": self._refresh_expiry(),
            }
            self.store.save_store(data)

        return HttpOutcome.json_resp(
            200,
            {
                "access_token": at,
                "token_type": "Bearer",
                "expires_in": self.config.access_ttl_sec,
                "refresh_token": rt,
                "scope": scope,
            },
        )

    def _grant_refresh_token(
        self,
        form: dict[str, list[str]],
        g: Any,
        authorization_header: str,
    ) -> HttpOutcome:
        rt = g("refresh_token")
        cid, authed = self._authenticate_client(form, authorization_header)
        if not rt:
            return HttpOutcome.json_resp(400, {"error": "invalid_request"})

        with self.store.lock:
            data = self.store.load_store()
            self.store.purge_expired(data)
            rec = data["refresh"].get(rt)
            if rec is None or rec.get("client_id") != cid or not authed:
                return HttpOutcome.json_resp(400, {"error": "invalid_grant"})

            scope = str(rec.get("scope") or " ".join(SCOPES))
            at = self._issue_access_token(data, cid, scope)
            if self.config.refresh_rotate:
                del data["refresh"][rt]
                rt = new_prefixed_token("xcli_rt", 32)
                data["refresh"][rt] = {
                    "client_id": cid,
                    "scope": scope,
                    "exp": self._refresh_expiry(),
                }
            self.store.save_store(data)

        return HttpOutcome.json_resp(
            200,
            {
                "access_token": at,
                "token_type": "Bearer",
                "expires_in": self.config.access_ttl_sec,
                "refresh_token": rt,
                "scope": scope,
            },
        )

    # ---- Cookie & CSRF helpers ----

    def is_trusted_redirect(self, uri: str) -> bool:
        return extract_redirect_host(uri) in self.trusted_hosts

    def create_owner_cookie_value(self) -> str:
        exp = int(time.time()) + self.config.owner_cookie_ttl_sec
        key = self.store.read_cookie_secret()
        sig = hmac.new(key, f"owner:{exp}".encode("ascii"), hashlib.sha256).hexdigest()
        return f"{exp}.{sig}"

    def get_valid_owner_cookie(self, cookie_headers: list[str]) -> str | None:
        key = self.store.read_cookie_secret()
        if not key:
            return None
        now = time.time()
        prefix = OWNER_COOKIE_NAME + "="
        for raw in cookie_headers:
            for part in raw.split(";"):
                item = part.strip()
                if not item.startswith(prefix):
                    continue
                val = item[len(prefix) :]
                exp_s, sep, sig = val.partition(".")
                if not sep or not sig:
                    continue
                try:
                    exp = int(exp_s)
                except ValueError:
                    continue
                if exp < now:
                    continue
                expect = hmac.new(key, f"owner:{exp}".encode("ascii"), hashlib.sha256).hexdigest()
                if ct_eq(sig, expect):
                    return val
        return None

    def generate_csrf_token(
        self,
        cookie_val: str | None,
        client_id: str,
        redirect_uri: str,
    ) -> str:
        exp = int(time.time()) + CSRF_TTL_SEC
        nonce = secrets.token_urlsafe(16)
        key = self.store.read_cookie_secret()
        binding = hashlib.sha256(cookie_val.encode("utf-8")).hexdigest() if cookie_val else ""
        payload = json.dumps(
            ["csrf-v2", exp, nonce, binding, client_id, redirect_uri],
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        sig = hmac.new(key, payload, hashlib.sha256).hexdigest()
        return f"{exp}.{nonce}.{sig}"

    def verify_csrf_token(
        self,
        token: str,
        cookie_val: str | None,
        client_id: str,
        redirect_uri: str,
    ) -> bool:
        if not token:
            return False
        parts = token.split(".")
        if len(parts) != 3:
            return False
        exp_s, nonce, sig = parts
        try:
            exp = int(exp_s)
        except ValueError:
            return False
        if exp < time.time() or not nonce or not sig:
            return False
        key = self.store.read_cookie_secret()
        if not key:
            return False
        binding = hashlib.sha256(cookie_val.encode("utf-8")).hexdigest() if cookie_val else ""
        payload = json.dumps(
            ["csrf-v2", exp, nonce, binding, client_id, redirect_uri],
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        expect = hmac.new(key, payload, hashlib.sha256).hexdigest()
        return ct_eq(sig, expect)

    # ---- Internal helpers ----

    def _authenticate_client(
        self,
        form: dict[str, list[str]],
        authorization_header: str,
    ) -> tuple[str, bool]:
        cid = (form.get("client_id") or [""])[0]
        csec = (form.get("client_secret") or [""])[0]
        if authorization_header.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(authorization_header[6:].strip()).decode("utf-8")
                cid, _, csec = decoded.partition(":")
            except (ValueError, UnicodeDecodeError):
                return "", False

        with self.store.lock:
            data = self.store.load_store()
            cli = data["clients"].get(cid) if cid else None
        if cli is None:
            return cid, False
        stored_secret = str(cli.get("secret") or "")
        if stored_secret:
            if not csec or not ct_eq(csec, stored_secret):
                return cid, False
            return cid, True
        return cid, True  # public client (PKCE S256 required)

    def _issue_access_token(
        self,
        data: dict[str, dict[str, Any]],
        client_id: str,
        scope: str,
    ) -> str:
        at = new_prefixed_token("xcli_at", 32)
        data["access"][at] = {
            "client_id": client_id,
            "scope": scope,
            "exp": time.time() + self.config.access_ttl_sec,
        }
        return at

    def _refresh_expiry(self) -> float:
        if self.config.refresh_ttl_sec > 0:
            return time.time() + self.config.refresh_ttl_sec
        return time.time() + 100 * 365 * 86400  # 実質無期限

    @staticmethod
    def _owner_cookie_exp(val: str | None) -> int:
        try:
            return int((val or "").partition(".")[0])
        except ValueError:
            return 0

    def _is_auth_rate_limited(self) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - self.config.auth_fail_window_sec
        with self._rate_lock:
            self._auth_fails[:] = [t for t in self._auth_fails if t >= cutoff]
            if len(self._auth_fails) >= self.config.auth_fail_max:
                retry_after = max(
                    1, int(self._auth_fails[0] + self.config.auth_fail_window_sec - now)
                )
                return True, retry_after
        return False, 0

    def _record_auth_fail(self) -> None:
        now = time.monotonic()
        cutoff = now - self.config.auth_fail_window_sec
        with self._rate_lock:
            self._auth_fails[:] = [t for t in self._auth_fails if t >= cutoff]
            self._auth_fails.append(now)

    def _clear_auth_fails(self) -> None:
        with self._rate_lock:
            self._auth_fails.clear()

    def _check_dcr_rate(self) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - self.config.dcr_window_sec
        with self._rate_lock:
            self._dcr_times[:] = [t for t in self._dcr_times if t >= cutoff]
            if len(self._dcr_times) >= self.config.dcr_max_per_window:
                retry_after = max(1, int(self._dcr_times[0] + self.config.dcr_window_sec - now))
                return False, retry_after
            self._dcr_times.append(now)
        return True, 0

    def _render_mode_badge(self) -> str:
        if self.active_mode == "read-only":
            return (
                '<span style="background:#eef6ff;border:1px solid #38a;padding:3px 8px;'
                'border-radius:4px;font-size:0.9em">'
                "保護モード: <b>read-only</b>（閲覧専用・投稿/下書き変更不可）</span>"
            )
        if self.active_mode == "draft-only":
            return (
                '<span style="background:#eefbf3;border:1px solid #285;padding:3px 8px;'
                'border-radius:4px;font-size:0.9em">'
                "保護モード: <b>draft-only</b>（投稿リクエストはローカル下書きに自動隔離）</span>"
            )
        return (
            '<span style="background:#fff4e5;border:1px solid #c70;padding:3px 8px;'
            'border-radius:4px;font-size:0.9em">'
            "⚠ 動作モード: <b>full</b>（AIによるX本番投稿が有効）</span>"
        )
