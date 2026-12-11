"""Alpaca paper trade update stream with bounded reconnect backoff."""
import json
import logging
import threading
from websockets.sync.client import connect

log = logging.getLogger(__name__)


def run_stream(settings, service, stop: threading.Event):
    delay = 1
    while not stop.is_set():
        try:
            with connect("wss://paper-api.alpaca.markets/stream", open_timeout=5, close_timeout=5, proxy=None) as socket:
                socket.send(json.dumps({"action": "authenticate", "data": {"key_id": settings.broker_key, "secret_key": settings.broker_secret}}))
                auth = json.loads(socket.recv(timeout=5))
                if auth.get("data", {}).get("status") != "authorized":
                    raise RuntimeError("broker stream authentication failed")
                socket.send(json.dumps({"action": "listen", "data": {"streams": ["trade_updates"]}}))
                delay = 1
                service.reconcile()
                while not stop.is_set():
                    try:
                        event = json.loads(socket.recv(timeout=2))
                    except TimeoutError:
                        continue
                    if event.get("stream") == "trade_updates":
                        service.trade_update(event["data"])
        except Exception as exc:
            log.warning("broker_stream_disconnected: %s", type(exc).__name__)
            service.suspend("broker stream disconnected")
            stop.wait(delay)
            delay = min(delay * 2, 30)
