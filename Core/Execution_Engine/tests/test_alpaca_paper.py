"""Read-only validation against a dedicated Alpaca paper account when configured."""
import os
from types import SimpleNamespace

import pytest

from execution_engine.gateways import Alpaca


def test_paper_account_read_only_when_credentials_available():
    key = os.environ.get("ALPACA_TRADING_KEY")
    secret = os.environ.get("ALPACA_TRADING_SECRET")
    if not key or not secret:
        pytest.skip("Alpaca paper credentials are not available")
    broker = Alpaca(SimpleNamespace(paper_url="https://paper-api.alpaca.markets", broker_key=key, broker_secret=secret))
    account = broker.account()
    expected_id = os.environ.get("EXECUTION_ACCOUNT_ID")
    assert account.get("id") and (not expected_id or account["id"] == expected_id)
    assert account.get("status") == "ACTIVE"
    assert isinstance(broker.positions(), list)
    assert isinstance(broker.orders(), list)
