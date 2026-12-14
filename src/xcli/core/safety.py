"""アカウントロック・BAN防止用のジッター待機およびSQLite永続化サーキットブレーカー"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from xcli.core.config import SafetyConfig
from xcli.core.exceptions import (
    CircuitBreakerOpenError,
    XAccountLockedError,
    XApiError,
    XAuthExpiredError,
    XRateLimitError,
)
from xcli.db.repositories.guard_repo import GuardRepository
from xcli.models.draft import GuardState


class SafetyGuard:
    """プロセスを跨いでリクエスト間隔（ジッター）とサーキットブレーカーを強制する安全装置"""

    def __init__(
        self,
        *,
        account_id: str,
        repo: GuardRepository,
        config: SafetyConfig,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.account_id = account_id
        self.repo = repo
        self.config = config
        self._sleep = sleep_fn
        self._now = now_fn

    def before_request(self, *, is_write: bool = False, bypass_guard: bool = False) -> GuardState:
        """リクエスト実行前のブレーカー確認とジッター待機"""
        state = self.repo.get(self.account_id)
        if not self.config.enabled or bypass_guard:
            return state

        now = self._now()

        # 1. サーキットブレーカー状態チェック
        if state.circuit_status == "TRIPPED_LOCK":
            raise CircuitBreakerOpenError(
                status=state.circuit_status,
                reason=state.trip_reason
                or "403/アカウントロックまたはBot検知のため全通信を遮断しています。ブラウザで状態確認後 `xcli auth unlock` を実行してください。",
            )

        if state.circuit_status == "TRIPPED_AUTH":
            raise CircuitBreakerOpenError(
                status=state.circuit_status,
                reason=state.trip_reason
                or "401/セッション失効を検知したため通信を停止しています。`xcli auth login` で再認証してください。",
            )

        if state.circuit_status == "COOLDOWN":
            if state.cooldown_until and now < self._ensure_utc(state.cooldown_until):
                raise CircuitBreakerOpenError(
                    status=state.circuit_status,
                    reason=state.trip_reason or "429/レート制限によりクールダウン待機中です。",
                    cooldown_until=state.cooldown_until,
                )
            # クールダウン期間終了により自動復帰
            state.circuit_status = "CLOSED"
            state.trip_reason = None
            state.cooldown_until = None
            self.repo.save(state)

        # 2. プロセス間ジッター待機（前回リクエストからの経過時間を考慮）
        if is_write:
            min_s, max_s = self.config.write_jitter_min_sec, self.config.write_jitter_max_sec
            ref_time = state.last_write_at or state.last_request_at
        else:
            min_s, max_s = self.config.read_jitter_min_sec, self.config.read_jitter_max_sec
            ref_time = state.last_request_at

        if ref_time is not None and max_s > 0:
            target_gap = random.uniform(min_s, max(min_s, max_s))
            elapsed = (now - self._ensure_utc(ref_time)).total_seconds()
            wait_sec = target_gap - elapsed
            if wait_sec > 0:
                self._sleep(wait_sec)

        return state

    def record_success(self, *, is_write: bool = False) -> None:
        """正常通信完了を記録する"""
        state = self.repo.get(self.account_id)
        now = self._now()
        state.last_request_at = now
        if is_write:
            state.last_write_at = now
        state.consecutive_errors = 0
        if state.circuit_status == "COOLDOWN":
            state.circuit_status = "CLOSED"
            state.trip_reason = None
            state.cooldown_until = None
        self.repo.save(state)

    def record_failure(self, exc: Exception) -> None:
        """通信例外を分類し、必要に応じてサーキットブレーカーを作動（Trip）させる"""
        state = self.repo.get(self.account_id)
        now = self._now()
        state.last_request_at = now
        state.consecutive_errors += 1

        if isinstance(exc, XAccountLockedError):
            state.circuit_status = "TRIPPED_LOCK"
            state.trip_reason = str(exc)
            state.cooldown_until = None
        elif isinstance(exc, XAuthExpiredError):
            state.circuit_status = "TRIPPED_AUTH"
            state.trip_reason = str(exc)
            state.cooldown_until = None
        elif isinstance(exc, XRateLimitError):
            state.circuit_status = "COOLDOWN"
            state.trip_reason = str(exc)
            if exc.reset_at and self._ensure_utc(exc.reset_at) > now:
                # リセット時刻にさらに30〜120秒の安全マージンを加算
                state.cooldown_until = self._ensure_utc(exc.reset_at) + timedelta(
                    seconds=random.uniform(30, 120)
                )
            else:
                extra_min = random.uniform(3.0, 7.0)
                state.cooldown_until = now + timedelta(
                    minutes=self.config.default_cooldown_minutes + extra_min
                )
        elif isinstance(exc, XApiError) and state.consecutive_errors >= 5:
            # 未知のAPIエラーが5回連続した場合も一時クールダウンで暴走を防止
            state.circuit_status = "COOLDOWN"
            state.trip_reason = f"連続APIエラー({state.consecutive_errors}回): {exc}"
            state.cooldown_until = now + timedelta(minutes=5)

        self.repo.save(state)

    def reset(self) -> GuardState:
        """ログイン成功時や `xcli auth unlock` 実行時にブレーカーをCLOSEDへ戻す"""
        state = self.repo.get(self.account_id)
        state.circuit_status = "CLOSED"
        state.trip_reason = None
        state.cooldown_until = None
        state.consecutive_errors = 0
        self.repo.save(state)
        return state

    @staticmethod
    def _ensure_utc(dt: datetime) -> datetime:
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
