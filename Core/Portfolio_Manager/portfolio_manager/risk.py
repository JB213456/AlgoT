"""Only network route for trade proposals: independent Risk Management."""

import httpx
from pydantic import BaseModel, Field
from typing import Literal
from .store import Store


class RiskDecision(BaseModel):
    contract_version: Literal["1"]
    proposal_id: str
    decision_id: str = Field(min_length=1)
    status: Literal["approved", "rejected", "pending"]
    reasons: list[str] = Field(default_factory=list)


class RiskGateway:
    def __init__(self, url, key, client=None):
        self.url = url.rstrip("/")
        self.key = key
        self.client = client or httpx.Client(timeout=10)
        self.owned = client is None

    def submit(self, proposal):
        payload = proposal["payload"]
        response = self.client.post(
            self.url + "/v1/proposals",
            json=payload,
            headers={"X-API-Key": self.key, "Idempotency-Key": proposal["proposal_id"]},
        )
        response.raise_for_status()
        decision = RiskDecision.model_validate(response.json())
        if decision.proposal_id != proposal["proposal_id"]:
            raise ValueError("risk decision references a different proposal")
        return decision

    def dispatch_pending(self, store: Store):
        store.expire_proposals()
        counts = {"approved": 0, "rejected": 0, "pending": 0, "failed": 0}
        for proposal in store.pending():
            try:
                decision = self.submit(proposal)
                status = (
                    "pending_risk" if decision.status == "pending" else decision.status
                )
                store.record_risk(
                    proposal["proposal_id"],
                    status,
                    risk_response=decision.model_dump(mode="json"),
                )
                counts[decision.status] += 1
            except (httpx.HTTPError, ValueError) as exc:
                store.record_risk(
                    proposal["proposal_id"], "pending_risk", error=str(exc)
                )
                counts["failed"] += 1
        return counts

    def close(self):
        if self.owned:
            self.client.close()
