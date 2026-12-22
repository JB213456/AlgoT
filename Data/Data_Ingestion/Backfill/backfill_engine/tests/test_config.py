from backfill_engine.config import DEFAULT_DB_PATH, Settings

# A real .env file exists elsewhere in this checkout with real provider
# credentials; Settings.from_env(env_file=None) would otherwise have
# python-dotenv search upward from the cwd and load it. Every call below
# passes a guaranteed-nonexistent path instead, which load_dotenv treats as
# "nothing to load" rather than falling back to its own upward search --
# that's what actually isolates these tests from real secrets, not _clear_env
# alone (that only clears what's already in os.environ).
_NO_ENV_FILE = "/nonexistent/path/.env"


def _clear_env(monkeypatch):
    for key in (
        "ALPACA_API_KEY", "ALPACA_SECRET_KEY", "LSE_API_KEY", "SEC_EDGAR_ENABLED",
        "SEC_EDGAR_USER_AGENT", "SEC_EDGAR_CACHE_DIR", "SEC_EDGAR_TICKER_CACHE_TTL_SECONDS",
        "BACKFILL_DB_PATH", "ALPACA_REST_RATE_LIMIT_PER_MINUTE", "LSE_RATE_LIMIT_PER_MINUTE",
        "LSE_MAX_ROWS_PER_DAY", "LSE_MAX_BYTES_PER_WEEK", "LSE_MAX_ROWS_PER_EXPORT",
        "LSE_MAX_CONCURRENT_DOWNLOADS", "ALPACA_MAX_CONCURRENT_REQUESTS", "BACKFILL_MAX_RETRIES",
        "BACKFILL_RETRY_BASE_DELAY_SECONDS", "LOG_LEVEL",
    ):
        monkeypatch.delenv(key, raising=False)


def test_defaults_when_nothing_is_set(monkeypatch):
    _clear_env(monkeypatch)
    settings = Settings.from_env(env_file=_NO_ENV_FILE)
    assert settings.alpaca_api_key == ""
    assert settings.db_path == DEFAULT_DB_PATH
    assert settings.alpaca_rate_limit_per_minute == 200
    assert settings.lse_rate_limit_per_minute == 60
    assert settings.sec_edgar_enabled is False
    assert settings.log_level == "INFO"
    assert not settings.alpaca_configured
    assert not settings.lse_configured


def test_alpaca_configured_requires_both_key_and_secret(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("ALPACA_API_KEY", "key")
    assert not Settings.from_env(env_file=_NO_ENV_FILE).alpaca_configured
    monkeypatch.setenv("ALPACA_SECRET_KEY", "secret")
    assert Settings.from_env(env_file=_NO_ENV_FILE).alpaca_configured


def test_lse_configured_requires_only_the_key(monkeypatch):
    _clear_env(monkeypatch)
    assert not Settings.from_env(env_file=_NO_ENV_FILE).lse_configured
    monkeypatch.setenv("LSE_API_KEY", "key")
    assert Settings.from_env(env_file=_NO_ENV_FILE).lse_configured


def test_sec_edgar_enabled_accepts_common_truthy_spellings(monkeypatch):
    _clear_env(monkeypatch)
    for value in ("1", "true", "True", "yes", "YES"):
        monkeypatch.setenv("SEC_EDGAR_ENABLED", value)
        assert Settings.from_env(env_file=_NO_ENV_FILE).sec_edgar_enabled is True
    monkeypatch.setenv("SEC_EDGAR_ENABLED", "0")
    assert Settings.from_env(env_file=_NO_ENV_FILE).sec_edgar_enabled is False
    monkeypatch.setenv("SEC_EDGAR_ENABLED", "nope")
    assert Settings.from_env(env_file=_NO_ENV_FILE).sec_edgar_enabled is False


def test_values_are_stripped_and_type_coerced(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("ALPACA_API_KEY", "  key  ")
    monkeypatch.setenv("ALPACA_REST_RATE_LIMIT_PER_MINUTE", "350")
    monkeypatch.setenv("BACKFILL_RETRY_BASE_DELAY_SECONDS", "2.5")
    monkeypatch.setenv("LOG_LEVEL", "debug")
    settings = Settings.from_env(env_file=_NO_ENV_FILE)
    assert settings.alpaca_api_key == "key"
    assert settings.alpaca_rate_limit_per_minute == 350
    assert settings.retry_base_delay_seconds == 2.5
    assert settings.log_level == "DEBUG"


def test_backfill_db_path_overrides_default(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("BACKFILL_DB_PATH", "/tmp/custom/path.sqlite3")
    assert Settings.from_env(env_file=_NO_ENV_FILE).db_path == "/tmp/custom/path.sqlite3"


def test_env_file_is_loaded_without_overriding_existing_env(monkeypatch, tmp_path):
    _clear_env(monkeypatch)
    monkeypatch.setenv("ALPACA_API_KEY", "from-real-env")
    env_file = tmp_path / ".env"
    env_file.write_text("ALPACA_API_KEY=from-dotenv\nLSE_API_KEY=from-dotenv-lse\n")
    settings = Settings.from_env(env_file=str(env_file))
    # Real environment wins over the .env file (override=False).
    assert settings.alpaca_api_key == "from-real-env"
    # But a variable only present in the .env file is still picked up.
    assert settings.lse_api_key == "from-dotenv-lse"
