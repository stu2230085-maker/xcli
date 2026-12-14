"""Playwright (Optional: xcli[browser]) を使用したログインCookie回収プロバイダ"""

from __future__ import annotations

import contextlib
import time
from pathlib import Path

from xcli.auth.cdp_provider import X_LOGIN_TARGET_URL, extract_x_cookies
from xcli.core.config import get_app_dir
from xcli.core.exceptions import AuthLoginFailedError
from xcli.models.auth import CookieCredentials


def capture_cookies_via_playwright(
    *,
    profile_dir: Path | None = None,
    timeout_sec: int = 300,
) -> CookieCredentials:
    """Playwright の PersistentContext でログイン窓を開き、完了後に Cookie を自動回収する"""
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError as exc:
        raise AuthLoginFailedError(
            "Playwright がインストールされていません。`uv sync --extra browser` (または `pip install xcli[browser]`) "
            "を実行するか、デフォルトの CDP モード (`xcli auth login`) を使用してください。"
        ) from exc

    pw_dir = profile_dir or (get_app_dir() / "playwright-profile")
    pw_dir.mkdir(parents=True, exist_ok=True)

    deadline = time.monotonic() + timeout_sec
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(pw_dir),
            headless=False,
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(X_LOGIN_TARGET_URL, wait_until="domcontentloaded")
            user_agent: str | None = None
            with contextlib.suppress(Exception):
                user_agent = str(page.evaluate("() => navigator.userAgent"))

            while time.monotonic() < deadline:
                if not context.pages:
                    raise AuthLoginFailedError("ログインが完了する前にブラウザが閉じられました。")
                cookies = context.cookies(["https://x.com"])
                extracted = extract_x_cookies([dict(c) for c in cookies])
                if extracted is not None:
                    auth_token, ct0, twid = extracted
                    return CookieCredentials(
                        auth_token=auth_token,
                        ct0=ct0,
                        twid=twid,
                        user_agent=user_agent,
                    )
                time.sleep(1.5)
        finally:
            with contextlib.suppress(Exception):
                context.close()

    raise AuthLoginFailedError(f"Playwright ログイン待機がタイムアウトしました ({timeout_sec}秒)。")
