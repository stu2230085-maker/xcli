"""Cookie抽出・手動パーサー・CredentialStoreの単体テスト"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from xcli.auth.cdp_provider import extract_x_cookies
from xcli.auth.manual_provider import parse_cookie_input
from xcli.auth.store import CredentialStore
from xcli.models.auth import CookieCredentials


def test_extract_x_cookies_filters_domain() -> None:
    raw_cookies = [
        {"domain": ".example.com", "name": "auth_token", "value": "wrong_token"},
        {"domain": ".x.com", "name": "auth_token", "value": "real_auth_token_12345"},
        {"domain": "x.com", "name": "ct0", "value": "real_ct0_token_67890"},
        {"domain": ".x.com", "name": "twid", "value": "u%3D987654321"},
    ]
    extracted = extract_x_cookies(raw_cookies)
    assert extracted == ("real_auth_token_12345", "real_ct0_token_67890", "u%3D987654321")


def test_parse_cookie_input_supports_header_and_json() -> None:
    header = "Cookie: guest_id=v1; auth_token=tok_abcdefghijk; ct0=csrf_1234567890; twid=u%3D42"
    assert parse_cookie_input(header) == ("tok_abcdefghijk", "csrf_1234567890", "u%3D42")

    json_export = """
    [
        {"name": "auth_token", "value": "json_auth_123456", "domain": ".x.com"},
        {"name": "ct0", "value": "json_ct0_654321", "domain": ".x.com"}
    ]
    """
    assert parse_cookie_input(json_export) == ("json_auth_123456", "json_ct0_654321", None)


def test_cookie_credentials_extract_user_id() -> None:
    c1 = CookieCredentials(auth_token="a" * 16, ct0="b" * 16, twid="u%3D123456789")
    assert c1.extract_user_id() == "123456789"

    c2 = CookieCredentials(auth_token="a" * 16, ct0="b" * 16, twid='"u=555666"')
    assert c2.extract_user_id() == "555666"


def test_credential_store_file_backend_permissions(tmp_path: Path) -> None:
    store = CredentialStore(app_dir=tmp_path, backend_mode="file")
    creds = CookieCredentials(
        auth_token="secret_auth_token_123",
        ct0="secret_ct0_token_456",
        twid="u%3D777",
        user_agent="Mozilla/5.0 Test",
    )
    used = store.save("777", creds)
    assert used == "file"

    cred_file = tmp_path / "credentials.json"
    assert cred_file.exists()
    if os.name != "nt":
        mode = stat.S_IMODE(cred_file.stat().st_mode)
        assert mode == 0o600

    loaded = store.load("777")
    assert loaded is not None
    assert loaded.auth_token == "secret_auth_token_123"
    assert loaded.ct0 == "secret_ct0_token_456"

    store.delete("777")
    assert store.load("777") is None
