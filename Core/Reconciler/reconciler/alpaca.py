"""Read-only Alpaca client: the reconciler only observes broker state."""

import httpx


class Alpaca:
    def __init__(self, settings, client=None):
        self.settings = settings
        self.client = client or httpx.Client(timeout=45)
        self.owned = client is None

    def _get(self, path, params=None):
        r = self.client.get(
            self.settings.alpaca_url.rstrip("/") + path,
            params=params,
            headers={
                "APCA-API-KEY-ID": self.settings.alpaca_key,
                "APCA-API-SECRET-KEY": self.settings.alpaca_secret,
            },
        )
        r.raise_for_status()
        return r.json()

    def account(self):
        return self._get("/v2/account")

    def positions(self):
        return self._get("/v2/positions")

    def open_orders(self):
        return self._get("/v2/orders", params={"status": "open", "limit": 500})

    def close(self):
        if self.owned:
            self.client.close()
