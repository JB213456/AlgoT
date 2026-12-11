import dataclasses

import pytest

from feature_engineering.config import Settings


def _clear_env(monkeypatch):
    for key in (
        "MARKET_DATA_DB_URL", "MARKET_DATA_DB_API_KEY", "FEATURE_API_KEY", "FEATURE_CACHE_PATH",
        "FEATURE_MAX_SYMBOLS", "FEATURE_MAX_LOOKBACK_DAYS", "FEATURE_MAX_ROWS", "FEATURE_FRESHNESS_DAYS",
    ):
        monkeypatch.delenv(key, raising=False)


def test_defaults_when_nothing_is_set(monkeypatch):
    _clear_env(monkeypatch)
    settings = Settings.from_env()
    assert settings.market_data_url == "http://market-data-db-unified.algot-data.svc.cluster.local:8001"
    assert settings.market_data_api_key == ""
    assert settings.cache_path == "/tmp/algot-features.sqlite3"
    assert settings.max_symbols == 100
    assert settings.max_lookback_days == 900
    assert settings.max_rows == 250000
    assert settings.freshness_days == 5


def test_env_overrides_every_field(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("MARKET_DATA_DB_URL", "http://custom:9001")
    monkeypatch.setenv("MARKET_DATA_DB_API_KEY", "db-key")
    monkeypatch.setenv("FEATURE_API_KEY", "feat-key")
    monkeypatch.setenv("FEATURE_CACHE_PATH", "/data/cache.sqlite3")
    monkeypatch.setenv("FEATURE_MAX_SYMBOLS", "50")
    monkeypatch.setenv("FEATURE_MAX_LOOKBACK_DAYS", "365")
    monkeypatch.setenv("FEATURE_MAX_ROWS", "1000")
    monkeypatch.setenv("FEATURE_FRESHNESS_DAYS", "1")

    settings = Settings.from_env()

    assert settings.market_data_url == "http://custom:9001"
    assert settings.market_data_api_key == "db-key"
    assert settings.feature_api_key == "feat-key"
    assert settings.cache_path == "/data/cache.sqlite3"
    assert settings.max_symbols == 50
    assert settings.max_lookback_days == 365
    assert settings.max_rows == 1000
    assert settings.freshness_days == 1


def test_settings_is_frozen():
    settings = Settings()
    with pytest.raises(dataclasses.FrozenInstanceError):
        settings.max_rows = 1
