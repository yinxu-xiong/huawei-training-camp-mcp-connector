"""Authentication state and bounded browser recovery for HTC API calls."""

from __future__ import annotations

from enum import Enum
from threading import Lock

from .credential_store import CredentialStore, CredentialStoreError, StoredCredentials
from .providers import BrowserSessionProvider, EnvironmentProvider


class AuthStatus(str, Enum):
    VALID = "VALID"
    EXPIRED = "EXPIRED"
    RECOVERING = "RECOVERING"
    REAUTH_REQUIRED = "REAUTH_REQUIRED"
    ERROR = "ERROR"


class AuthUnavailableError(RuntimeError):
    """No usable local or environment credentials are available."""


class AuthManager:
    """Resolve current credentials and perform at most one bounded recovery."""

    def __init__(
        self,
        store: CredentialStore,
        browser_provider: BrowserSessionProvider | None = None,
        environment_provider: EnvironmentProvider | None = None,
    ):
        self.store = store
        self.browser_provider = browser_provider or BrowserSessionProvider(store)
        self.environment_provider = environment_provider or EnvironmentProvider()
        self.status = AuthStatus.VALID
        self._lock = Lock()
        # 受限进程（例如沙箱里的 macOS 钥匙串）可能只能读本地凭证、不能写。
        # 此时捕获到的新凭证只在本进程内生效，进程重启后再用本地存储重试。
        self._live_credentials: StoredCredentials | None = None
        # 内存凭证已被服务端判过期：不再用于请求，但保留 route 供下次重捕。
        self._live_stale = False

    def get_headers(self) -> dict[str, str]:
        live = self._live_credentials
        if (
            live is not None
            and not self._live_stale
            and _has_required_headers(live.headers)
        ):
            self.status = AuthStatus.VALID
            return dict(live.headers)
        try:
            stored = self.store.load()
        except CredentialStoreError:
            stored = None
        if stored and _has_required_headers(stored.headers):
            self.status = AuthStatus.VALID
            return dict(stored.headers)
        env_headers = self.environment_provider.get_headers()
        if _has_required_headers(env_headers):
            self.status = AuthStatus.VALID
            return env_headers
        self.status = AuthStatus.REAUTH_REQUIRED
        raise AuthUnavailableError(
            "Huawei Training Camp credentials are unavailable; run scripts/auth_login.py."
        )

    def mark_expired(self) -> None:
        # 内存凭证也失效了：不再用于请求，但 page_url 留着以便原地重捕。
        self._live_stale = True
        self.status = AuthStatus.EXPIRED

    def recover(self) -> bool:
        """Capture and persist one fresh successful browser request, if possible."""
        with self._lock:
            self.status = AuthStatus.RECOVERING
            try:
                try:
                    current = self.store.load()
                except CredentialStoreError:
                    current = None
                current = current or self._live_credentials
                if current is None:
                    self.status = AuthStatus.REAUTH_REQUIRED
                    return False
                replacement = self.browser_provider.refresh(current.page_url)
                if replacement is None or not _has_required_headers(replacement.headers):
                    self.status = AuthStatus.REAUTH_REQUIRED
                    return False
                try:
                    self.store.save(replacement)
                except Exception:
                    # 本地存储只读（沙箱 / 受限钥匙串访问）：新凭证在本进程内
                    # 生效，不把这次恢复判为失败。冷启动后会再用旧凭证重抓一次。
                    self._live_credentials = replacement
                    self._live_stale = False
                    self.status = AuthStatus.VALID
                    return True
                self._live_credentials = None
                self._live_stale = False
                self.status = AuthStatus.VALID
                return True
            except Exception:
                self.status = AuthStatus.ERROR
                return False


def _has_required_headers(headers: dict[str, str]) -> bool:
    return bool(headers.get("Authorization") and headers.get("x-client-id"))
