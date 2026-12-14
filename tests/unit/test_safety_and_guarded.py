"""SafetyGuard（ジッター・永続サーキットブレーカー）および GuardedXClient の単体テスト"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from xcli.clients.guarded import GuardedXClient
from xcli.core.config import SafetyConfig
from xcli.core.exceptions import (
    CircuitBreakerOpenError,
    XAccountLockedError,
    XAuthExpiredError,
    XRateLimitError,
    XSchemaChangedError,
)
from xcli.core.safety import SafetyGuard
from xcli.db.connection import Database
from xcli.db.repositories.guard_repo import GuardRepository
from xcli.models.auth import AccountInfo
from xcli.models.post import Post, PostMetrics, TimelinePage


class FakeBackendClient:
    def __init__(self) -> None:
        self.calls: int = 0
        self.refreshed: int = 0
        self.next_error: Exception | None = None
        self.fail_once_schema: bool = False

    @property
    def backend_name(self) -> str:
        return "fake"

    def verify_session(self) -> AccountInfo:
        self.calls += 1
        self._maybe_raise()
        return AccountInfo(account_id="100", screen_name="tester", display_name="Tester")

    def create_post(
        self,
        text: str,
        *,
        reply_to_id: str | None = None,
        quote_post_id: str | None = None,
        media_paths: list[Path] | None = None,
    ) -> Post:
        self.calls += 1
        self._maybe_raise()
        return Post(
            post_id="9001",
            account_id="100",
            screen_name="tester",
            content=text,
            created_at=datetime.now(UTC),
        )

    def delete_post(self, post_id: str) -> bool:
        self.calls += 1
        self._maybe_raise()
        return True

    def get_user_posts(
        self,
        user_id: str,
        *,
        limit: int = 20,
        cursor: str | None = None,
    ) -> TimelinePage:
        self.calls += 1
        self._maybe_raise()
        return TimelinePage(posts=[])

    def get_post_detail(self, post_id: str) -> tuple[Post, PostMetrics]:
        self.calls += 1
        self._maybe_raise()
        p = Post(
            post_id=post_id,
            account_id="100",
            screen_name="tester",
            content="detail",
            created_at=datetime.now(UTC),
        )
        return p, p.metrics

    def refresh_schema(self) -> bool:
        self.refreshed += 1
        return True

    def _maybe_raise(self) -> None:
        if self.fail_once_schema:
            self.fail_once_schema = False
            raise XSchemaChangedError("queryId outdated")
        if self.next_error is not None:
            err = self.next_error
            self.next_error = None
            raise err


def test_cross_process_jitter_waits_remaining_time(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    repo = GuardRepository(db)
    now = datetime(2026, 12, 14, 0, 0, 0, tzinfo=UTC)
    slept: list[float] = []

    cfg = SafetyConfig(
        read_jitter_min_sec=2.0,
        read_jitter_max_sec=2.0,
        write_jitter_min_sec=5.0,
        write_jitter_max_sec=5.0,
    )
    guard1 = SafetyGuard(
        account_id="100",
        repo=repo,
        config=cfg,
        sleep_fn=slept.append,
        now_fn=lambda: now,
    )
    guard1.before_request(is_write=True)
    guard1.record_success(is_write=True)
    assert slept == []

    # 1.5秒後に別プロセスから再度書込コマンドを実行した想定 -> 5.0 - 1.5 = 3.5秒待機するはず
    later = now + timedelta(seconds=1.5)
    guard2 = SafetyGuard(
        account_id="100",
        repo=repo,
        config=cfg,
        sleep_fn=slept.append,
        now_fn=lambda: later,
    )
    guard2.before_request(is_write=True)
    assert len(slept) == 1
    assert pytest.approx(slept[0], rel=1e-3) == 3.5


def test_circuit_breaker_trips_on_403_and_persists_until_unlock(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    repo = GuardRepository(db)
    cfg = SafetyConfig(read_jitter_min_sec=0, read_jitter_max_sec=0, write_jitter_min_sec=0, write_jitter_max_sec=0)
    guard = SafetyGuard(account_id="100", repo=repo, config=cfg, sleep_fn=lambda _: None)
    fake = FakeBackendClient()
    fake.next_error = XAccountLockedError("code 326: Account locked", http_status=403, gql_code=326)
    client = GuardedXClient(fake, guard)

    with pytest.raises(XAccountLockedError):
        client.create_post("hello")

    assert repo.get("100").circuit_status == "TRIPPED_LOCK"
    assert fake.calls == 1

    # 次回のコマンド起動時はバックエンドを一切呼ばずに即座に CircuitBreakerOpenError で遮断
    with pytest.raises(CircuitBreakerOpenError) as exc_info:
        client.verify_session()
    assert exc_info.value.status == "TRIPPED_LOCK"
    assert fake.calls == 1

    # 手動 unlock 後は通信再開可能
    guard.reset()
    info = client.verify_session()
    assert info.screen_name == "tester"
    assert fake.calls == 2


def test_circuit_breaker_429_cooldown_and_auto_recovery(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    repo = GuardRepository(db)
    current_time = datetime(2026, 12, 14, 1, 0, 0, tzinfo=UTC)
    reset_time = current_time + timedelta(minutes=10)

    cfg = SafetyConfig(read_jitter_min_sec=0, read_jitter_max_sec=0)
    guard = SafetyGuard(
        account_id="100",
        repo=repo,
        config=cfg,
        sleep_fn=lambda _: None,
        now_fn=lambda: current_time,
    )
    fake = FakeBackendClient()
    fake.next_error = XRateLimitError("Too Many Requests", reset_at=reset_time)
    client = GuardedXClient(fake, guard)

    with pytest.raises(XRateLimitError):
        client.get_user_posts("100")

    assert repo.get("100").circuit_status == "COOLDOWN"

    # クールダウン期間中はブロック
    with pytest.raises(CircuitBreakerOpenError):
        client.get_user_posts("100")
    assert fake.calls == 1

    # クールダウン終了時刻を過ぎると自動復帰
    current_time = reset_time + timedelta(minutes=5)
    page = client.get_user_posts("100")
    assert page.posts == []
    assert repo.get("100").circuit_status == "CLOSED"
    assert fake.calls == 2


def test_circuit_breaker_401_trips_auth_and_auto_schema_refresh(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    repo = GuardRepository(db)
    cfg = SafetyConfig(read_jitter_min_sec=0, read_jitter_max_sec=0)
    guard = SafetyGuard(account_id="100", repo=repo, config=cfg, sleep_fn=lambda _: None)
    fake = FakeBackendClient()
    fake.fail_once_schema = True
    client = GuardedXClient(fake, guard)

    # XSchemaChangedError 発生時は refresh_schema() を1回呼んで自動再試行し成功する
    info = client.verify_session()
    assert info.account_id == "100"
    assert fake.refreshed == 1
    assert fake.calls == 2

    # 401 の場合は TRIPPED_AUTH に遷移
    fake.next_error = XAuthExpiredError("Session expired", http_status=401)
    with pytest.raises(XAuthExpiredError):
        client.verify_session()
    assert repo.get("100").circuit_status == "TRIPPED_AUTH"
