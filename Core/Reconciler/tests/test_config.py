import pytest
from reconciler.config import Settings


def full_env(monkeypatch, **overrides):
    values = {
        "ALPACA_TRADING_KEY": "k", "ALPACA_TRADING_SECRET": "s",
        "PORTFOLIO_URL": "http://p", "PORTFOLIO_API_KEY": "pk",
        "MARKET_DATA_URL": "http://m", "MARKET_DATA_API_KEY": "mk",
        "FEATURE_URL": "http://f", "FEATURE_API_KEY": "fk",
        "RISK_URL": "http://r", "RISK_RECONCILER_KEY": "rk",
    }
    values.update(overrides)
    for k, v in values.items():
        monkeypatch.setenv(k, v)


def test_from_env_loads_required_fields(monkeypatch):
    full_env(monkeypatch)
    settings = Settings.from_env()
    settings.validate()
    assert settings.alpaca_key == "k"
    assert settings.risk_api_key == "rk"
    assert settings.poll_seconds == 60


def test_missing_field_rejected(monkeypatch):
    full_env(monkeypatch)
    monkeypatch.delenv("RISK_URL")
    with pytest.raises(ValueError, match="required"):
        Settings.from_env().validate()


def test_poll_seconds_floor_enforced(monkeypatch):
    full_env(monkeypatch, RECONCILER_POLL_SECONDS="5")
    with pytest.raises(ValueError, match="poll_seconds"):
        Settings.from_env().validate()


def test_min_history_floor_enforced(monkeypatch):
    full_env(monkeypatch, RECONCILER_MIN_HISTORY="10")
    with pytest.raises(ValueError, match="61-day"):
        Settings.from_env().validate()
