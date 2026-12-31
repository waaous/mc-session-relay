from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from mc_relay.secure_store import SecureStoreError, TokenStore

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI only")


def test_dpapi_roundtrip_and_no_plaintext_tokens(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "auth.dat")
    record = {
        "refresh_token": "super-secret-refresh-token",
        "mc_access_token": "super-secret-access-token",
        "profile_id": "11223344556677889900aabbccddeeff",
    }
    store.save(record)
    raw = store.path.read_text(encoding="ascii")
    assert "super-secret" not in raw
    envelope = json.loads(raw)
    assert envelope["protection"] == "windows-dpapi-current-user"
    assert envelope["version"] == 1
    assert store.load() == record
    assert not list(tmp_path.glob(".auth-*.tmp"))


def test_missing_clear_and_corrupt(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "auth.dat")
    assert store.load() is None
    store.clear()  # idempotent
    store.save({"refresh_token": "r", "mc_access_token": "a"})
    store.clear()
    assert store.load() is None
    assert not store.path.exists()

    store.path.write_text("not-json", encoding="ascii")
    with pytest.raises(SecureStoreError):
        store.load()
    store.path.write_text(
        json.dumps(
            {
                "version": 1,
                "protection": "windows-dpapi-current-user",
                "data": "AAAA",
            }
        ),
        encoding="ascii",
    )
    with pytest.raises(SecureStoreError):
        store.load()


def test_tampered_ciphertext_fails_authentication(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "auth.dat")
    store.save({"refresh_token": "r", "mc_access_token": "a"})
    envelope = json.loads(store.path.read_text(encoding="ascii"))
    data = envelope["data"]
    envelope["data"] = ("A" if data[0] != "A" else "B") + data[1:]
    store.path.write_text(json.dumps(envelope), encoding="ascii")
    with pytest.raises(SecureStoreError):
        store.load()
