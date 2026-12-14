"""Windows / macOS / Linux 上の標準 Edge / Chrome 実行ファイル探索"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Literal

from xcli.core.exceptions import AuthLoginFailedError


def find_browser_executable(
    preferred: Literal["auto", "edge", "chrome"] = "auto",
) -> tuple[str, Path]:
    """システムにインストールされている Edge または Chrome のパスを探索する。

    Returns:
        (browser_kind, executable_path) 例: ("edge", Path("C:/Program Files (x86)/.../msedge.exe"))
    """
    order: list[Literal["edge", "chrome"]] = (
        ["edge", "chrome"]
        if preferred == "auto" and sys.platform == "win32"
        else ["chrome", "edge"]
        if preferred == "auto"
        else [preferred]
    )

    for kind in order:
        for candidate in _candidates_for(kind):
            if candidate.is_file():
                return kind, candidate

    raise AuthLoginFailedError(
        "Microsoft Edge または Google Chrome の実行ファイルが見つかりませんでした。"
        "`xcli auth login --manual` または `--provider playwright` を使用してください。"
    )


def _candidates_for(kind: Literal["edge", "chrome"]) -> list[Path]:
    paths: list[Path] = []

    if sys.platform == "win32":
        prog_files = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        prog_files_x86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        local_app_data = os.environ.get("LOCALAPPDATA", "")

        if kind == "edge":
            rel = Path("Microsoft") / "Edge" / "Application" / "msedge.exe"
            for base in (prog_files_x86, prog_files, local_app_data):
                if base:
                    paths.append(Path(base) / rel)
            reg_path = _query_windows_app_path("msedge.exe")
            if reg_path:
                paths.append(reg_path)
        else:
            rel = Path("Google") / "Chrome" / "Application" / "chrome.exe"
            for base in (prog_files, prog_files_x86, local_app_data):
                if base:
                    paths.append(Path(base) / rel)
            reg_path = _query_windows_app_path("chrome.exe")
            if reg_path:
                paths.append(reg_path)

    elif sys.platform == "darwin":
        if kind == "edge":
            paths.append(Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"))
        else:
            paths.append(Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"))

    else:
        binaries = (
            ["microsoft-edge", "microsoft-edge-stable"]
            if kind == "edge"
            else ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser"]
        )
        for bin_name in binaries:
            found = shutil.which(bin_name)
            if found:
                paths.append(Path(found))

    return paths


def _query_windows_app_path(exe_name: str) -> Path | None:
    """Windowsレジストリの App Paths からブラウザの実行パスを取得する"""
    if sys.platform != "win32":
        return None
    try:
        import winreg  # type: ignore[import-not-found]

        subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    val, _ = winreg.QueryValueEx(key, None)
                    if val:
                        return Path(str(val))
            except OSError:
                continue
    except Exception:
        return None
    return None
