"""Report whether this OS user has a decryptable local credential set."""

from __future__ import annotations

from src.huawei_health_mcp.auth.credential_store import CredentialStore, CredentialStoreError


def main() -> int:
    print(f"CRED_STORE={CredentialStore.backend_name()}")
    try:
        credentials = CredentialStore().load()
    except CredentialStoreError:
        print("CREDENTIAL_STATUS=ERROR (local credentials unavailable)")
        return 2
    if credentials is None:
        print("CREDENTIAL_STATUS=REAUTH_REQUIRED (no local credentials)")
        return 1
    print("CREDENTIAL_STATUS=VALID (decryptable; no network request made)")
    print(f"RECOVERY_ROUTE={'available' if credentials.page_url else 'unavailable'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
