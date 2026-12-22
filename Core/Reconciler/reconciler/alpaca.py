"""Read-only Alpaca client: the reconciler only observes broker state."""

import httpx

DATA_URL = "https://data.alpaca.markets"


class Alpaca:
    def __init__(self, settings, client=None):
        self.settings = settings
        self.client = client or httpx.Client(timeout=45)
        self.owned = client is None

    def _get(self, path, params=None, base=None):
        r = self.client.get(
            (base or self.settings.alpaca_url).rstrip("/") + path,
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

    def nbbo_spreads(self, symbols):
        """Spread fraction per symbol from the free plan's 15-minute-delayed
        SIP NBBO. The DB's quotes table is IEX-only, and IEX's own book is
        often one-sided or stale: it gave 4-11% "spreads" on names whose
        NBBO is ~1 bp, so Risk's MAX_SPREAD rejected nearly every basket
        (2026-12-21). One request per cycle; symbols without a two-sided
        quote are left out (callers fall back to the IEX figure)."""
        if not symbols:
            return {}
        quotes = self._get("/v2/stocks/quotes/latest", {"symbols": ",".join(symbols), "feed": "delayed_sip"},
                           base=DATA_URL).get("quotes") or {}
        out = {}
        for symbol, q in quotes.items():
            bid, ask = float(q.get("bp") or 0), float(q.get("ap") or 0)
            if 0 < bid <= ask:
                out[symbol] = (ask - bid) / ((ask + bid) / 2)
        return out

    def close(self):
        if self.owned:
            self.client.close()
