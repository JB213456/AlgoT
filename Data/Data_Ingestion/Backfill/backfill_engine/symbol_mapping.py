"""Canonical <-> provider-specific symbol mapping.

The CLI accepts one canonical symbol (e.g. "AAPL", "BTC/USD"). Each provider
has its own conventions:

- Alpaca: equities as-is ("AAPL"); crypto as "BASE/QUOTE" ("BTC/USD").
- LSE (London Strategic Edge): equities are case-insensitive, used as-is;
  crypto pairs are concatenated against a quote currency, Tether-quoted by
  convention ("BTCUSDT" rather than "BTC/USD").
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SymbolKind:
    is_crypto: bool
    base: str
    quote: str = ""


def classify(symbol: str) -> SymbolKind:
    symbol = symbol.strip().upper()
    if "/" in symbol:
        base, _, quote = symbol.partition("/")
        return SymbolKind(is_crypto=True, base=base, quote=quote)
    return SymbolKind(is_crypto=False, base=symbol)


def to_alpaca_symbol(symbol: str) -> str:
    kind = classify(symbol)
    if kind.is_crypto:
        return f"{kind.base}/{kind.quote}"
    return kind.base


# LSE crypto pairs are quoted against USDT unless the caller already supplied
# an explicit, non-USD quote currency (e.g. "ETH/BTC").
_LSE_CRYPTO_QUOTE_FALLBACK = {"USD": "USDT"}

# These canonical symbols are not crypto or US equities in the LSE catalogue.
# Keep the market and provider spelling together so both the request and the
# resulting feed label identify the same instrument.
_LSE_SPECIAL: dict[str, tuple[str, str]] = {
    "EUR/USD": ("forex", "EUR_USD"),
    "USD/JPY": ("forex", "USD_JPY"),
    "XAU/USD": ("commodities", "XAU/USD"),
    "VIX": ("indices", "VIX"),
}


def lse_market(symbol: str) -> str:
    symbol = symbol.strip().upper()
    if symbol in _LSE_SPECIAL:
        return _LSE_SPECIAL[symbol][0]
    return "crypto" if classify(symbol).is_crypto else "us_stocks"


def to_lse_symbol(symbol: str) -> str:
    symbol = symbol.strip().upper()
    if symbol in _LSE_SPECIAL:
        return _LSE_SPECIAL[symbol][1]
    kind = classify(symbol)
    if kind.is_crypto:
        quote = _LSE_CRYPTO_QUOTE_FALLBACK.get(kind.quote, kind.quote)
        return f"{kind.base}{quote}"
    return kind.base
