import subprocess
import sys

import pytest

from src.huawei_health_mcp.auth import credential_store as store_module
from src.huawei_health_mcp.auth.credential_store import (
    CredentialStore,
    CredentialStoreError,
    StoredCredentials,
)

_HEADERS = {"Authorization": "Bearer synthetic-secret", "x-client-id": "synthetic-id"}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI only")
def test_dpapi_store_round_trip_and_ciphertext(tmp_path):
    store = CredentialStore(tmp_path / "creds.dpapi")
    credentials = StoredCredentials(
        headers=_HEADERS,
        page_url="https://camp.example/training",
    )
    store.save(credentials)
    ciphertext = store.path.read_bytes()
    assert b"synthetic-secret" not in ciphertext
    assert b"synthetic-id" not in ciphertext
    assert store.load() == credentials
    store.clear()
    assert store.load() is None


def test_store_rejects_unrecognized_headers():
    """The allowlist is validated before any backend is touched."""
    store = CredentialStore("creds.dpapi")
    with pytest.raises(CredentialStoreError):
        store.save(StoredCredentials({
            "Authorization": "Bearer synthetic",
            "x-client-id": "synthetic-id",
            "x-unrelated-secret": "do-not-save",
        }))


def test_storage_capability_matches_platform():
    """supported()/backend_name() must agree with the platform branch logic."""
    expected = {"win32": "dpapi", "darwin": "keychain"}.get(sys.platform)
    assert CredentialStore.backend_name() == (expected or "unsupported")
    assert CredentialStore.supported() is (expected is not None)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Keychain only")
def test_keychain_service_isolated_per_path():
    """A caller-supplied path yields a distinct item so tests never touch the real one."""
    assert CredentialStore().keychain_service == "HuaweiTrainingCampMCP"
    assert (
        CredentialStore("creds.dpapi").keychain_service
        == "HuaweiTrainingCampMCP/creds.dpapi"
    )
    assert (
        CredentialStore(keychain_service="custom").keychain_service == "custom"
    )


class _FakeSecurity:
    """Replay the `security` CLI contract without touching a real keychain."""

    def __init__(self):
        self.calls: list[tuple[list[str], str | None]] = []
        self.stored: str | None = None

    def __call__(self, args, *, stdin_text=None):
        self.calls.append((list(args), stdin_text))
        if args == ["-i"]:
            self.stored = stdin_text.split('-w "', 1)[1].rsplit('"', 1)[0]
            return subprocess.CompletedProcess(["security", *args], 0, "", "")
        if args[0] == "find-generic-password":
            if self.stored is None:
                return subprocess.CompletedProcess(["security", *args], 44, "", "not found")
            payload = f"{self.stored}\n" if "-w" in args else "item\n"
            return subprocess.CompletedProcess(["security", *args], 0, payload, "")
        if args[0] == "delete-generic-password":
            existed = self.stored is not None
            self.stored = None
            code = 0 if existed else 44
            return subprocess.CompletedProcess(["security", *args], code, "", "")
        raise AssertionError(f"unexpected security invocation: {args}")


@pytest.fixture
def fake_security(monkeypatch):
    fake = _FakeSecurity()
    monkeypatch.setattr(store_module, "_run_security", fake)
    return fake


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Keychain only")
def test_keychain_round_trip_never_puts_secret_in_argv(fake_security):
    store = CredentialStore(keychain_service="HuaweiTrainingCampMCP/test")
    credentials = StoredCredentials(
        headers=_HEADERS,
        page_url="https://camp.example/training",
    )
    assert store.exists() is False

    store.save(credentials)
    assert store.exists() is True
    assert store.load() == credentials

    # The payload travels on stdin as base64; no argument carries the secret.
    for args, _ in fake_security.calls:
        assert "synthetic-secret" not in " ".join(args)
    write_calls = [(args, stdin) for args, stdin in fake_security.calls if args == ["-i"]]
    assert len(write_calls) == 1
    _, write_stdin = write_calls[0]
    assert "synthetic-secret" not in write_stdin

    store.clear()
    assert store.exists() is False
    assert store.load() is None


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Keychain only")
def test_keychain_read_failure_is_not_silently_empty(fake_security, monkeypatch):
    store = CredentialStore(keychain_service="HuaweiTrainingCampMCP/test")

    def failing(args, *, stdin_text=None):
        return subprocess.CompletedProcess(["security", *args], 1, "", "denied")

    monkeypatch.setattr(store_module, "_run_security", failing)
    with pytest.raises(CredentialStoreError):
        store.load()
