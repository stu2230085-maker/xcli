"""Cookie認証情報のセキュア保存ストア（Windows資格情報マネージャー keyring + ファイルフォールバック）"""

from __future__ import annotations

import contextlib
import json
import os
import stat
from pathlib import Path
from typing import Literal

import keyring
from keyring.errors import KeyringError, NoKeyringError

from xcli.core.config import get_app_dir
from xcli.models.auth import CookieCredentials

SERVICE_NAME = "xcli"


class CredentialStore:
    """auth_token / ct0 をリポジトリ外のセキュアストレージで管理する"""

    def __init__(
        self,
        *,
        app_dir: Path | None = None,
        backend_mode: Literal["auto", "keyring", "file"] = "auto",
    ) -> None:
        self.app_dir = app_dir or get_app_dir()
        self.backend_mode = backend_mode
        self._fallback_file = self.app_dir / "credentials.json"

    def save(self, account_id: str, creds: CookieCredentials) -> str:
        """認証情報を保存し、実際に使用したバックエンド名 ('keyring' または 'file') を返す"""
        payload = creds.model_dump_json()

        if self.backend_mode in ("auto", "keyring"):
            try:
                keyring.set_password(SERVICE_NAME, self._key(account_id), payload)
                return "keyring"
            except (NoKeyringError, KeyringError, RuntimeError):
                if self.backend_mode == "keyring":
                    raise

        self._save_to_file(account_id, payload)
        return "file"

    def load(self, account_id: str) -> CookieCredentials | None:
        """指定アカウントのCookie認証情報を読み込む"""
        if self.backend_mode in ("auto", "keyring"):
            try:
                raw = keyring.get_password(SERVICE_NAME, self._key(account_id))
                if raw:
                    return CookieCredentials.model_validate_json(raw)
            except (NoKeyringError, KeyringError, RuntimeError):
                if self.backend_mode == "keyring":
                    raise

        if self.backend_mode in ("auto", "file"):
            raw_file = self._load_from_file(account_id)
            if raw_file:
                return CookieCredentials.model_validate_json(raw_file)

        return None

    def delete(self, account_id: str) -> None:
        """保存済み認証情報を削除する"""
        if self.backend_mode in ("auto", "keyring"):
            with contextlib.suppress(Exception):
                keyring.delete_password(SERVICE_NAME, self._key(account_id))

        if self._fallback_file.exists():
            data = self._read_all_file()
            if account_id in data:
                del data[account_id]
                self._write_all_file(data)

    @staticmethod
    def _key(account_id: str) -> str:
        return f"{account_id}:cookies"

    def _save_to_file(self, account_id: str, payload: str) -> None:
        data = self._read_all_file()
        data[account_id] = json.loads(payload)
        self._write_all_file(data)

    def _load_from_file(self, account_id: str) -> str | None:
        data = self._read_all_file()
        entry = data.get(account_id)
        return json.dumps(entry) if entry else None

    def _read_all_file(self) -> dict[str, object]:
        if not self._fallback_file.exists():
            return {}
        try:
            return json.loads(self._fallback_file.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _write_all_file(self, data: dict[str, object]) -> None:
        self.app_dir.mkdir(parents=True, exist_ok=True)
        self._fallback_file.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(self._fallback_file, stat.S_IRUSR | stat.S_IWUSR)  # 0600
