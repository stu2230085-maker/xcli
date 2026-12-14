"""Windows標準Edge/Chromeを専用プロファイルで起動し、CDP経由でCookieを自動回収するプロバイダ"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any, Literal

import websockets

from xcli.auth.browser_finder import find_browser_executable
from xcli.core.config import get_browser_profile_dir
from xcli.core.exceptions import AuthLoginFailedError
from xcli.models.auth import CookieCredentials

X_LOGIN_TARGET_URL = "https://x.com/home"


def capture_cookies_via_cdp(
    *,
    profile_dir: Path | None = None,
    preferred_browser: Literal["auto", "edge", "chrome"] = "auto",
    timeout_sec: int = 300,
) -> CookieCredentials:
    """専用プロファイルで標準ブラウザを起動し、ログイン完了後に auth_token / ct0 を自動回収する"""
    user_data_dir = profile_dir or get_browser_profile_dir()
    _, exe_path = find_browser_executable(preferred_browser)
    port = _allocate_free_port()

    args = [
        str(exe_path),
        f"--user-data-dir={user_data_dir}",
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
        X_LOGIN_TARGET_URL,
    ]

    proc = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        ws_url, user_agent = _wait_for_cdp_endpoint(port, proc, startup_timeout_sec=20.0)
        return asyncio.run(
            _poll_cookies_over_cdp(
                ws_url=ws_url,
                fallback_ua=user_agent,
                proc=proc,
                timeout_sec=timeout_sec,
            )
        )
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def _allocate_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_cdp_endpoint(
    port: int,
    proc: subprocess.Popen[bytes],
    *,
    startup_timeout_sec: float = 20.0,
) -> tuple[str, str | None]:
    """http://127.0.0.1:<port>/json/version が応答するまで待機し、WebSocket URLとUAを取得する"""
    url = f"http://127.0.0.1:{port}/json/version"
    deadline = time.monotonic() + startup_timeout_sec
    last_err: Exception | None = None

    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AuthLoginFailedError(
                "ブラウザプロセスがCDPポートを開く前に終了しました。"
                "専用プロファイルが他プロセスで使用中でないか確認してください。"
            )
        try:
            with urllib.request.urlopen(url, timeout=1.5) as resp:
                info = json.loads(resp.read().decode("utf-8"))
                ws_url = info.get("webSocketDebuggerUrl")
                ua = info.get("User-Agent")
                if ws_url:
                    return str(ws_url), (str(ua).replace("HeadlessChrome/", "Chrome/") if ua else None)
        except Exception as exc:
            last_err = exc
        time.sleep(0.3)

    raise AuthLoginFailedError(f"ブラウザのCDPエンドポイント接続がタイムアウトしました: {last_err}")


async def _poll_cookies_over_cdp(
    *,
    ws_url: str,
    fallback_ua: str | None,
    proc: subprocess.Popen[bytes],
    timeout_sec: int,
) -> CookieCredentials:
    deadline = time.monotonic() + timeout_sec
    msg_id = 0

    async def send_cdp(ws: Any, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        nonlocal msg_id
        msg_id += 1
        req_id = msg_id
        payload: dict[str, Any] = {"id": req_id, "method": method}
        if params:
            payload["params"] = params
        await ws.send(json.dumps(payload))

        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
            data = json.loads(raw)
            if data.get("id") == req_id:
                return data

    try:
        async with websockets.connect(ws_url, max_size=4 * 1024 * 1024) as ws:
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise AuthLoginFailedError("ログインが完了する前にブラウザが閉じられました。")

                resp = await send_cdp(ws, "Storage.getCookies")
                cookies_list = resp.get("result", {}).get("cookies", [])
                extracted = extract_x_cookies(cookies_list)
                if extracted is not None:
                    auth_token, ct0, twid = extracted
                    # ログインセッション確立を確実にするため twid が揃うまで最大3秒追加確認
                    if not twid:
                        await asyncio.sleep(1.5)
                        resp2 = await send_cdp(ws, "Storage.getCookies")
                        ext2 = extract_x_cookies(resp2.get("result", {}).get("cookies", []))
                        if ext2:
                            auth_token, ct0, twid = ext2

                    with contextlib.suppress(Exception):
                        await send_cdp(ws, "Browser.close")

                    return CookieCredentials(
                        auth_token=auth_token,
                        ct0=ct0,
                        twid=twid,
                        user_agent=fallback_ua,
                    )

                await asyncio.sleep(1.5)
    except AuthLoginFailedError:
        raise
    except websockets.ConnectionClosed as exc:
        raise AuthLoginFailedError("ログイン完了前にブラウザウィンドウが閉じられました。") from exc
    except Exception as exc:
        raise AuthLoginFailedError(f"CDP経由でのCookie取得中にエラーが発生しました: {exc}") from exc

    raise AuthLoginFailedError(f"ログイン待機がタイムアウトしました ({timeout_sec}秒)。")


def extract_x_cookies(cookies: list[dict[str, Any]]) -> tuple[str, str, str | None] | None:
    """CDPまたはPlaywright形式のCookieオブジェクト配列から (auth_token, ct0, twid) を抽出する"""
    found: dict[str, str] = {}
    for c in cookies:
        domain = str(c.get("domain", "")).lstrip(".").lower()
        if domain not in ("x.com", "twitter.com") and not domain.endswith(".x.com"):
            continue
        name = str(c.get("name", ""))
        value = str(c.get("value", "")).strip()
        if (
            name in ("auth_token", "ct0", "twid")
            and value
            and (name not in found or "x.com" in domain)
        ):
            found[name] = value

    auth_token = found.get("auth_token")
    ct0 = found.get("ct0")
    if auth_token and ct0:
        return auth_token, ct0, found.get("twid")
    return None
