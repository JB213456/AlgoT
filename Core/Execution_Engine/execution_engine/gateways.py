"""Thin Alpaca and Risk adapters; HTTP POST is never retried automatically."""
import httpx
import time


class GatewayError(RuntimeError):
    pass


class Alpaca:
    def __init__(self, settings, transport=None):
        if settings.paper_url.rstrip("/") != "https://paper-api.alpaca.markets":
            raise ValueError("only Alpaca paper trading is supported")
        self.client = httpx.Client(base_url=settings.paper_url, headers={"APCA-API-KEY-ID": settings.broker_key, "APCA-API-SECRET-KEY": settings.broker_secret}, timeout=5, transport=transport, trust_env=False)

    def call(self, method, path, **kwargs):
        response = self.client.request(method, path, **kwargs)
        if response.status_code == 429:
            if method == "GET":
                try:
                    retry_after = float(response.headers.get("Retry-After", "0.25"))
                except ValueError:
                    retry_after = 0.25
                if 0 <= retry_after <= 5:
                    time.sleep(retry_after)
                    response = self.client.request(method, path, **kwargs)
            if response.status_code == 429:
                raise GatewayError("broker rate limit")
        response.raise_for_status()
        return response.json() if response.content else {}

    def account(self): return self.call("GET", "/v2/account")
    def positions(self): return self.call("GET", "/v2/positions")
    def asset(self, symbol): return self.call("GET", f"/v2/assets/{symbol}")
    def orders(self): return self.call("GET", "/v2/orders", params={"status": "all", "limit": 500, "direction": "desc"})
    def fills(self, broker_id):
        result, token = [], None
        while True:
            params = {"order_id": broker_id, "page_size": 100, "direction": "asc", "activity_types": "FILL"}
            if token:
                params["page_token"] = token
            page = self.call("GET", "/v2/account/activities", params=params)
            result.extend(page)
            if len(page) < 100:
                return result
            token = page[-1]["id"]
            if len(result) > 10000:
                raise GatewayError("fill history exceeds reconciliation limit")
    def order(self, client_id):
        try:
            return self.call("GET", "/v2/orders:by_client_order_id", params={"client_order_id": client_id})
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            raise

    def submit(self, body): return self.call("POST", "/v2/orders", json=body)
    def cancel(self, broker_id):
        if not isinstance(broker_id, str) or not broker_id or len(broker_id) > 64 or not broker_id.isascii() or not all(c.isalnum() or c in "-_" for c in broker_id):
            raise ValueError("invalid broker order ID")
        return self.call("DELETE", f"/v2/orders/{broker_id}")


class Risk:
    def __init__(self, settings, transport=None):
        self.client = httpx.Client(base_url=settings.risk_url, headers={"X-API-Key": settings.risk_key}, timeout=5, transport=transport, trust_env=False)

    def call(self, method, path, **kwargs):
        response = self.client.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json()

    def approval(self, proposal_id): return self.call("GET", f"/v1/approvals/{proposal_id}")
    def consume(self, approval_id, token, order):
        return self.call("POST", "/v1/approvals/consume", json={"approval_id": approval_id, "token": token, "order_id": order[0], "exact_order": order})
    def report(self, fill): return self.call("POST", "/v1/executions", json=fill)
    def fill_status(self, fill_id):
        try:
            return self.call("GET", f"/v1/executions/{fill_id}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            raise
    def cancel_requests(self): return self.call("GET", "/v1/emergency/cancel-requests")["requests"]
    def cancel_ack(self, request_id): return self.call("POST", "/v1/emergency/cancel-ack", json={"request_id": request_id})


class MarketData:
    def __init__(self, settings, transport=None):
        if settings.market_data_url.rstrip("/") != "http://market-data-db-unified.algot-data.svc:8001" or len(settings.market_data_key) < 32:
            raise ValueError("unified market database and dedicated key required")
        self.client = httpx.Client(base_url=settings.market_data_url, headers={"X-API-Key": settings.market_data_key}, timeout=3, transport=transport, trust_env=False)

    def quote(self, symbol):
        response = self.client.get(f"/v1/datasets/quotes/latest/{symbol}")
        response.raise_for_status()
        return response.json()["row"]
