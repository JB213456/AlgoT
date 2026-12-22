import httpx


class AggregatorClient:
    """Read-only: the symbols Signal Aggregator currently has an
    opportunity for, so run_cycle can build instrument data for them too,
    not only symbols the broker already reports a position in."""

    def __init__(self, settings, client=None):
        self.settings = settings
        self.client = client or httpx.Client(timeout=45)
        self.owned = client is None

    def opportunity_symbols(self) -> list[str]:
        r = self.client.get(
            self.settings.aggregator_url.rstrip("/") + "/v1/opportunities",
            headers={"X-API-Key": self.settings.aggregator_api_key},
        )
        r.raise_for_status()
        return sorted({o["symbol"] for o in r.json()["opportunities"]})

    def close(self):
        if self.owned:
            self.client.close()
