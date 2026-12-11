import httpx


class RiskClient:
    def __init__(self, settings, client=None):
        self.settings = settings
        self.client = client or httpx.Client(timeout=45)
        self.owned = client is None

    def _headers(self):
        return {"X-API-Key": self.settings.risk_api_key}

    def put_state(self, snapshot):
        r = self.client.put(
            self.settings.risk_url.rstrip("/") + "/v1/state", json=snapshot, headers=self._headers(),
        )
        r.raise_for_status()
        return r.json()

    def heartbeat(self, service):
        r = self.client.post(
            self.settings.risk_url.rstrip("/") + "/v1/heartbeat", json={"service": service}, headers=self._headers(),
        )
        r.raise_for_status()
        return r.json()

    def close(self):
        if self.owned:
            self.client.close()
