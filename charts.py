"""Chart provider templates, URL validation, and safe browser opening for stock tickers."""
from __future__ import annotations

import logging
import re
import urllib.parse
import webbrowser
from typing import Optional

log = logging.getLogger("saw.charts")

DEFAULT_CHART_PROVIDER = "tradingview"
CHART_PROVIDER_ORDER = ("tradingview", "yahoo", "finviz", "google", "custom")
CHART_PROVIDERS = {
    "tradingview": ("TradingView", "https://www.tradingview.com/chart/?symbol={SYMBOL}"),
    "yahoo": ("Yahoo Finance", "https://finance.yahoo.com/quote/{SYMBOL}/chart"),
    "finviz": ("Finviz", "https://finviz.com/quote.ashx?t={SYMBOL}"),
    "google": ("Google Finance", "https://www.google.com/finance/?q={SYMBOL}"),
    "custom": ("Custom URL", ""),
}

_SYMBOL_RE = re.compile(r"^[A-Za-z0-9.\-^=]{1,16}$")
_BLOCKED_SYMBOLS = frozenset({"FEED", "KEY", "TEST", "ALERTS"})


def clean_chart_symbol(symbol: str) -> str:
    """Normalize and validate a stock ticker symbol for chart URL formatting."""
    sym = str(symbol or "").strip().upper()
    if not sym or sym in _BLOCKED_SYMBOLS or not _SYMBOL_RE.match(sym):
        return ""
    return sym


def validate_custom_chart_url(template: str) -> str:
    """Validate and normalize a user-supplied custom chart URL template."""
    raw = str(template or "").strip()
    if not raw:
        raise ValueError("Custom URL cannot be empty.")
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise ValueError("Custom URL cannot contain whitespace or control characters.")
    normalized = re.sub(r"\{symbol\}", "{SYMBOL}", raw, flags=re.IGNORECASE)
    if "{SYMBOL}" not in normalized:
        raise ValueError("Custom URL must include {SYMBOL} placeholder.")
    parsed = urllib.parse.urlparse(normalized.replace("{SYMBOL}", "AAPL"))
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("Custom URL must start with http:// or https:// and include a host.")
    return normalized


def build_chart_url(
    symbol: str,
    provider: str = DEFAULT_CHART_PROVIDER,
    custom_url: str = "",
    *,
    fallback: bool = True,
) -> Optional[str]:
    """Build the chart URL for a validated ticker symbol."""
    sym = clean_chart_symbol(symbol)
    if not sym:
        return None
    enc = urllib.parse.quote(sym, safe=".-")
    prov = str(provider or DEFAULT_CHART_PROVIDER).strip().lower()
    if prov == "custom":
        try:
            tpl = validate_custom_chart_url(custom_url)
            return tpl.replace("{SYMBOL}", enc)
        except ValueError:
            if not fallback:
                return None
            prov = DEFAULT_CHART_PROVIDER
    entry = CHART_PROVIDERS.get(prov) or CHART_PROVIDERS[DEFAULT_CHART_PROVIDER]
    template = entry[1]
    return template.replace("{SYMBOL}", enc)


def open_chart_url(url: str, opener=None) -> bool:
    """Open an http(s) chart URL safely in the user's browser."""
    if not isinstance(url, str):
        return False
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return False
    try:
        if opener is not None:
            opener(url)
        else:
            webbrowser.open(url, new=2)
        return True
    except Exception as exc:
        log.warning("could not open chart URL: %s", type(exc).__name__)
        return False
