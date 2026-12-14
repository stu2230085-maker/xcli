"""MCP / OAuth 2.1 用の秘密鍵管理・定数時間比較・原子的ストア・即時全失効 (revoke)

Adapted in part from kuraneko1/gemini-desktop-commander-mcp (MIT License).
"""

from __future__ import annotations

import codecs
import contextlib
import hmac
import json
import os
import secrets
import stat
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from xcli.core.config import get_mcp_dir
from xcli.core.exceptions import ConfigError


def ct_eq(a: str | bytes | None, b: str | bytes | None) -> bool:
    """非ASCII文字でもクラッシュしない UTF-8 バイト化 + 定数時間比較"""
    if not isinstance(a, (str, bytes)) or not isinstance(b, (str, bytes)):
        return False
    a_bytes = a.encode("utf-8", "surrogatepass") if isinstance(a, str) else a
    b_bytes = b.encode("utf-8", "surrogatepass") if isinstance(b, str) else b
    return hmac.compare_digest(a_bytes, b_bytes)


def new_prefixed_token(prefix: str, nbytes: int = 24) -> str:
    return f"{prefix}_{secrets.token_urlsafe(nbytes)}"


def normalize_public_base_url(raw_url: str) -> str:
    """公開URLをポートルートオリジン (例: 'https://my-pc.tail1234.ts.net') に正規化する。

    RFC 9728 の発見仕様上、パス配下マウント（'/sub/mcp'）は禁止し、
    末尾に '/mcp' や '/' が付いていた場合は自動的にオリジンルートへ丸める。
    """
    cleaned = raw_url.strip()
    if not cleaned:
        raise ConfigError("公開URL (--public-url) が空です。")
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"

    parts = urllib.parse.urlsplit(cleaned)
    if parts.scheme not in ("https", "http") or not parts.netloc:
        raise ConfigError(f"不正な公開URL形式です: {raw_url}")

    hostname = (parts.hostname or "").lower()
    if parts.scheme == "http" and hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ConfigError(
            f"公開URLには https:// が必須です (http:// は localhost 検証時のみ可): {raw_url}"
        )

    path = parts.path.rstrip("/")
    if path == "/mcp":
        path = ""
    if path:
        raise ConfigError(
            f"RFC 9728 OAuth発見仕様のため公開URLにサブパス ('{path}') は指定できません。"
            f"ポートルート ('{parts.scheme}://{parts.netloc}') を指定してください。"
        )
    return f"{parts.scheme}://{parts.netloc}"


@dataclass
class RevokeSummary:
    revoked_access_tokens: int
    revoked_refresh_tokens: int
    revoked_codes: int
    cleared_clients: int
    rotated_cookie_secret: bool
    rotated_master_bearer: bool
    rotated_owner_code: bool


class McpSecretStore:
    """~/.xcli/mcp/ 配下の秘密ファイル群 (0600) と oauth_store.json をスレッドセーフ・原子的に管理する"""

    def __init__(self, mcp_dir: Path | None = None) -> None:
        self.mcp_dir = mcp_dir or get_mcp_dir()
        self.owner_code_file = self.mcp_dir / "owner_code"
        self.master_bearer_file = self.mcp_dir / "master_bearer"
        self.cookie_secret_file = self.mcp_dir / "cookie_secret"
        self.store_file = self.mcp_dir / "oauth_store.json"
        self.log_file = self.mcp_dir / "mcp-server.log"
        self._lock = threading.RLock()

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def ensure_initialized(self) -> list[Path]:
        """未作成の秘密ファイルを 0600 + 32byte乱数で初期生成し、生成したパスのリストを返す"""
        self.mcp_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(self.mcp_dir, stat.S_IRWXU)  # 0700

        created: list[Path] = []
        with self._lock:
            for secret_path in (
                self.owner_code_file,
                self.master_bearer_file,
                self.cookie_secret_file,
            ):
                if not secret_path.exists():
                    self.write_secret_file(secret_path, secrets.token_urlsafe(32))
                    created.append(secret_path)

            if not self.store_file.exists():
                data = self.load_store()
                self.save_store(data)
                created.append(self.store_file)

        return created

    @staticmethod
    def write_secret_file(path: Path, text: str) -> None:
        """0600 パーミッション + fsync で秘密ファイルを書き込む"""
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(str(path), flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            with contextlib.suppress(OSError):
                os.fsync(f.fileno())
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)  # 0600

    @staticmethod
    def read_secret_file(path: Path) -> str:
        """Windows メモ帳や PowerShell 5.1 リダイレクトが付与する UTF-8 BOM / UTF-16 BOM を安全に除去して読む"""
        raw = path.read_bytes()
        if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            return raw.decode("utf-16").strip()
        return raw.decode("utf-8-sig").strip()

    def read_owner_code(self) -> str:
        try:
            return self.read_secret_file(self.owner_code_file)
        except FileNotFoundError:
            return ""

    def read_master_bearer(self) -> str:
        try:
            return self.read_secret_file(self.master_bearer_file)
        except FileNotFoundError:
            return ""

    def read_cookie_secret(self) -> bytes:
        try:
            return self.read_secret_file(self.cookie_secret_file).encode("utf-8")
        except FileNotFoundError:
            return b""

    def load_store(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            try:
                raw = self.store_file.read_text(encoding="utf-8")
                data = json.loads(raw)
                if not isinstance(data, dict):
                    data = {}
            except (FileNotFoundError, json.JSONDecodeError, OSError):
                data = {}
            data.setdefault("clients", {})
            data.setdefault("codes", {})
            data.setdefault("access", {})
            data.setdefault("refresh", {})
            return data

    def save_store(self, data: dict[str, dict[str, Any]]) -> None:
        """一時ファイル + os.replace で原子的に更新する（Windows Defender等の瞬間ロックを最大10回リトライ）"""
        with self._lock:
            tmp_path = self.store_file.with_suffix(".json.tmp")
            self.write_secret_file(tmp_path, json.dumps(data, ensure_ascii=False, indent=2))
            for attempt in range(10):
                try:
                    os.replace(tmp_path, self.store_file)
                    return
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.05)

    @staticmethod
    def purge_expired(data: dict[str, dict[str, Any]], *, now: float | None = None) -> bool:
        """期限切れの codes / access / refresh を削除し、変更があった場合のみ True を返す"""
        ts = time.time() if now is None else now
        changed = False
        for bucket in ("codes", "access", "refresh"):
            items = data.get(bucket, {})
            expired_keys = [
                k for k, v in items.items() if isinstance(v, dict) and float(v.get("exp", 0)) < ts
            ]
            for k in expired_keys:
                del items[k]
                changed = True
        return changed

    def check_bearer_token(self, token: str | None) -> tuple[bool, str | None]:
        """/mcp リクエストの Bearer トークンを定数時間・最小I/Oで検証する"""
        if not token:
            return False, None

        master = self.read_master_bearer()
        if master and ct_eq(token, master):
            return True, "master"

        with self._lock:
            data = self.load_store()
            changed = self.purge_expired(data)
            rec = data["access"].get(token)
            # 未認証リクエスト連打によるディスク書き込みDoSを防ぐため、削除発生時のみ書き戻す
            if changed:
                self.save_store(data)
            if isinstance(rec, dict) and float(rec.get("exp", 0)) >= time.time():
                return True, str(rec.get("client_id", "unknown"))
        return False, None

    def revoke_all(
        self,
        *,
        clear_clients: bool = False,
        rotate_owner_code: bool = False,
    ) -> RevokeSummary:
        """緊急全失効: 全トークン・認可コードを即時破棄し、Cookie署名鍵とMaster Bearerをローテーションする"""
        self.ensure_initialized()
        with self._lock:
            data = self.load_store()
            n_access = len(data.get("access", {}))
            n_refresh = len(data.get("refresh", {}))
            n_codes = len(data.get("codes", {}))
            n_clients = len(data.get("clients", {})) if clear_clients else 0

            data["access"] = {}
            data["refresh"] = {}
            data["codes"] = {}
            if clear_clients:
                data["clients"] = {}
            self.save_store(data)

            self.write_secret_file(self.cookie_secret_file, secrets.token_urlsafe(32))
            self.write_secret_file(self.master_bearer_file, secrets.token_urlsafe(32))
            if rotate_owner_code:
                self.write_secret_file(self.owner_code_file, secrets.token_urlsafe(32))

        return RevokeSummary(
            revoked_access_tokens=n_access,
            revoked_refresh_tokens=n_refresh,
            revoked_codes=n_codes,
            cleared_clients=n_clients,
            rotated_cookie_secret=True,
            rotated_master_bearer=True,
            rotated_owner_code=rotate_owner_code,
        )
