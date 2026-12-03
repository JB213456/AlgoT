import asyncio

import pytest
from fastapi import HTTPException

from server.auth import require_api_key


def _check(key):
    return asyncio.run(require_api_key(key))


def test_valid_key_is_accepted(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DB_API_KEYS", "secret-a,secret-b")
    assert _check("secret-a") == "secret-a"
    assert _check("secret-b") == "secret-b"


def test_invalid_key_is_rejected(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DB_API_KEYS", "secret-a")
    with pytest.raises(HTTPException) as exc_info:
        _check("wrong-key")
    assert exc_info.value.status_code == 401


def test_missing_key_is_rejected(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DB_API_KEYS", "secret-a")
    with pytest.raises(HTTPException) as exc_info:
        _check(None)
    assert exc_info.value.status_code == 401


def test_no_configured_keys_rejects_everything(monkeypatch):
    monkeypatch.delenv("MARKET_DATA_DB_API_KEYS", raising=False)
    with pytest.raises(HTTPException):
        _check("anything")


def test_whitespace_and_empty_entries_are_ignored(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_DB_API_KEYS", " secret-a , , secret-b ")
    assert _check("secret-a") == "secret-a"
    with pytest.raises(HTTPException):
        _check("")
