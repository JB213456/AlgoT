"""Hands Risk-approved orders to the Execution Engine (POST /v1/orders).

Each order in an approved proposal is submitted once by its idempotency_id,
which is also the client order ID Risk approved. The Execution Engine
returns the existing order for a repeated client ID, so a retry after a lost
response is safe."""

import logging

import httpx

from .store import Store

log = logging.getLogger("portfolio_manager.execution")
MAX_ATTEMPTS = 20


class ExecutionGateway:
    def __init__(self, url, key, style="limit", client=None):
        self.url = url.rstrip("/")
        self.key = key
        self.style = style
        self.client = client or httpx.Client(timeout=15)
        self.owned = client is None

    def submit(self, proposal_id, client_order_id):
        response = self.client.post(
            self.url + "/v1/orders",
            json={"proposal_id": proposal_id, "client_order_id": client_order_id, "style": self.style},
            headers={"X-API-Key": self.key},
        )
        response.raise_for_status()
        return response.json()

    def dispatch_approved(self, store: Store):
        counts = {"accepted": 0, "failed": 0}
        for item in store.unsubmitted_orders(max_attempts=MAX_ATTEMPTS):
            try:
                result = self.submit(item["proposal_id"], item["client_id"])
                store.record_submission(item["client_id"], item["proposal_id"], "accepted", state=result.get("state"))
                counts["accepted"] += 1
            except httpx.HTTPError as exc:
                store.record_submission(item["client_id"], item["proposal_id"], "failed", error=str(exc)[:500])
                log.warning("execution submit failed for %s: %s", item["client_id"], exc)
                counts["failed"] += 1
        return counts

    def close(self):
        if self.owned:
            self.client.close()
