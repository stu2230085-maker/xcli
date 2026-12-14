"""公開URLの二段構えトンネル管理（登録不要お試し: ssh / cloudflared vs 常用: tailscale）"""

from __future__ import annotations

import json
import queue
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Literal

from xcli.core.exceptions import XCliError

ExposeProvider = Literal["ssh", "cloudflared", "tailscale"]

_LHR_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.lhr\.life\b")
_TRYCLOUDFLARE_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com\b")


@dataclass
class TunnelSession:
    provider: ExposeProvider
    public_url: str
    process: subprocess.Popen[str] | None = None

    def close(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()


def start_exposure_tunnel(
    provider: ExposeProvider,
    local_port: int,
    *,
    timeout_sec: float = 25.0,
) -> TunnelSession:
    """指定プロバイダでローカルポートをHTTPS公開し、割り当てられたポートルートURLを返す"""
    if provider == "ssh":
        return _start_ssh_localhost_run(local_port, timeout_sec=timeout_sec)
    if provider == "cloudflared":
        return _start_cloudflared_quick(local_port, timeout_sec=timeout_sec)
    if provider == "tailscale":
        return _detect_tailscale_funnel_url(local_port)
    raise XCliError(f"未対応の公開プロバイダです: {provider}")


def _start_ssh_localhost_run(local_port: int, *, timeout_sec: float) -> TunnelSession:
    """Windows 10/11 標準 OpenSSH (ssh.exe) を用いてアカウント登録不要の localhost.run トンネルを張る"""
    ssh_bin = shutil.which("ssh")
    if not ssh_bin:
        raise XCliError(
            "`ssh` コマンドが見つかりません。Windowsの「オプション機能」から OpenSSH クライアントを有効にするか、"
            "`--public-url` / `--expose cloudflared` を使用してください。"
        )

    cmd = [
        ssh_bin,
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ExitOnForwardFailure=yes",
        "-T",
        "-R",
        f"80:127.0.0.1:{local_port}",
        "nokey@localhost.run",
    ]
    return _spawn_and_extract_url(
        provider="ssh",
        cmd=cmd,
        pattern=_LHR_URL_RE,
        timeout_sec=timeout_sec,
    )


def _start_cloudflared_quick(local_port: int, *, timeout_sec: float) -> TunnelSession:
    """cloudflared のアカウント不要 Quick Tunnel (*.trycloudflare.com) を起動する"""
    cf_bin = shutil.which("cloudflared")
    if not cf_bin:
        raise XCliError(
            "`cloudflared` が見つかりません。`winget install Cloudflare.cloudflared` で導入するか、"
            "追加ソフト不要の `--expose ssh` を使用してください。"
        )

    cmd = [
        cf_bin,
        "tunnel",
        "--no-autoupdate",
        "--url",
        f"http://127.0.0.1:{local_port}",
    ]
    return _spawn_and_extract_url(
        provider="cloudflared",
        cmd=cmd,
        pattern=_TRYCLOUDFLARE_URL_RE,
        timeout_sec=timeout_sec,
    )


def _detect_tailscale_funnel_url(local_port: int) -> TunnelSession:
    """常用向け: Tailscale の MagicDNS ホスト名を自動取得する"""
    ts_bin = shutil.which("tailscale")
    if not ts_bin:
        raise XCliError(
            "`tailscale` CLI が見つかりません。Tailscale を導入するか `--public-url https://<host>` を直接指定してください。"
        )

    res = subprocess.run(
        [ts_bin, "status", "--self", "--json"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if res.returncode != 0:
        raise XCliError(f"`tailscale status` の取得に失敗しました: {res.stderr.strip()}")

    try:
        info = json.loads(res.stdout)
        dns_name = str(info.get("Self", {}).get("DNSName") or "").rstrip(".")
    except (ValueError, AttributeError) as exc:
        raise XCliError("Tailscale JSON出力から DNSName を読み取れませんでした。") from exc

    if not dns_name:
        raise XCliError(
            "Tailscale の MagicDNS 名が空です。Tailscale にログインし HTTPS 証明書を有効化してください。"
        )

    # バックグラウンド Funnel 設定を試行（既に有効なら冪等に成功する）
    subprocess.run(
        [ts_bin, "funnel", "--bg", str(local_port)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    return TunnelSession(provider="tailscale", public_url=f"https://{dns_name}", process=None)


def _spawn_and_extract_url(
    *,
    provider: ExposeProvider,
    cmd: list[str],
    pattern: re.Pattern[str],
    timeout_sec: float,
) -> TunnelSession:
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    line_queue: queue.Queue[str] = queue.Queue()

    def _reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            line_queue.put(line)

    threading.Thread(target=_reader, daemon=True, name=f"xcli-tunnel-{provider}").start()

    deadline = time.monotonic() + timeout_sec
    recent_lines: list[str] = []
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            tail = "".join(recent_lines[-8:]).strip()
            raise XCliError(f"トンネルプロセス ({provider}) が予期せず終了しました:\n{tail}")
        try:
            line = line_queue.get(timeout=0.4)
            recent_lines.append(line)
            match = pattern.search(line)
            if match:
                return TunnelSession(provider=provider, public_url=match.group(0), process=proc)
        except queue.Empty:
            continue

    proc.terminate()
    tail = "".join(recent_lines[-8:]).strip()
    raise XCliError(
        f"公開URLの取得がタイムアウトしました ({provider}, {timeout_sec}秒)。\n出力ログ:\n{tail}"
    )
