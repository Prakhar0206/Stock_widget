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
_US_SHARE_CLASS_RE = re.compile(r"^([A-Z0-9]+)\.([A-C])$")
_BLOCKED_SYMBOLS = frozenset({"FEED", "TEST", "ALERTS"})


def clean_chart_symbol(symbol: str) -> str:
    """Normalize and validate a stock ticker symbol for chart URL formatting."""
    sym = str(symbol or "").strip().upper()
    if (
        not sym
        or sym in _BLOCKED_SYMBOLS
        or ".." in sym
        or not any(ch.isalnum() for ch in sym)
        or not _SYMBOL_RE.match(sym)
    ):
        return ""
    return sym


def yahoo_symbol(symbol: str) -> str:
    """Translate US share-class dots (e.g. BRK.B -> BRK-B) for Yahoo/Finviz URLs while keeping foreign suffixes."""
    sym = str(symbol or "").strip().upper()
    m = _US_SHARE_CLASS_RE.match(sym)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return sym


def validate_custom_chart_url(template: str) -> str:
    """Validate and normalize a user-supplied custom chart URL template."""
    raw = str(template or "").strip()
    if not raw:
        raise ValueError("Custom URL cannot be empty.")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("Custom URL cannot contain whitespace or control characters.")
    normalized = re.sub(r"\{symbol\}", "{SYMBOL}", raw, flags=re.IGNORECASE)
    if "{SYMBOL}" not in normalized:
        raise ValueError("Custom URL must include {SYMBOL} placeholder.")
    if "://" not in normalized:
        raise ValueError("Custom URL must start with http:// or https:// and include a host.")
    scheme_part, rest = normalized.split("://", 1)
    authority_part = re.split(r"[/?#]", rest, maxsplit=1)[0]
    if "{SYMBOL}" in scheme_part or "{SYMBOL}" in authority_part:
        raise ValueError("Custom URL cannot place {SYMBOL} in the scheme or host.")
    parsed = urllib.parse.urlparse(normalized.replace("{SYMBOL}", "AAPL"))
    try:
        _ = parsed.port
    except ValueError:
        raise ValueError("Custom URL contains an invalid port.")
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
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
    prov = str(provider or DEFAULT_CHART_PROVIDER).strip().lower()
    if prov == "custom":
        try:
            tpl = validate_custom_chart_url(custom_url)
            return tpl.replace("{SYMBOL}", urllib.parse.quote(sym, safe=".-"))
        except ValueError:
            if not fallback:
                return None
            prov = DEFAULT_CHART_PROVIDER
    if prov not in CHART_PROVIDERS:
        prov = DEFAULT_CHART_PROVIDER
    target_sym = yahoo_symbol(sym) if prov in ("yahoo", "finviz") else sym
    enc = urllib.parse.quote(target_sym, safe=".-")
    entry = CHART_PROVIDERS[prov]
    template = entry[1]
    return template.replace("{SYMBOL}", enc)


def open_chart_url(url: str, opener=None) -> bool:
    """Open an http(s) chart URL safely in the user's browser."""
    if not isinstance(url, str):
        return False
    clean = url.strip()
    if not clean or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        return False
    try:
        parsed = urllib.parse.urlparse(clean)
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return False
    try:
        if opener is not None:
            res = opener(clean)
            return False if res is False else True
        return bool(webbrowser.open(clean, new=2))
    except Exception as exc:
        log.warning("could not open chart URL: %s", type(exc).__name__)
        return False


def open_external_url(url: str) -> Optional[str]:
    """Open an external https:// URL safely in the user's browser.

    Returns None on success or a human-readable error string on failure.
    Strictly rejects non-https schemes, missing hostname, whitespace, and control characters.
    """
    if not isinstance(url, str):
        return "Invalid URL."
    clean_url = url.strip()
    if not clean_url:
        return "URL is empty."
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean_url):
        return "URL contains invalid whitespace or control characters."
    try:
        parsed = urllib.parse.urlparse(clean_url)
        _ = parsed.port
    except ValueError:
        return "URL is malformed."
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return "Only https:// links can be opened."
    try:
        ok = webbrowser.open(clean_url, new=2)
    except Exception as exc:
        log.warning("could not open external URL: %s", type(exc).__name__)
        return f"Could not open link ({type(exc).__name__})."
    if not ok:
        return "Browser declined to open link."
    return None
