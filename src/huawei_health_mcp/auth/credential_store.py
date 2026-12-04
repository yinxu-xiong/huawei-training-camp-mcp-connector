"""Platform-backed storage for local Training Camp request credentials.

Windows: DPAPI (CryptProtectData) — one encrypted file per Windows user under
    %LOCALAPPDATA%\\HuaweiTrainingCampMCP\\.
macOS: Keychain — one generic-password item owned by the login user; nothing is
    written to disk. The stored password is the base64 payload.
Other platforms: unsupported; use the HTC_* environment variables (see README).
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_ALLOWED_HEADERS = {"Authorization", "x-client-id", "x-version", "Cookie"}
_KEYCHAIN_SERVICE = "HuaweiTrainingCampMCP"
_KEYCHAIN_ACCOUNT = "local"
# errSecItemNotFound: `security` exits 44 when the item is absent.
_KEYCHAIN_NOT_FOUND = 44


class CredentialStoreError(RuntimeError):
    """Credential storage failed; exception text never includes secret values."""


@dataclass(frozen=True)
class StoredCredentials:
    headers: dict[str, str]
    page_url: str | None = None


def _validate_headers(headers: dict[str, str]) -> None:
    """Reject any header set outside the connector's allowlist."""
    if (
        not headers.get("Authorization")
        or not headers.get("x-client-id")
        or set(headers) - _ALLOWED_HEADERS
    ):
        raise CredentialStoreError("Credential header set is invalid.")


def _serialize(credentials: StoredCredentials) -> bytes:
    _validate_headers(credentials.headers)
    return json.dumps(
        {"headers": credentials.headers, "page_url": credentials.page_url},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _deserialize(payload: bytes) -> StoredCredentials:
    parsed = json.loads(payload.decode("utf-8"))
    headers = parsed["headers"]
    page_url = parsed.get("page_url")
    if not isinstance(headers, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in headers.items()
    ):
        raise ValueError("invalid header map")
    if page_url is not None and not isinstance(page_url, str):
        raise ValueError("invalid page URL")
    if not headers.get("Authorization") or not headers.get("x-client-id"):
        raise ValueError("missing required headers")
    return StoredCredentials(headers=dict(headers), page_url=page_url)


class CredentialStore:
    """Encrypt credentials for the current OS user on this computer."""

    def __init__(self, path: str | Path | None = None, *, keychain_service: str | None = None):
        self.path = Path(path) if path is not None else None
        # A caller-supplied path isolates test/verification runs from the item
        # used by the real service, so an experiment never overwrites it.
        if keychain_service is not None:
            self.keychain_service = keychain_service
        elif self.path is not None:
            self.keychain_service = f"{_KEYCHAIN_SERVICE}/{self.path.name}"
        else:
            self.keychain_service = _KEYCHAIN_SERVICE
        if sys.platform == "win32" and self.path is None:
            base = os.environ.get("LOCALAPPDATA")
            if not base:
                raise CredentialStoreError("LOCALAPPDATA is unavailable.")
            self.path = Path(base) / "HuaweiTrainingCampMCP" / "credentials.dpapi"

    @classmethod
    def supported(cls) -> bool:
        """Whether this platform has a local encrypted credential store."""
        return sys.platform in ("win32", "darwin")

    @classmethod
    def backend_name(cls) -> str:
        """Short label for diagnostics; never includes credential values."""
        return {"win32": "dpapi", "darwin": "keychain"}.get(sys.platform, "unsupported")

    def exists(self) -> bool:
        if sys.platform == "win32":
            return self.path is not None and self.path.is_file()
        if sys.platform == "darwin":
            return self._keychain_exists()
        return False

    def save(self, credentials: StoredCredentials) -> None:
        payload = _serialize(credentials)
        if sys.platform == "win32":
            self._dpapi_write(payload)
        elif sys.platform == "darwin":
            self._keychain_write(payload)
        else:
            raise CredentialStoreError(
                "Local credential storage is unavailable on this platform; "
                "use the HTC_* environment variables."
            )

    def load(self) -> StoredCredentials | None:
        if sys.platform == "win32":
            payload = self._dpapi_read()
        elif sys.platform == "darwin":
            payload = self._keychain_read()
        else:
            raise CredentialStoreError(
                "Local credential storage is unavailable on this platform; "
                "use the HTC_* environment variables."
            )
        if payload is None:
            return None
        try:
            return _deserialize(payload)
        except Exception as exc:
            raise CredentialStoreError(
                "Stored credentials are invalid or unavailable to this OS user."
            ) from exc

    def clear(self) -> None:
        if sys.platform == "win32":
            try:
                if self.path is not None:
                    self.path.unlink(missing_ok=True)
            except OSError as exc:
                raise CredentialStoreError("Could not remove encrypted credentials.") from exc
        elif sys.platform == "darwin":
            self._keychain_delete()
        else:
            raise CredentialStoreError(
                "Local credential storage is unavailable on this platform; "
                "use the HTC_* environment variables."
            )

    # ---- Windows DPAPI -------------------------------------------------

    def _dpapi_write(self, payload: bytes) -> None:
        if self.path is None:
            raise CredentialStoreError("Credential path is unavailable.")
        encrypted = _dpapi_protect(payload)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=self.path.parent, prefix=".credentials-", delete=False
            ) as handle:
                temp_name = handle.name
                handle.write(encrypted)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.path)
        except OSError as exc:
            if temp_name:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
            raise CredentialStoreError("Could not save encrypted credentials.") from exc

    def _dpapi_read(self) -> bytes | None:
        if self.path is None:
            return None
        try:
            encrypted = self.path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise CredentialStoreError("Could not read encrypted credentials.") from exc
        try:
            return _dpapi_unprotect(encrypted)
        except Exception as exc:
            raise CredentialStoreError(
                "Encrypted credentials are invalid or unavailable to this Windows user."
            ) from exc

    # ---- macOS Keychain ------------------------------------------------

    def _keychain_exists(self) -> bool:
        result = _run_security(
            ["find-generic-password", "-s", self.keychain_service, "-a", _KEYCHAIN_ACCOUNT]
        )
        return result.returncode == 0

    def _keychain_write(self, payload: bytes) -> None:
        encoded = base64.b64encode(payload).decode("ascii")
        # Feed the command through `security -i` so the payload stays out of
        # the process argument list. base64 never needs shell quoting.
        script = (
            "add-generic-password -U"
            f' -s "{self.keychain_service}" -a "{_KEYCHAIN_ACCOUNT}" -w "{encoded}"\n'
        )
        result = _run_security(["-i"], stdin_text=script)
        if result.returncode != 0:
            raise CredentialStoreError(
                "macOS could not store credentials in the keychain."
            )

    def _keychain_read(self) -> bytes | None:
        result = _run_security(
            [
                "find-generic-password",
                "-s",
                self.keychain_service,
                "-a",
                _KEYCHAIN_ACCOUNT,
                "-w",
            ]
        )
        if result.returncode == _KEYCHAIN_NOT_FOUND:
            return None
        if result.returncode != 0:
            raise CredentialStoreError("macOS could not read credentials from the keychain.")
        encoded = (result.stdout or "").strip()
        if not encoded:
            return None
        try:
            return base64.b64decode(encoded.encode("ascii"), validate=True)
        except Exception as exc:
            raise CredentialStoreError(
                "Keychain credentials are invalid or unavailable to this OS user."
            ) from exc

    def _keychain_delete(self) -> None:
        result = _run_security(
            ["delete-generic-password", "-s", self.keychain_service, "-a", _KEYCHAIN_ACCOUNT]
        )
        if result.returncode not in (0, _KEYCHAIN_NOT_FOUND):
            raise CredentialStoreError("macOS could not remove keychain credentials.")


def _run_security(args: list[str], *, stdin_text: str | None = None) -> subprocess.CompletedProcess:
    """Run the macOS `security` CLI without ever logging its output."""
    try:
        return subprocess.run(
            ["security", *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CredentialStoreError("The macOS keychain tool could not be run.") from exc


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_ulong), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _make_blob(data: bytes) -> tuple[_DataBlob, Any]:
    buffer = ctypes.create_string_buffer(data, len(data))
    return _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))), buffer


def _dpapi_protect(data: bytes) -> bytes:
    if os.name != "nt":
        raise CredentialStoreError("DPAPI credential storage is available only on Windows.")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    source, keepalive = _make_blob(data)
    result = _DataBlob()
    protect = crypt32.CryptProtectData
    protect.argtypes = [ctypes.POINTER(_DataBlob), ctypes.c_wchar_p,
                        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                        ctypes.c_ulong, ctypes.POINTER(_DataBlob)]
    protect.restype = ctypes.c_int
    try:
        if not protect(ctypes.byref(source), "Huawei Training Camp MCP", None, None,
                       None, 0x1, ctypes.byref(result)):
            raise CredentialStoreError("Windows could not encrypt credentials with DPAPI.")
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        if result.pbData:
            kernel32.LocalFree(result.pbData)
        del keepalive


def _dpapi_unprotect(data: bytes) -> bytes:
    if os.name != "nt":
        raise CredentialStoreError("DPAPI credential storage is available only on Windows.")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    source, keepalive = _make_blob(data)
    result = _DataBlob()
    unprotect = crypt32.CryptUnprotectData
    unprotect.argtypes = [ctypes.POINTER(_DataBlob), ctypes.c_void_p,
                          ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_ulong, ctypes.POINTER(_DataBlob)]
    unprotect.restype = ctypes.c_int
    try:
        if not unprotect(ctypes.byref(source), None, None, None, None, 0x1,
                         ctypes.byref(result)):
            raise CredentialStoreError("Windows could not decrypt credentials with DPAPI.")
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        if result.pbData:
            kernel32.LocalFree(result.pbData)
        del keepalive
