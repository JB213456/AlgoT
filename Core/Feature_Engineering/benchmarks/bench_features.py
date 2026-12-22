"""Bounded synthetic CPU/memory benchmark; run with Python from the service root."""
from datetime import datetime, timezone
from pathlib import Path
import resource
import sys
import time
import tracemalloc

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from conftest import FakeReader, market_rows  # noqa: E402
from feature_engineering.engine import FeatureEngine, FeatureRequest  # noqa: E402
import pandas as pd  # noqa: E402


def main():
    bars = market_rows.__wrapped__()
    stock = bars[bars["symbol"] == "ABC"]
    market = bars[bars["symbol"] == "SPY"]
    for count, time_budget, memory_budget in ((1, 5, 100_000_000), (100, 30, 250_000_000)):
        symbols = tuple(f"S{i:03d}" for i in range(count))
        frames = [market] + [stock.assign(symbol=symbol) for symbol in symbols]
        ref = pd.DataFrame([{"symbol": symbol, "timestamp": pd.Timestamp("2024-01-01", tz="UTC"),
                             "active": True, "ingested_at": pd.Timestamp("2026-01-01", tz="UTC")}
                            for symbol in symbols])
        reader = FakeReader({"bars": pd.concat(frames, ignore_index=True), "reference": ref})
        request = FeatureRequest(symbols, datetime(2026, 1, 17, tzinfo=timezone.utc),
                                 datetime(2026, 1, 20, tzinfo=timezone.utc))
        tracemalloc.start()
        start = time.perf_counter()
        FeatureEngine(reader).compute(request)
        seconds = time.perf_counter() - start
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        peak_rss_bytes = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024  # Linux KiB
        print(f"symbols={count} feature_compute_seconds={seconds:.4f} peak_python_bytes={peak} peak_rss_bytes={peak_rss_bytes}")
        if seconds > time_budget or peak > memory_budget or peak_rss_bytes > 500_000_000:
            raise SystemExit("benchmark budget exceeded")


if __name__ == "__main__":
    main()
