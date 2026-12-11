from reconciler.app import run_cycle
from reconciler.service import State

ACCOUNT = {"cash": "1000.0", "equity": "2000.0", "last_equity": "1950.0"}
POSITIONS = [{"symbol": "AAPL", "qty": "2", "side": "long", "avg_entry_price": "100.0", "current_price": "110.0"}]


class FakeAlpaca:
    def account(self):
        return ACCOUNT

    def positions(self):
        return POSITIONS

    def open_orders(self):
        return [{"id": "order-1"}]


class FakeMarket:
    def reference(self, symbols):
        return {s: "equity" for s in symbols}

    def returns_and_prices(self, symbols, as_of):
        return {s: {"price": 110.0, "returns": [0.001] * 61} for s in symbols}

    def beta_and_volume(self, symbols, as_of):
        return {s: {"beta": 1.1, "volume": 1_000_000.0} for s in symbols}

    def spread_fraction(self, symbol, as_of):
        return 0.001


class FakePortfolio:
    def __init__(self):
        self.calls = []
        self.version = 0

    def current_state(self):
        return (self.version or None), {"AAPL": "QualityCompound"} if self.version else {}

    def reconcile(self, snapshot):
        self.calls.append(snapshot)
        self.version += 1


class FakeRisk:
    def __init__(self):
        self.states = []
        self.heartbeats = []

    def put_state(self, snapshot):
        self.states.append(snapshot)

    def heartbeat(self, service):
        self.heartbeats.append(service)


def test_run_cycle_reconciles_before_reading_version_and_posts_state_and_both_heartbeats():
    alpaca, market, portfolio, risk = FakeAlpaca(), FakeMarket(), FakePortfolio(), FakeRisk()
    state = State()
    run_cycle(alpaca, market, portfolio, risk, state)

    assert len(portfolio.calls) == 1
    assert len(risk.states) == 1
    # the version used in the risk snapshot must be the one Portfolio
    # Manager assigned on THIS reconcile, not a value guessed beforehand
    assert risk.states[0]["portfolio_account_version"] == 1
    assert sorted(risk.heartbeats) == ["broker-reconciler", "market-data-db"]


def test_run_cycle_second_call_preserves_strategy_tag_round_trip():
    alpaca, market, portfolio, risk = FakeAlpaca(), FakeMarket(), FakePortfolio(), FakeRisk()
    state = State()
    run_cycle(alpaca, market, portfolio, risk, state)
    run_cycle(alpaca, market, portfolio, risk, state)

    second_reconcile = portfolio.calls[1]
    assert second_reconcile["positions"][0]["strategy"] == "QualityCompound"
    assert risk.states[1]["portfolio_account_version"] == 2
