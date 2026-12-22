import pytest

from backfill_engine.providers.base import DatasetUnavailable, Provider


def test_dataset_unavailable_is_a_runtime_error():
    assert issubclass(DatasetUnavailable, RuntimeError)


def test_default_provider_name_is_base():
    assert Provider.name == "base"


@pytest.mark.asyncio
async def test_unimplemented_methods_raise_not_implemented_error():
    """engine.py relies on every unimplemented fetch_* raising exactly
    NotImplementedError (e.g. backfill_option_chain's `except (DatasetUnavailable,
    NotImplementedError)`) -- a provider subclass that forgets to override one
    must fail this way, not with a generic AttributeError or TypeError.
    """
    provider = Provider()
    with pytest.raises(NotImplementedError):
        await provider.close()
    with pytest.raises(NotImplementedError):
        await provider.discover("AAPL")
    with pytest.raises(NotImplementedError):
        provider.fetch_bars("AAPL", "1Day", "2024-01-01", "2024-01-02")
    with pytest.raises(NotImplementedError):
        provider.fetch_trades("AAPL", "2024-01-01", "2024-01-02")
    with pytest.raises(NotImplementedError):
        provider.fetch_quotes("AAPL", "2024-01-01", "2024-01-02")
    with pytest.raises(NotImplementedError):
        provider.fetch_option_chain("AAPL")
    with pytest.raises(NotImplementedError):
        provider.fetch_option_bars("AAPL240101C00100000", "1Day", "2024-01-01", "2024-01-02")
    with pytest.raises(NotImplementedError):
        provider.fetch_fundamentals("AAPL")
    with pytest.raises(NotImplementedError):
        provider.fetch_corporate_actions("AAPL", "2024-01-01", "2024-01-02")
