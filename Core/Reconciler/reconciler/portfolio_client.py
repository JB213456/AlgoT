import httpx


class PortfolioClient:
    def __init__(self, settings, client=None):
        self.settings = settings
        self.client = client or httpx.Client(timeout=45)
        self.owned = client is None

    def _headers(self):
        return {"X-API-Key": self.settings.portfolio_api_key}

    def reconcile(self, account_snapshot):
        r = self.client.post(
            self.settings.portfolio_url.rstrip("/") + "/v1/account/reconcile",
            json=account_snapshot, headers=self._headers(),
        )
        r.raise_for_status()
        return r.json()

    def current_state(self):
        """The version Portfolio Manager just assigned, and its stored
        per-symbol strategy tags -- read back rather than guessed, since
        Risk Management requires an exact match to Portfolio Manager's own
        account_version on every proposal it later submits. Returns
        (None, {}) before the very first reconcile this account has ever
        received."""
        r = self.client.get(
            self.settings.portfolio_url.rstrip("/") + "/v1/portfolio", headers=self._headers(),
        )
        if r.status_code == 404:
            return None, {}
        r.raise_for_status()
        state = r.json()["state"]
        strategy_by_symbol = {
            symbol: p["strategy"] for symbol, p in state["positions"].items() if p.get("strategy")
        }
        return state["version"], strategy_by_symbol

    def close(self):
        if self.owned:
            self.client.close()
