from src.huawei_health_mcp.auth.auth_manager import AuthManager, AuthStatus
from src.huawei_health_mcp.auth.credential_store import CredentialStoreError, StoredCredentials


class MemoryStore:
    def __init__(self, stored=None):
        self.stored = stored

    def load(self):
        return self.stored

    def save(self, credentials):
        self.stored = credentials


class FakeEnvironment:
    def __init__(self, headers=None):
        self.headers = headers or {}

    def get_headers(self):
        return dict(self.headers)


class FakeBrowser:
    def __init__(self, refreshed):
        self.refreshed = refreshed
        self.seen_start_url = None

    def refresh(self, start_url):
        self.seen_start_url = start_url
        return self.refreshed


def test_stored_credentials_precede_environment_fallback():
    store = MemoryStore(StoredCredentials(
        {"Authorization": "Bearer stored", "x-client-id": "stored-client"},
        "https://camp.example/training",
    ))
    manager = AuthManager(
        store,
        browser_provider=FakeBrowser(None),
        environment_provider=FakeEnvironment({
            "Authorization": "Bearer env", "x-client-id": "env-client"
        }),
    )
    assert manager.get_headers()["Authorization"] == "Bearer stored"
    assert manager.status == AuthStatus.VALID


def test_recovery_saves_refreshed_credentials_and_updates_status():
    store = MemoryStore(StoredCredentials(
        {"Authorization": "Bearer old", "x-client-id": "old-client"},
        "https://camp.example/training",
    ))
    new = StoredCredentials(
        {"Authorization": "Bearer new", "x-client-id": "new-client"},
        "https://camp.example/training",
    )
    browser = FakeBrowser(new)
    manager = AuthManager(store, browser_provider=browser, environment_provider=FakeEnvironment())
    manager.mark_expired()
    assert manager.status == AuthStatus.EXPIRED
    assert manager.recover() is True
    assert browser.seen_start_url == "https://camp.example/training"
    assert store.stored == new
    assert manager.get_headers()["Authorization"] == "Bearer new"
    assert manager.status == AuthStatus.VALID


def test_no_credentials_requires_manual_authentication():
    manager = AuthManager(MemoryStore(), environment_provider=FakeEnvironment())
    try:
        manager.get_headers()
    except Exception as exc:
        assert "scripts/auth_login.py" in str(exc)
    else:
        raise AssertionError("Expected missing-credentials error")
    assert manager.status == AuthStatus.REAUTH_REQUIRED


class ToggleStore(MemoryStore):
    """A store that can simulate a read-only or unreadable local backend."""

    def __init__(self, stored=None):
        super().__init__(stored)
        self.read_only = False
        self.fail_load = False

    def load(self):
        if self.fail_load:
            raise CredentialStoreError("local store unreadable")
        return self.stored

    def save(self, credentials):
        if self.read_only:
            raise CredentialStoreError("local store is read-only")
        super().save(credentials)


_PAGE = "https://camp.example/training"
_OLD = StoredCredentials({"Authorization": "Bearer old", "x-client-id": "client"}, _PAGE)
_NEW = StoredCredentials({"Authorization": "Bearer new", "x-client-id": "client"}, _PAGE)


def test_recovery_succeeds_when_store_rejects_write():
    """受限进程只能读本地凭证时，新凭证应在内存生效而不是让恢复失败。"""
    store = ToggleStore(_OLD)
    store.read_only = True
    manager = AuthManager(
        store, browser_provider=FakeBrowser(_NEW), environment_provider=FakeEnvironment()
    )
    manager.mark_expired()
    assert manager.recover() is True
    assert manager.status == AuthStatus.VALID
    assert manager.get_headers()["Authorization"] == "Bearer new"
    assert store.stored == _OLD  # 没有误写成功


def test_expired_drops_in_memory_credentials():
    """内存凭证再次过期时必须丢弃，否则会一直拿它重试而不再重捕。"""
    store = ToggleStore(_OLD)
    store.read_only = True
    manager = AuthManager(
        store, browser_provider=FakeBrowser(_NEW), environment_provider=FakeEnvironment()
    )
    manager.mark_expired()
    assert manager.recover() is True
    assert manager.get_headers()["Authorization"] == "Bearer new"
    manager.mark_expired()
    assert manager.get_headers()["Authorization"] == "Bearer old"


def test_recovery_reuses_in_memory_route_when_store_unreadable():
    """本地存储读失败时，仍可用内存里的 page_url 再抓一次。"""
    store = ToggleStore(_OLD)
    store.read_only = True
    browser = FakeBrowser(_NEW)
    manager = AuthManager(store, browser_provider=browser, environment_provider=FakeEnvironment())
    manager.mark_expired()
    assert manager.recover() is True

    store.fail_load = True
    browser.seen_start_url = None
    manager.mark_expired()
    assert manager.recover() is True
    assert browser.seen_start_url == _NEW.page_url
