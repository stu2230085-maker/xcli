"""認証管理ユースケースサービス"""

from __future__ import annotations

from dataclasses import dataclass

from xcli.clients.factory import create_raw_client
from xcli.core.exceptions import AuthNotConfiguredError
from xcli.core.safety import SafetyGuard
from xcli.core.services.context import AppContext
from xcli.models.auth import AccountInfo, CookieCredentials
from xcli.models.draft import GuardState


@dataclass
class AuthStatusReport:
    account: AccountInfo | None
    has_credentials: bool
    guard_state: GuardState | None
    backend_name: str
    online_verified: bool = False


class AuthService:
    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx

    def complete_login(
        self,
        creds: CookieCredentials,
        *,
        verify_online: bool = True,
        fallback_screen_name: str = "local_user",
    ) -> tuple[AccountInfo, str]:
        """回収したCookieを検証・暗号化保存し、サーキットブレーカーをリセットする"""
        if verify_online:
            raw_client = create_raw_client(
                creds,
                self.ctx.config,
                backend_override=self.ctx.backend_override,
            )
            account = raw_client.verify_session()
        else:
            uid = creds.extract_user_id() or "local"
            account = AccountInfo(
                account_id=uid,
                screen_name=fallback_screen_name,
                display_name=fallback_screen_name,
                user_agent=creds.user_agent,
            )

        if creds.user_agent and not account.user_agent:
            account.user_agent = creds.user_agent

        storage_used = self.ctx.cred_store.save(account.account_id, creds)
        account.is_default = True
        self.ctx.accounts.upsert(account)

        self.ctx.config.active_account_id = account.account_id
        self.ctx.save_config()

        # ログイン成功時に TRIPPED_AUTH 等のブレーカー状態をリセット
        guard = SafetyGuard(
            account_id=account.account_id,
            repo=self.ctx.guards,
            config=self.ctx.config.safety,
        )
        guard.reset()
        return account, storage_used

    def require_active_session(self) -> tuple[AccountInfo, CookieCredentials]:
        """現在有効なアカウント情報とCookieを取得する（未ログインなら例外送出）"""
        account = self._resolve_account()
        if not account:
            raise AuthNotConfiguredError(
                "ログイン済みのアカウントがありません。`xcli auth login` を実行してください。"
            )
        creds = self.ctx.cred_store.load(account.account_id)
        if not creds:
            raise AuthNotConfiguredError(
                f"アカウント @{account.screen_name} ({account.account_id}) のCookie情報が見つかりません。"
                "`xcli auth login` で再認証してください。"
            )
        return account, creds

    def get_status(self, *, verify_online: bool = False) -> AuthStatusReport:
        account = self._resolve_account()
        backend = self.ctx.backend_override or self.ctx.config.client.backend
        if not account:
            return AuthStatusReport(
                account=None,
                has_credentials=False,
                guard_state=None,
                backend_name=backend,
            )

        creds = self.ctx.cred_store.load(account.account_id)
        guard_state = self.ctx.guards.get(account.account_id)
        verified = False

        if verify_online and creds is not None:
            client = self.ctx.build_guarded_client(account.account_id, creds)
            fresh_account = client.verify_session()
            fresh_account.is_default = account.is_default
            self.ctx.accounts.upsert(fresh_account)
            account = fresh_account
            guard_state = self.ctx.guards.get(account.account_id)
            verified = True

        return AuthStatusReport(
            account=account,
            has_credentials=creds is not None,
            guard_state=guard_state,
            backend_name=backend,
            online_verified=verified,
        )

    def unlock_circuit_breaker(self) -> GuardState:
        account = self._resolve_account()
        if not account:
            raise AuthNotConfiguredError("ロック解除対象のアカウントが存在しません。")
        guard = SafetyGuard(
            account_id=account.account_id,
            repo=self.ctx.guards,
            config=self.ctx.config.safety,
        )
        return guard.reset()

    def logout(self) -> AccountInfo | None:
        account = self._resolve_account()
        if not account:
            return None
        self.ctx.cred_store.delete(account.account_id)
        self.ctx.accounts.delete(account.account_id)
        if self.ctx.config.active_account_id == account.account_id:
            next_acc = self.ctx.accounts.get_default()
            self.ctx.config.active_account_id = next_acc.account_id if next_acc else None
            self.ctx.save_config()
        return account

    def _resolve_account(self) -> AccountInfo | None:
        target = self.ctx.account_override or self.ctx.config.active_account_id
        if target:
            by_id = self.ctx.accounts.get(target)
            if by_id:
                return by_id
            # screen_name 指定でのオーバーライドにも対応
            cleaned = target.lstrip("@").lower()
            for acc in self.ctx.accounts.list_all():
                if acc.screen_name.lower() == cleaned:
                    return acc
        return self.ctx.accounts.get_default()
