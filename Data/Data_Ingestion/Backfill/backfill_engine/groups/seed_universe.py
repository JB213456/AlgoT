"""One-time seed data for the symbol registry (market_data_db's REFERENCE
dataset). This is NOT read by any backfill group script at runtime -- once
seed_registry.run() has written these rows, the database is the source of
truth and group scripts query it via backfill_engine.registry. Edit this
file only to seed a fresh database or to bulk-add symbols; day-to-day
additions/removals should go through the database directly.
"""
from __future__ import annotations

# Core equities (100, + 40 added for cross-sectional universe widening -
# see MomentumResidual/AdaptiveTrend improvement work) - standard group
EQUITIES: list[str] = [
    "AAPL", "MSFT", "NVDA", "AMD", "AVGO", "ORCL", "CRM", "ADBE", "IBM", "INTC",
    "QCOM", "MU", "AMAT", "LRCX", "KLAC", "TXN", "ADI", "MRVL", "ON", "MCHP",
    "CSCO", "NOW", "PANW", "SNPS", "CDNS",
    "JPM", "BAC", "GS", "MS", "WFC", "C", "BLK", "SCHW", "V", "MA",
    "AXP", "PNC", "USB", "TFC", "COF",
    "UNH", "JNJ", "LLY", "ABBV", "MRK", "PFE", "AMGN", "GILD", "TMO", "ABT",
    "BMY", "CVS", "MDT", "ISRG", "SYK",
    "XOM", "CVX", "COP", "SLB", "EOG", "OXY", "MPC", "VLO", "PSX", "HAL",
    "WMB", "KMI", "OKE", "BKR", "DVN",
    "AMZN", "TSLA", "HD", "LOW", "NKE", "SBUX", "MCD", "BKNG", "F", "GM",
    "TJX", "DG", "YUM", "CMG", "EL",
    "KO", "PEP", "PG", "COST", "WMT", "CL", "MDLZ", "KMB", "GIS", "KHC",
    "CAT", "DE", "HON", "GE", "RTX", "LMT", "BA", "UPS", "FDX", "UNP",
    "MMM", "ITW", "EMR", "NOC", "GD",
    "META", "GOOGL", "NFLX", "DIS", "T", "VZ", "TMUS", "CMCSA", "CHTR", "EA",
    "PARA", "WBD", "OMC", "FOXA", "LYV",
    "LIN", "APD", "FCX", "NEM", "NUE", "NEE", "DUK", "SO", "AMT", "PLD",
    "SHW", "ECL", "D", "EXC", "SRE",
]
BENCHMARK_ETFS: list[str] = ["SPY", "QQQ", "IWM", "DIA"]
SECTOR_ETFS: list[str] = ["XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLC", "XLB", "XLU", "XLRE"]
CROSS_ASSET_ETFS: list[str] = ["GLD", "SLV", "DBC", "USO", "TLT", "IEF", "SHY", "BIL", "EFA", "EEM"]
CRYPTO: list[str] = ["BTC/USD", "ETH/USD"]
INDICATORS: list[str] = ["UUP", "HYG", "LQD", "SMH", "WTI"]

# symbol -> asset_class, for the standard group
STANDARD_ASSET_CLASS: dict[str, str] = {
    **{s: "equity" for s in EQUITIES},
    **{s: "etf" for s in BENCHMARK_ETFS + SECTOR_ETFS + CROSS_ASSET_ETFS + INDICATORS},
    **{s: "crypto" for s in CRYPTO},
}

# GICS-style sector per equity, keyed by symbol directly (not by position --
# EQUITIES' line groupings above aren't all single-sector, e.g. the last
# block mixes Materials/Utilities/Real Estate). Feeds Portfolio Manager's
# sector-concentration limit (max_sector_weight) via reference_sync. Sector
# ETFs get their tracked sector too; everything else (broad index/cross-
# asset funds, crypto, FX/commodity/yield symbols from the other seed
# groups) has no single sector and is left unmapped -- reference_sync skips
# those.
STANDARD_SECTOR: dict[str, str] = {
    **{s: "Technology" for s in (
        "AAPL", "MSFT", "NVDA", "AMD", "AVGO", "ORCL", "CRM", "ADBE", "IBM", "INTC",
        "QCOM", "MU", "AMAT", "LRCX", "KLAC", "TXN", "ADI", "MRVL", "ON", "MCHP",
        "CSCO", "NOW", "PANW", "SNPS", "CDNS",
    )},
    **{s: "Financials" for s in (
        "JPM", "BAC", "GS", "MS", "WFC", "C", "BLK", "SCHW", "V", "MA",
        "AXP", "PNC", "USB", "TFC", "COF",
    )},
    **{s: "Healthcare" for s in (
        "UNH", "JNJ", "LLY", "ABBV", "MRK", "PFE", "AMGN", "GILD", "TMO", "ABT",
        "BMY", "CVS", "MDT", "ISRG", "SYK",
    )},
    **{s: "Energy" for s in (
        "XOM", "CVX", "COP", "SLB", "EOG", "OXY", "MPC", "VLO", "PSX", "HAL",
        "WMB", "KMI", "OKE", "BKR", "DVN",
    )},
    **{s: "Consumer Discretionary" for s in (
        "AMZN", "TSLA", "HD", "LOW", "NKE", "SBUX", "MCD", "BKNG", "F", "GM",
        "TJX", "DG", "YUM", "CMG", "EL",
    )},
    **{s: "Consumer Staples" for s in (
        "KO", "PEP", "PG", "COST", "WMT", "CL", "MDLZ", "KMB", "GIS", "KHC",
    )},
    **{s: "Industrials" for s in (
        "CAT", "DE", "HON", "GE", "RTX", "LMT", "BA", "UPS", "FDX", "UNP",
        "MMM", "ITW", "EMR", "NOC", "GD",
    )},
    **{s: "Communication Services" for s in (
        "META", "GOOGL", "NFLX", "DIS", "T", "VZ", "TMUS", "CMCSA", "CHTR", "EA",
        "PARA", "WBD", "OMC", "FOXA", "LYV",
    )},
    **{s: "Materials" for s in ("LIN", "APD", "FCX", "NEM", "NUE", "SHW", "ECL")},
    **{s: "Utilities" for s in ("NEE", "DUK", "SO", "D", "EXC", "SRE")},
    **{s: "Real Estate" for s in ("AMT", "PLD")},
    "XLK": "Technology", "XLF": "Financials", "XLE": "Energy", "XLV": "Healthcare",
    "XLI": "Industrials", "XLY": "Consumer Discretionary", "XLP": "Consumer Staples",
    "XLC": "Communication Services", "XLB": "Materials", "XLU": "Utilities",
    "XLRE": "Real Estate",
}

# lse_spot group: symbol -> (lse_code, lse_market, asset_class)
# LSE-only; Alpaca/LSE's standard equity-bar path can't serve these (a full
# backfill run confirmed these are the only symbols with zero coverage from
# both providers under the standard path).
LSE_SPOT_SEED: dict[str, tuple[str, str, str]] = {
    "EUR/USD": ("EUR_USD", "forex", "forex"),
    "USD/JPY": ("USD_JPY", "forex", "forex"),
    "XAU/USD": ("XAU/USD", "commodities", "commodity"),
    "VIX": ("VIX", "indices", "index"),
}

# lse_yield group: symbol -> LSE provider series code. Stored as macro
# percent observations, not OHLCV bars.
LSE_YIELD_SEED: dict[str, str] = {
    "US02Y": "US2Y",
    "US10Y": "US10Y",
    "US30Y": "US30Y",
}
