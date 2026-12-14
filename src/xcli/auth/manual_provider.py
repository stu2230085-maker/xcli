"""SSH環境等向けの手動マスク入力プロバイダ（PowerShell履歴汚染防止設計）"""

from __future__ import annotations

import contextlib
import http.cookies
import json
from typing import Any

from rich.console import Console
from rich.prompt import Prompt

from xcli.auth.cdp_provider import extract_x_cookies
from xcli.core.exceptions import AuthLoginFailedError
from xcli.models.auth import CookieCredentials


def parse_cookie_input(raw: str) -> tuple[str, str, str | None] | None:
    """Cookieヘッダ文字列 ('auth_token=...; ct0=...') または Cookie-Editor JSON配列を解析する"""
    text = raw.strip()
    if not text:
        return None

    # 1. JSON配列またはJSONオブジェクト形式の判定
    if text.startswith(("[", "{")):
        try:
            parsed: Any = json.loads(text)
            if isinstance(parsed, list):
                # ドメイン未指定オブジェクトにも対応
                normalized = [
                    {**item, "domain": item.get("domain", "x.com")}
                    for item in parsed
                    if isinstance(item, dict)
                ]
                return extract_x_cookies(normalized)
            if isinstance(parsed, dict):
                at = str(parsed.get("auth_token", "")).strip()
                ct0 = str(parsed.get("ct0", "")).strip()
                twid = str(parsed.get("twid", "")).strip() or None
                if at and ct0:
                    return at, ct0, twid
        except json.JSONDecodeError:
            pass

    # 2. HTTP Cookie ヘッダ文字列形式 ("Cookie: auth_token=xxx; ct0=yyy; twid=u%3D123")
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()

    jar = http.cookies.SimpleCookie()
    with contextlib.suppress(http.cookies.CookieError):
        jar.load(text)

    found = {k: morsel.value for k, morsel in jar.items() if morsel.value}
    if "auth_token" not in found or "ct0" not in found:
        # セミコロン区切りの簡易フォールバック解析
        for part in text.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                found[k.strip()] = v.strip().strip('"')

    auth_token = found.get("auth_token", "").strip()
    ct0 = found.get("ct0", "").strip()
    twid = found.get("twid", "").strip() or None
    if auth_token and ct0:
        return auth_token, ct0, twid
    return None


def prompt_manual_cookies(console: Console) -> CookieCredentials:
    """PowerShellのコマンド履歴(PSReadLine)に残らないよう、マスク対話プロンプトでCookieを受け取る"""
    console.print(
        "\n[bold cyan]手動Cookie認証モード (--manual)[/bold cyan]\n"
        "ブラウザの DevTools (Application > Cookies > https://x.com) から取得してください。\n"
        "[dim]※ Cookieヘッダ文字列全体・JSON・個別入力のいずれにも対応しています。入力値は画面にマスクされます。[/dim]\n"
    )

    first = Prompt.ask("Cookie文字列一括貼り付け（個別入力する場合はそのままEnter）", password=True, default="")
    if first.strip():
        parsed = parse_cookie_input(first)
        if not parsed:
            raise AuthLoginFailedError(
                "貼り付けられた文字列から `auth_token` と `ct0` を検出できませんでした。"
            )
        auth_token, ct0, twid = parsed
        return CookieCredentials(auth_token=auth_token, ct0=ct0, twid=twid)

    auth_token = Prompt.ask("auth_token を入力", password=True).strip()
    ct0 = Prompt.ask("ct0 を入力", password=True).strip()
    twid_raw = Prompt.ask("twid を入力 (任意・不明ならEnter)", password=False, default="").strip()

    if len(auth_token) < 10 or len(ct0) < 10:
        raise AuthLoginFailedError("`auth_token` と `ct0` は必須です（有効な長さの値を入力してください）。")

    return CookieCredentials(
        auth_token=auth_token,
        ct0=ct0,
        twid=twid_raw or None,
    )
