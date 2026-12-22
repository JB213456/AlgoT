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

    def nbbo_spreads(self, symbols):
        return {}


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


class FakeAggregator:
    def opportunity_symbols(self):
        return ["MSFT", "GOOGL"]


def test_run_cycle_builds_instruments_for_opportunity_symbols_without_a_position():
    # Without this, Risk Management can never approve a symbol's first
    # buy -- instruments only ever covered symbols the broker already
    # reports a position in (observed live, 2026-12-15).
    alpaca, market, portfolio, risk = FakeAlpaca(), FakeMarket(), FakePortfolio(), FakeRisk()
    state = State()
    run_cycle(alpaca, market, portfolio, risk, state, aggregator=FakeAggregator())

    symbols = {i["symbol"] for i in risk.states[0]["instruments"]}
    assert symbols == {"AAPL", "MSFT", "GOOGL"}


def test_run_cycle_drops_only_the_broken_opportunity_symbol_not_all_of_them():
    # One opportunity symbol with no cached market data must not take
    # down an otherwise-healthy cycle for symbols already held, nor drop
    # every OTHER opportunity symbol's instrument data along with it
    # (observed live, 2026-12-15: NOW's missing beta/volume features broke
    # readiness entirely, even for AAPL's own existing position, and the
    # first fix attempt dropped every opportunity symbol, not just NOW).
    from reconciler.market import InsufficientData

    class PartiallyBrokenMarket(FakeMarket):
        def beta_and_volume(self, symbols, as_of):
            if "MSFT" in symbols:
                raise InsufficientData("missing point-in-time features: MSFT")
            return super().beta_and_volume(symbols, as_of)

    alpaca, portfolio, risk = FakeAlpaca(), FakePortfolio(), FakeRisk()
    state = State()
    run_cycle(alpaca, PartiallyBrokenMarket(), portfolio, risk, state, aggregator=FakeAggregator())

    assert {i["symbol"] for i in risk.states[0]["instruments"]} == {"AAPL", "GOOGL"}


def test_run_cycle_tolerates_aggregator_lookup_failure():
    import httpx

    class FailingAggregator:
        def opportunity_symbols(self):
            raise httpx.HTTPError("boom")

    alpaca, market, portfolio, risk = FakeAlpaca(), FakeMarket(), FakePortfolio(), FakeRisk()
    state = State()
    run_cycle(alpaca, market, portfolio, risk, state, aggregator=FailingAggregator())

    assert {i["symbol"] for i in risk.states[0]["instruments"]} == {"AAPL"}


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


def test_run_cycle_prefers_the_sip_nbbo_spread_and_falls_back_to_iex():
    import httpx

    class NbboAlpaca(FakeAlpaca):
        def nbbo_spreads(self, symbols):
            return {"AAPL": 0.0001}

    risk = FakeRisk()
    run_cycle(NbboAlpaca(), FakeMarket(), FakePortfolio(), risk, State(), aggregator=FakeAggregator())
    spreads = {i["symbol"]: i["spread_fraction"] for i in risk.states[0]["instruments"]}
    assert spreads == {"AAPL": 0.0001, "MSFT": 0.001, "GOOGL": 0.001}

    class DownAlpaca(FakeAlpaca):
        def nbbo_spreads(self, symbols):
            raise httpx.HTTPError("data API down")

    risk = FakeRisk()
    run_cycle(DownAlpaca(), FakeMarket(), FakePortfolio(), risk, State())
    assert risk.states[0]["instruments"][0]["spread_fraction"] == 0.001


def test_nbbo_spreads_reads_delayed_sip_and_skips_one_sided_quotes():
    import httpx
    from types import SimpleNamespace
    from reconciler.alpaca import Alpaca

    seen = []

    def handler(request):
        seen.append(request.url)
        return httpx.Response(200, json={"quotes": {"AAPL": {"bp": 99.99, "ap": 100.01}, "XYZ": {"bp": 0, "ap": 5.0}}})

    settings = SimpleNamespace(alpaca_url="https://paper-api.example", alpaca_key="k", alpaca_secret="s")
    alpaca = Alpaca(settings, client=httpx.Client(transport=httpx.MockTransport(handler)))
    spreads = alpaca.nbbo_spreads(["AAPL", "XYZ"])
    assert list(spreads) == ["AAPL"] and abs(spreads["AAPL"] - 0.0002) < 1e-9
    assert seen[0].host == "data.alpaca.markets" and seen[0].params["feed"] == "delayed_sip"
    assert alpaca.nbbo_spreads([]) == {}
