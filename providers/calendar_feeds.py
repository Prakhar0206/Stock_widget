"""Isolated 2-week Earnings & US/India IPO calendar data layer, caching, and grid logic.

Zero impact on FinnhubProvider quota pools, session outage flags, or API key privacy:
- Uses its own isolated ``requests.Session`` with short connect/read timeouts.
- Respects per-feed TTLs and error retry cooldowns unless forced.
- Never logs URLs containing ``token=`` or raw API keys.
- India IPO feeds require zero API keys (primary: theipolist.in, fallback: ipos.markets).
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from store import atomic_write_json

try:
    from symbol_search import LOCAL_US_SYMBOLS, normalize_us_symbol
except ImportError:  # pragma: no cover - fallback when imported standalone
    LOCAL_US_SYMBOLS = ()

    def normalize_us_symbol(raw: str) -> str:
        return str(raw or "").strip().upper()


log = logging.getLogger("saw.calendar")

EARNINGS_TTL_S = 6 * 3600
US_IPO_TTL_S = 6 * 3600
INDIA_IPO_TTL_S = 3 * 3600
ERROR_RETRY_S = 15 * 60
MAJOR_REVENUE_THRESHOLD_USD = 500_000_000.0

FINNHUB_EARNINGS_URL = "https://finnhub.io/api/v1/calendar/earnings"
FINNHUB_IPO_URL = "https://finnhub.io/api/v1/calendar/ipo"
THEIPOLIST_URL = "https://theipolist.in/data/ipos.json"
IPOS_MARKETS_URL = "https://ipos.markets/data/issues_index.json"

_HTTP_TIMEOUT = (5, 10)
_USER_AGENT = "StockAlertWidget/1.0 (+calendar)"
_NO_KEY_EARNINGS_MSG = "Add a Finnhub API key in Settings for US earnings."
_NO_KEY_US_IPO_MSG = "Add a Finnhub API key in Settings for US IPOs."

_LOCAL_NAME_MAP: dict[str, str] = {
    sym.strip().upper(): name.strip()
    for sym, name, _ex in LOCAL_US_SYMBOLS
    if sym and name
}

# Curated extra large-cap / widely followed S&P 500 & Nasdaq names beyond LOCAL_US_SYMBOLS.
_EXTRA_MAJOR_SYMBOLS: frozenset[str] = frozenset({
    "BRK.A", "BRK.B", "LLY", "AVGO", "TSM", "WMT", "XOM", "UNH", "JNJ", "MA",
    "PG", "HD", "COST", "ABBV", "MRK", "CVX", "KO", "PEP", "TMO", "CSCO",
    "ACN", "MCD", "LIN", "ABT", "CRM", "ADBE", "TXN", "QCOM", "INTU", "IBM",
    "CAT", "GE", "GS", "MS", "AXP", "BLK", "RTX", "HON", "SPGI", "LOW",
    "AMAT", "LRCX", "KLAC", "MU", "MRVL", "ANET", "PANW", "CRWD", "NOW", "SNPS",
    "CDNS", "BKNG", "UBER", "DASH", "ABNB", "MELI", "SHOP", "PLTR", "COIN", "MSTR",
    "TTWO", "EA", "NFLX", "DIS", "SBUX", "NKE", "TGT", "BA", "LMT", "DE",
    "FDX", "UPS", "DAL", "UAL", "JPM", "BAC", "WFC", "C", "SCHW", "PYPL",
})

_MAJOR_SYMBOLS: frozenset[str] = frozenset(_LOCAL_NAME_MAP.keys()) | _EXTRA_MAJOR_SYMBOLS

_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
_POS_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_CRORE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:cr|crore|crores)\b", re.IGNORECASE)
_LAKH_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:lakh|lakhs|lac|lacs)\b", re.IGNORECASE)


def _clean_str(val) -> str:
    if val is None or isinstance(val, bool):
        return ""
    return str(val).strip()


def _safe_float(val) -> Optional[float]:
    if val is None or isinstance(val, bool) or val == "":
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    text = str(val).strip().replace(",", "")
    if not text:
        return None
    text = text.replace("$", "").replace("₹", "").replace("INR", "").replace("%", "").strip()
    if text.lower().endswith("x"):
        text = text[:-1].strip()
    try:
        f = float(text)
    except ValueError:
        m = _NUMBER_RE.search(text)
        if not m:
            return None
        try:
            f = float(m.group(0))
        except ValueError:
            return None
    return f if math.isfinite(f) else None


def _safe_int(val) -> Optional[int]:
    if val is None or isinstance(val, bool) or val == "":
        return None
    if isinstance(val, int):
        return val
    f = _safe_float(val)
    if f is None:
        return None
    try:
        return int(round(f))
    except (ValueError, OverflowError):
        return None


def _parse_iso_date_str(val) -> str:
    """Parse common date strings into canonical ``YYYY-MM-DD`` or ``""``."""
    raw = _clean_str(val)
    if not raw:
        return ""
    m = _DATE_RE.match(raw)
    if m:
        candidate = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        try:
            date.fromisoformat(candidate)
            return candidate
        except ValueError:
            return ""
    for fmt in ("%d %b %Y", "%b %d, %Y", "%d %B %Y", "%B %d, %Y", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def _parse_iso_utc(raw: Optional[str]) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _now_iso_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_https_url(raw: str, base: str = "") -> str:
    text = _clean_str(raw)
    if not text:
        return ""
    if base and not text.lower().startswith(("http://", "https://", "javascript:", "file:", "data:")):
        text = urllib.parse.urljoin(base, text)
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return ""
    try:
        parsed = urllib.parse.urlparse(text)
        _ = parsed.port
    except ValueError:
        return ""
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        return ""
    return text


def _normalize_earnings_symbol(raw: str) -> str:
    sym = _clean_str(raw).upper()
    if not sym:
        return ""
    norm = normalize_us_symbol(sym)
    return norm if norm else sym


def _normalize_hour(raw: str) -> str:
    h = _clean_str(raw).lower()
    if h in ("bmo", "amc", "dmh"):
        return h
    return ""


def _normalize_us_ipo_status(raw: str) -> str:
    s = _clean_str(raw).lower()
    if s in ("expected", "priced", "filed", "withdrawn"):
        return s
    if "withdraw" in s:
        return "withdrawn"
    if "price" in s:
        return "priced"
    if "file" in s:
        return "filed"
    if "expect" in s:
        return "expected"
    return s or "expected"


def _normalize_in_board(raw: str) -> str:
    b = _clean_str(raw).lower()
    if not b:
        return ""
    if "sse" in b:
        return "SSE"
    if "sme" in b:
        return "SME"
    if "main" in b:
        return "Mainboard"
    return _clean_str(raw)


def _is_valid_in_ipo_entry(
    *,
    board: str,
    offer_type: str = "",
    stage: str = "",
    status: str = "",
    open_date: str = "",
    close_date: str = "",
    listing_date: str = "",
    today: date,
) -> bool:
    if board and board not in ("Mainboard", "SME"):
        return False
    ot = _clean_str(offer_type).lower()
    if ot and ot != "ipo":
        return False
    if open_date and close_date:
        try:
            od = date.fromisoformat(open_date)
            cd = date.fromisoformat(close_date)
        except ValueError:
            return False
        if cd < od or (cd - od).days > 45:
            return False
    lo = (today - timedelta(days=14)).isoformat()
    hi = (today + timedelta(days=90)).isoformat()
    stg = _clean_str(stage).lower()
    if stg == "post_listing" or status == "listed":
        if not listing_date or not (lo <= listing_date <= hi):
            return False
    return True


_INDIA_MARKET_HOLIDAYS: frozenset[date] = frozenset({
    # Fixed NSE/BSE market holidays (2025-2027)
    date(2025, 1, 26), date(2025, 4, 14), date(2025, 5, 1),
    date(2025, 8, 15), date(2025, 10, 2), date(2025, 12, 25),
    date(2026, 1, 26), date(2026, 4, 14), date(2026, 5, 1),
    date(2026, 8, 15), date(2026, 10, 2), date(2026, 12, 25),
    date(2027, 1, 26), date(2027, 4, 14), date(2027, 5, 1),
    date(2027, 8, 15), date(2027, 10, 2), date(2027, 12, 25),
})


def _normalize_in_status(
    raw: str,
    *,
    open_date: str = "",
    close_date: str = "",
    listing_date: str = "",
    today: Optional[date] = None,
) -> str:
    s = _clean_str(raw).lower()
    today_s = today.isoformat() if today is not None else ""
    if "withdraw" in s:
        return "withdrawn"
    neg_listed = any(k in s for k in ("unlisted", "delisted", "not listed", "to be listed"))
    neg_open = any(k in s for k in ("not open", "pre-open", "opening soon"))
    if today_s:
        if open_date and open_date > today_s:
            return "upcoming"
        if close_date and close_date < today_s:
            return "listed" if (listing_date and listing_date <= today_s) else "closed"
    if neg_listed:
        if today_s and open_date and close_date and open_date <= today_s <= close_date:
            return "open"
        return "upcoming"
    if neg_open:
        return "upcoming"
    if "list" in s and "await" not in s and "yet" not in s and "pre" not in s:
        return "listed"
    if any(k in s for k in ("open", "live", "active", "bidding")):
        return "open"
    if any(k in s for k in ("upcoming", "forthcoming", "announced", "filed", "scheduled")):
        if open_date and close_date and today_s and open_date <= today_s <= close_date:
            return "open"
        return "upcoming"
    if any(k in s for k in ("closed", "allot", "awaiting", "completed", "ended")):
        if listing_date and today_s and listing_date <= today_s:
            return "listed"
        return "closed"
    if today_s:
        if listing_date and listing_date <= today_s:
            return "listed"
        if open_date and close_date and open_date <= today_s <= close_date:
            return "open"
    return "upcoming"


def _format_us_price_range(raw) -> str:
    text = _clean_str(raw)
    if not text:
        return ""
    if text.startswith("$"):
        return text.replace("-", "–")
    parts = [p.strip() for p in re.split(r"[-–—]+", text) if p.strip()]
    if len(parts) == 2:
        p1, p2 = _safe_float(parts[0]), _safe_float(parts[1])
        if p1 is not None and p2 is not None:
            s1 = f"${p1:.0f}" if p1.is_integer() else f"${p1:.2f}"
            s2 = f"${p2:.0f}" if p2.is_integer() else f"${p2:.2f}"
            return s1 if p1 == p2 else f"{s1}–{s2}"
    val = _safe_float(text)
    if val is not None:
        return f"${val:.0f}" if val.is_integer() else f"${val:.2f}"
    return text


def _format_inr_num(val: float) -> str:
    return f"₹{val:.0f}" if float(val).is_integer() else f"₹{val:.2f}"


def _format_in_price_range(min_p: Optional[float], max_p: Optional[float], band_text: str = "") -> str:
    if min_p is not None and max_p is not None:
        if min_p == max_p:
            return _format_inr_num(max_p)
        return f"{_format_inr_num(min_p)}–{_format_inr_num(max_p)}"
    if max_p is not None:
        return _format_inr_num(max_p)
    if min_p is not None:
        return _format_inr_num(min_p)
    text = _clean_str(band_text)
    if not text:
        return ""
    if "₹" in text:
        return text.replace(" - ", "–").replace("-", "–")
    nums = _POS_NUMBER_RE.findall(text.replace(",", ""))
    if len(nums) >= 2:
        a, b = _safe_float(nums[0]), _safe_float(nums[1])
        if a is not None and b is not None:
            return _format_inr_num(a) if a == b else f"{_format_inr_num(a)}–{_format_inr_num(b)}"
    if len(nums) == 1:
        a = _safe_float(nums[0])
        if a is not None:
            return _format_inr_num(a)
    return text


def _format_in_issue_size(raw) -> str:
    if raw is None or raw == "" or isinstance(raw, bool):
        return ""
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val <= 0:
            return ""
        # Assume raw numeric issue_size_cr is in crores when small-to-medium, or INR if huge.
        if val >= 1e7:
            return format_compact_money(val, "₹")
        return f"₹{val:.0f} Cr" if val.is_integer() else f"₹{val:.1f} Cr"
    text = _clean_str(raw)
    if not text:
        return ""
    if "₹" in text:
        return text
    if _CRORE_RE.search(text) or _LAKH_RE.search(text):
        return f"₹{text}"
    val = _safe_float(text)
    if val is not None and val > 0:
        if val >= 1e7:
            return format_compact_money(val, "₹")
        return f"₹{val:.0f} Cr" if val.is_integer() else f"₹{val:.1f} Cr"
    return text


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", _clean_str(text).lower()).strip("-")
    return s or "item"


def _key_fingerprint(raw_key: str) -> str:
    if not raw_key:
        return ""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:12]


def _scrub_secret(text: str, secret: str) -> str:
    out = str(text or "")
    if secret and len(secret) >= 4 and secret in out:
        out = out.replace(secret, "[REDACTED]")
    out = re.sub(r"([?&]token=)[^&\s'\"]+", r"\1[REDACTED]", out, flags=re.IGNORECASE)
    return out


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------

@dataclass
class EarningsItem:
    symbol: str
    company_name: str = ""
    report_date: str = ""
    hour: str = ""
    quarter: Optional[int] = None
    year: Optional[int] = None
    eps_estimate: Optional[float] = None
    eps_actual: Optional[float] = None
    revenue_estimate: Optional[float] = None
    revenue_actual: Optional[float] = None
    is_major: bool = False
    source: str = "finnhub"

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "company_name": self.company_name,
            "report_date": self.report_date,
            "hour": self.hour,
            "quarter": self.quarter,
            "year": self.year,
            "eps_estimate": self.eps_estimate,
            "eps_actual": self.eps_actual,
            "revenue_estimate": self.revenue_estimate,
            "revenue_actual": self.revenue_actual,
            "is_major": bool(self.is_major),
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "EarningsItem":
        if not isinstance(d, dict):
            return cls(symbol="")
        sym = _normalize_earnings_symbol(d.get("symbol", ""))
        return cls(
            symbol=sym,
            company_name=_clean_str(d.get("company_name")) or _LOCAL_NAME_MAP.get(sym, ""),
            report_date=_parse_iso_date_str(d.get("report_date")),
            hour=_normalize_hour(d.get("hour", "")),
            quarter=_safe_int(d.get("quarter")),
            year=_safe_int(d.get("year")),
            eps_estimate=_safe_float(d.get("eps_estimate")),
            eps_actual=_safe_float(d.get("eps_actual")),
            revenue_estimate=_safe_float(d.get("revenue_estimate")),
            revenue_actual=_safe_float(d.get("revenue_actual")),
            is_major=bool(d.get("is_major", False)),
            source=_clean_str(d.get("source")) or "finnhub",
        )


@dataclass
class IpoItem:
    id: str
    country: str
    name: str
    symbol: str = ""
    exchange: str = ""
    board: str = ""
    status: str = ""
    open_date: str = ""
    close_date: str = ""
    allotment_date: str = ""
    listing_date: str = ""
    price_range: str = ""
    lot_size: Optional[int] = None
    min_investment: Optional[float] = None
    shares: Optional[float] = None
    deal_value: Optional[float] = None
    issue_size_text: str = ""
    subscription_times: Optional[float] = None
    listing_gain_pct: Optional[float] = None
    url: str = ""
    source: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "country": self.country,
            "name": self.name,
            "symbol": self.symbol,
            "exchange": self.exchange,
            "board": self.board,
            "status": self.status,
            "open_date": self.open_date,
            "close_date": self.close_date,
            "allotment_date": self.allotment_date,
            "listing_date": self.listing_date,
            "price_range": self.price_range,
            "lot_size": self.lot_size,
            "min_investment": self.min_investment,
            "shares": self.shares,
            "deal_value": self.deal_value,
            "issue_size_text": self.issue_size_text,
            "subscription_times": self.subscription_times,
            "listing_gain_pct": self.listing_gain_pct,
            "url": self.url,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "IpoItem":
        if not isinstance(d, dict):
            return cls(id="", country="US", name="")
        country = _clean_str(d.get("country")).upper()
        if country not in ("US", "IN"):
            country = "US"
        name = _clean_str(d.get("name"))
        return cls(
            id=_clean_str(d.get("id")) or f"{country.lower()}:{_slugify(name)}",
            country=country,
            name=name,
            symbol=_clean_str(d.get("symbol")).upper(),
            exchange=_clean_str(d.get("exchange")),
            board=_normalize_in_board(d.get("board", "")) if country == "IN" else _clean_str(d.get("board")),
            status=_clean_str(d.get("status")).lower(),
            open_date=_parse_iso_date_str(d.get("open_date")),
            close_date=_parse_iso_date_str(d.get("close_date")),
            allotment_date=_parse_iso_date_str(d.get("allotment_date")),
            listing_date=_parse_iso_date_str(d.get("listing_date")),
            price_range=_clean_str(d.get("price_range")),
            lot_size=_safe_int(d.get("lot_size")),
            min_investment=_safe_float(d.get("min_investment")),
            shares=_safe_float(d.get("shares")),
            deal_value=_safe_float(d.get("deal_value")),
            issue_size_text=_clean_str(d.get("issue_size_text")),
            subscription_times=_safe_float(d.get("subscription_times")),
            listing_gain_pct=_safe_float(d.get("listing_gain_pct")),
            url=_safe_https_url(_clean_str(d.get("url"))),
            source=_clean_str(d.get("source")),
        )


@dataclass
class CalendarDayEvent:
    event_id: str
    kind: str
    event_date: str
    day_role: str
    priority_rank: int
    in_watchlist: bool = False
    earnings: Optional[EarningsItem] = None
    ipo: Optional[IpoItem] = None

    def to_dict(self) -> dict:
        return {
            "event_id": self.event_id,
            "kind": self.kind,
            "event_date": self.event_date,
            "day_role": self.day_role,
            "priority_rank": int(self.priority_rank),
            "in_watchlist": bool(self.in_watchlist),
            "earnings": self.earnings.to_dict() if self.earnings is not None else None,
            "ipo": self.ipo.to_dict() if self.ipo is not None else None,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "CalendarDayEvent":
        if not isinstance(d, dict):
            return cls(event_id="", kind="earnings", event_date="", day_role="earnings", priority_rank=6)
        e_raw = d.get("earnings")
        i_raw = d.get("ipo")
        return cls(
            event_id=_clean_str(d.get("event_id")),
            kind=_clean_str(d.get("kind")) or "earnings",
            event_date=_parse_iso_date_str(d.get("event_date")),
            day_role=_clean_str(d.get("day_role")) or "earnings",
            priority_rank=_safe_int(d.get("priority_rank")) or 0,
            in_watchlist=bool(d.get("in_watchlist", False)),
            earnings=EarningsItem.from_dict(e_raw) if isinstance(e_raw, dict) else None,
            ipo=IpoItem.from_dict(i_raw) if isinstance(i_raw, dict) else None,
        )


@dataclass
class CalendarSnapshot:
    earnings: list[EarningsItem] = field(default_factory=list)
    us_ipos: list[IpoItem] = field(default_factory=list)
    in_ipos: list[IpoItem] = field(default_factory=list)
    earnings_fetched_at: Optional[str] = None
    us_ipos_fetched_at: Optional[str] = None
    in_ipos_fetched_at: Optional[str] = None
    earnings_error: str = ""
    us_ipos_error: str = ""
    in_ipos_error: str = ""
    is_demo: bool = False

    def to_dict(self) -> dict:
        return {
            "version": 1,
            "earnings": [item.to_dict() for item in self.earnings],
            "us_ipos": [item.to_dict() for item in self.us_ipos],
            "in_ipos": [item.to_dict() for item in self.in_ipos],
            "earnings_fetched_at": self.earnings_fetched_at,
            "us_ipos_fetched_at": self.us_ipos_fetched_at,
            "in_ipos_fetched_at": self.in_ipos_fetched_at,
            "earnings_error": self.earnings_error,
            "us_ipos_error": self.us_ipos_error,
            "in_ipos_error": self.in_ipos_error,
            "is_demo": bool(self.is_demo),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "CalendarSnapshot":
        if not isinstance(d, dict):
            return cls()
        raw_earn = d.get("earnings")
        raw_us = d.get("us_ipos")
        raw_in = d.get("in_ipos")
        earnings = [
            item for x in (raw_earn if isinstance(raw_earn, list) else [])
            if isinstance(x, dict)
            for item in (EarningsItem.from_dict(x),)
            if item.symbol and item.report_date
        ]
        us_ipos = [
            item for x in (raw_us if isinstance(raw_us, list) else [])
            if isinstance(x, dict)
            for item in (IpoItem.from_dict(x),)
            if item.name
        ]
        in_ipos = [
            item for x in (raw_in if isinstance(raw_in, list) else [])
            if isinstance(x, dict)
            for item in (IpoItem.from_dict(x),)
            if item.name
        ]
        return cls(
            earnings=earnings,
            us_ipos=us_ipos,
            in_ipos=in_ipos,
            earnings_fetched_at=_clean_str(d.get("earnings_fetched_at")) or None,
            us_ipos_fetched_at=_clean_str(d.get("us_ipos_fetched_at")) or None,
            in_ipos_fetched_at=_clean_str(d.get("in_ipos_fetched_at")) or None,
            earnings_error=_clean_str(d.get("earnings_error")),
            us_ipos_error=_clean_str(d.get("us_ipos_error")),
            in_ipos_error=_clean_str(d.get("in_ipos_error")),
            is_demo=bool(d.get("is_demo", False)),
        )


# ---------------------------------------------------------------------------
# Formatting & pure calendar logic
# ---------------------------------------------------------------------------

def format_compact_money(val: Optional[float], currency: str = "$") -> str:
    """Format a monetary figure concisely (e.g. ``$1.2B``, ``$320M``, ``₹14.2Cr``)."""
    num = _safe_float(val)
    if num is None:
        return ""
    sign = "-" if num < 0 else ""
    a = abs(num)
    cur = str(currency or "")
    if cur == "₹":
        if a >= 1e7:
            cr = a / 1e7
            return f"{sign}₹{cr:.0f}Cr" if cr >= 100 else f"{sign}₹{cr:.1f}Cr".replace(".0Cr", "Cr")
        if a >= 1e5:
            lk = a / 1e5
            return f"{sign}₹{lk:.1f}L".replace(".0L", "L")
        if a >= 1e3:
            return f"{sign}₹{a:,.0f}"
        return f"{sign}₹{a:.0f}" if float(a).is_integer() else f"{sign}₹{a:.2f}"
    if a >= 1e12:
        t = a / 1e12
        return f"{sign}{cur}{t:.1f}T".replace(".0T", "T")
    if a >= 1e9:
        b = a / 1e9
        return f"{sign}{cur}{b:.1f}B".replace(".0B", "B")
    if a >= 1e6:
        m = a / 1e6
        return f"{sign}{cur}{m:.0f}M" if m >= 100 else f"{sign}{cur}{m:.1f}M".replace(".0M", "M")
    if a >= 1e3:
        k = a / 1e3
        return f"{sign}{cur}{k:.0f}K" if k >= 100 else f"{sign}{cur}{k:.1f}K".replace(".0K", "K")
    return f"{sign}{cur}{a:.0f}" if float(a).is_integer() else f"{sign}{cur}{a:.2f}"


def two_week_grid_dates(today: date, week_offset: int = 0) -> list[list[date]]:
    """Return 2 rows of 7 Mon–Sun dates starting at ``today``'s week + ``week_offset`` weeks."""
    monday = today - timedelta(days=today.weekday()) + timedelta(weeks=int(week_offset))
    return [
        [monday + timedelta(days=d) for d in range(7)],
        [monday + timedelta(days=7 + d) for d in range(7)],
    ]


def two_week_bounds(today: date, week_offset: int = 0) -> tuple[date, date]:
    """Return ``(monday_row0, sunday_row1)`` covering all 14 calendar days."""
    monday = today - timedelta(days=today.weekday()) + timedelta(weeks=int(week_offset))
    return monday, monday + timedelta(days=13)


def india_ipo_bidding_days(ipo: IpoItem) -> list[str]:
    """Return sorted ISO bidding dates for an India IPO, skipping weekends/holidays between open and close."""
    open_s = _parse_iso_date_str(ipo.open_date)
    close_s = _parse_iso_date_str(ipo.close_date)
    if open_s and close_s:
        try:
            open_d = date.fromisoformat(open_s)
            close_d = date.fromisoformat(close_s)
        except ValueError:
            return []
        if close_d < open_d or (close_d - open_d).days > 45:
            return []
        days: list[str] = []
        cur = open_d
        while cur <= close_d:
            if (cur.weekday() < 5 and cur not in _INDIA_MARKET_HOLIDAYS) or cur == open_d or cur == close_d:
                days.append(cur.isoformat())
            cur += timedelta(days=1)
        return days
    if open_s:
        return [open_s]
    if close_s:
        return [close_s]
    return []


def india_ipo_day_progress(ipo: IpoItem, event_date: str) -> Optional[tuple[int, int]]:
    """Return 1-indexed ``(day_num, total_days)`` for ``event_date`` within an India IPO bidding window."""
    ev_s = str(event_date or "").strip()[:10]
    if not ev_s:
        return None
    days = india_ipo_bidding_days(ipo)
    try:
        idx = days.index(ev_s)
    except ValueError:
        return None
    return (idx + 1, len(days))


def _event_sort_key(ev: CalendarDayEvent) -> tuple[int, str]:
    if ev.kind == "earnings" and ev.earnings is not None:
        return (ev.priority_rank, ev.earnings.symbol.upper())
    if ev.ipo is not None:
        return (ev.priority_rank, (ev.ipo.symbol or ev.ipo.name).upper())
    return (ev.priority_rank, ev.event_id.upper())


def collect_calendar_events(
    snapshot: CalendarSnapshot,
    start_date: date,
    end_date: date,
    *,
    watchlist_symbols: set[str],
    type_filter: str = "all",
    earnings_scope: str = "major",
    ipo_region: str = "all",
    india_board: str = "all",
    today: Optional[date] = None,
) -> dict[str, list[CalendarDayEvent]]:
    """Collect, filter, deduplicate, and priority-sort events per ``YYYY-MM-DD`` key."""
    start_s = start_date.isoformat()
    end_s = end_date.isoformat()
    today_s = today.isoformat() if today is not None else ""
    wl = {_normalize_earnings_symbol(s) for s in (watchlist_symbols or set()) if s}
    t_filter = str(type_filter or "all").strip().lower()
    e_scope = str(earnings_scope or "major").strip().lower()
    region = str(ipo_region or "all").strip().lower()
    board = str(india_board or "all").strip().lower()

    out: dict[str, list[CalendarDayEvent]] = {}
    seen_earn: set[tuple[str, str, str]] = set()
    seen_ipo: set[tuple[str, str, str]] = set()

    if t_filter in ("all", "earnings"):
        for item in snapshot.earnings:
            if not item.symbol or not item.report_date:
                continue
            if not (start_s <= item.report_date <= end_s):
                continue
            norm_sym = _normalize_earnings_symbol(item.symbol)
            in_wl = norm_sym in wl or item.symbol.upper() in wl
            if not in_wl:
                if e_scope == "watchlist":
                    continue
                if e_scope == "major" and not item.is_major:
                    continue
            dedup_key = (norm_sym, item.report_date, item.hour)
            if dedup_key in seen_earn:
                continue
            seen_earn.add(dedup_key)
            if in_wl:
                prio = 0
            elif item.is_major:
                prio = 5
            else:
                prio = 6
            ev_id = f"earn:{norm_sym}:{item.report_date}:{item.hour or 'x'}"
            ev = CalendarDayEvent(
                event_id=ev_id,
                kind="earnings",
                event_date=item.report_date,
                day_role="earnings",
                priority_rank=prio,
                in_watchlist=in_wl,
                earnings=item,
            )
            out.setdefault(item.report_date, []).append(ev)

    if t_filter in ("all", "ipo"):
        if region in ("all", "us"):
            for ipo in snapshot.us_ipos:
                ev_date = ipo.open_date or ipo.listing_date or ipo.close_date
                if not ev_date or not (start_s <= ev_date <= end_s):
                    continue
                dedup_key = (ipo.id, ev_date, "us_ipo")
                if dedup_key in seen_ipo:
                    continue
                seen_ipo.add(dedup_key)
                in_wl = bool(ipo.symbol and _normalize_earnings_symbol(ipo.symbol) in wl)
                ev = CalendarDayEvent(
                    event_id=f"ipo:{ipo.id}:{ev_date}:us_ipo",
                    kind="ipo",
                    event_date=ev_date,
                    day_role="us_ipo",
                    priority_rank=4,
                    in_watchlist=in_wl,
                    ipo=ipo,
                )
                out.setdefault(ev_date, []).append(ev)

        if region in ("all", "in"):
            for ipo in snapshot.in_ipos:
                ipo_board = _normalize_in_board(ipo.board).lower()
                if board == "mainboard" and ipo_board != "mainboard":
                    continue
                if board == "sme" and ipo_board != "sme":
                    continue

                def _emit_in(ev_date: str, role: str, prio: int) -> None:
                    if not ev_date or not (start_s <= ev_date <= end_s):
                        return
                    dedup_key = (ipo.id, ev_date, role)
                    if dedup_key in seen_ipo:
                        return
                    seen_ipo.add(dedup_key)
                    ev = CalendarDayEvent(
                        event_id=f"ipo:{ipo.id}:{ev_date}:{role}",
                        kind="ipo",
                        event_date=ev_date,
                        day_role=role,
                        priority_rank=prio,
                        in_watchlist=False,
                        ipo=ipo,
                    )
                    out.setdefault(ev_date, []).append(ev)

                bid_days = india_ipo_bidding_days(ipo)
                for d_iso in bid_days:
                    if d_iso == ipo.close_date:
                        _emit_in(d_iso, "in_close", 1)
                    elif d_iso == ipo.open_date:
                        _emit_in(d_iso, "in_open", 2)
                    else:
                        _emit_in(d_iso, "in_active", 2)
                if ipo.listing_date and ipo.listing_date not in bid_days:
                    _emit_in(ipo.listing_date, "in_listing", 3)

    for day_key in out:
        out[day_key].sort(key=_event_sort_key)
    return out


def next_earnings_for_symbol(
    snapshot: CalendarSnapshot,
    symbol: str,
    today: date,
) -> Optional[EarningsItem]:
    """Return the earliest upcoming earnings item for ``symbol`` on or after ``today``."""
    target = _normalize_earnings_symbol(symbol)
    if not target:
        return None
    today_s = today.isoformat()
    matches = [
        item for item in snapshot.earnings
        if _normalize_earnings_symbol(item.symbol) == target
        and item.report_date
        and item.report_date >= today_s
    ]
    if not matches:
        return None
    matches.sort(key=lambda x: (x.report_date, x.hour or "z"))
    return matches[0]


def format_next_earnings_line(item: Optional[EarningsItem], today: date) -> str:
    """Format a compact right-click popover line for the next earnings date."""
    if item is None or not item.report_date:
        return ""
    try:
        rep_d = date.fromisoformat(item.report_date)
    except ValueError:
        return ""
    parts = [f"{rep_d.strftime('%a %b')} {rep_d.day}"]
    if item.hour:
        parts.append(item.hour.upper())
    if item.eps_estimate is not None:
        parts.append(f"Est ${item.eps_estimate:.2f}")
    return "Next Earnings: " + " · ".join(parts)


def calendar_badge_summary(
    snapshot: CalendarSnapshot,
    watchlist_symbols: set[str],
    today: date,
    *,
    today_in: Optional[date] = None,
) -> dict:
    """Build HUD badge urgency state and hover tooltip from the calendar snapshot."""
    wl = {_normalize_earnings_symbol(s) for s in (watchlist_symbols or set()) if s}
    today_s = today.isoformat()
    tomorrow_s = (today + timedelta(days=1)).isoformat()
    eff_today_in = today_in if today_in is not None else today
    today_in_s = eff_today_in.isoformat()
    is_in_trading_day = eff_today_in.weekday() < 5 and eff_today_in not in _INDIA_MARKET_HOLIDAYS

    wl_soon: set[str] = set()
    for item in snapshot.earnings:
        sym = _normalize_earnings_symbol(item.symbol)
        if sym in wl and item.report_date in (today_s, tomorrow_s):
            wl_soon.add(sym)

    in_closing: set[str] = set()
    in_open_ids: set[str] = set()
    for ipo in snapshot.in_ipos:
        if ipo.close_date == today_in_s:
            in_closing.add(ipo.name)
        is_open = False
        if ipo.open_date and ipo.close_date and ipo.open_date <= today_in_s <= ipo.close_date:
            if ipo.open_date < today_in_s < ipo.close_date:
                is_open = is_in_trading_day
            else:
                is_open = True
        elif ipo.status == "open" and not (ipo.close_date and ipo.close_date < today_in_s):
            is_open = is_in_trading_day
        if is_open:
            in_open_ids.add(ipo.id or ipo.name)

    wl_soon_list = sorted(wl_soon)
    in_closing_list = sorted(in_closing)
    in_open_now = len(in_open_ids)
    urgent = bool(wl_soon_list or in_closing_list)

    lines: list[str] = []
    if wl_soon_list:
        lines.append("Watchlist earnings soon: " + ", ".join(wl_soon_list))
    if in_closing_list:
        lines.append("India IPO closing today: " + ", ".join(in_closing_list))
    if in_open_now:
        lines.append(f"India IPOs open now: {in_open_now}")
    tooltip = " | ".join(lines) if lines else "2-Week Earnings & IPO Calendar"

    return {
        "urgent": urgent,
        "watchlist_soon": wl_soon_list,
        "india_closing_today": in_closing_list,
        "india_open_now": in_open_now,
        "tooltip": tooltip,
    }


def _shift_to_weekday(d: date) -> date:
    """Shift a weekend date to the nearest Monday so demo events stay visible on Mon–Fri tiles."""
    wd = d.weekday()
    if wd == 5:
        return d + timedelta(days=2)
    if wd == 6:
        return d + timedelta(days=1)
    return d


def build_demo_calendar(today: date) -> CalendarSnapshot:
    """Build deterministic realistic demo fixtures anchored around ``today``."""
    base_mon = today - timedelta(days=today.weekday())
    w0 = [base_mon + timedelta(days=i) for i in range(5)]
    w1 = [base_mon + timedelta(days=7 + i) for i in range(5)]
    eff_today = _shift_to_weekday(today)
    tomorrow = _shift_to_weekday(eff_today + timedelta(days=1))
    now_s = _now_iso_utc()

    earnings = [
        EarningsItem("NVDA", "NVIDIA", eff_today.isoformat(), "amc", 4, today.year, 0.89, None, 38_500_000_000.0, None, True, "demo"),
        EarningsItem("TTWO", "Take-Two Interactive", tomorrow.isoformat(), "amc", 3, today.year, 0.58, None, 1_420_000_000.0, None, True, "demo"),
        EarningsItem("AAPL", "Apple", w0[3].isoformat(), "amc", 1, today.year, 2.35, None, 124_000_000_000.0, None, True, "demo"),
        EarningsItem("MSFT", "Microsoft", w1[0].isoformat(), "amc", 2, today.year, 3.12, None, 68_900_000_000.0, None, True, "demo"),
        EarningsItem("GOOGL", "Alphabet (Google) Class A", w1[1].isoformat(), "amc", 4, today.year, 2.10, None, 96_700_000_000.0, None, True, "demo"),
        EarningsItem("ORCL", "Oracle", w1[3].isoformat(), "amc", 2, today.year, 1.48, None, 14_100_000_000.0, None, True, "demo"),
        EarningsItem("JPM", "JPMorgan Chase", w0[0].isoformat(), "bmo", 4, today.year, 4.02, 4.21, 41_900_000_000.0, 42_800_000_000.0, True, "demo"),
        EarningsItem("META", "Meta Platforms", w0[2].isoformat(), "amc", 4, today.year, 6.72, None, 47_000_000_000.0, None, True, "demo"),
        EarningsItem("AMD", "Advanced Micro Devices", w1[2].isoformat(), "amc", 4, today.year, 1.09, None, 7_540_000_000.0, None, True, "demo"),
        EarningsItem("NFLX", "Netflix", w1[4].isoformat(), "bmo", 4, today.year, 4.20, None, 10_100_000_000.0, None, True, "demo"),
        EarningsItem("ACME", "Acme Industrial Corp", w0[2].isoformat(), "bmo", 4, today.year, 0.34, None, 120_000_000.0, None, False, "demo"),
        EarningsItem("ZETA", "Zeta Micro Devices", w1[1].isoformat(), "dmh", 4, today.year, 0.12, None, 85_000_000.0, None, False, "demo"),
    ]

    us_ipos = [
        IpoItem(
            id="us:demo-nova-ai",
            country="US",
            name="Nova Compute AI",
            symbol="NVAI",
            exchange="NASDAQ",
            status="expected",
            open_date=w0[2].isoformat(),
            listing_date=w0[2].isoformat(),
            price_range="$18–$20",
            shares=16_000_000.0,
            deal_value=320_000_000.0,
            issue_size_text="$320M",
            source="demo",
        ),
        IpoItem(
            id="us:demo-cloudmesh",
            country="US",
            name="CloudMesh Systems",
            symbol="CMSH",
            exchange="NYSE",
            status="priced",
            open_date=w1[2].isoformat(),
            listing_date=w1[2].isoformat(),
            price_range="$24",
            shares=10_500_000.0,
            deal_value=252_000_000.0,
            issue_size_text="$252M",
            source="demo",
        ),
    ]

    open_start = today - timedelta(days=2)
    open_end = today + timedelta(days=2)
    closing_start = today - timedelta(days=2)
    closing_end = today
    upcoming_open = w1[0]
    upcoming_close = w1[2]
    upcoming_list = w1[4]
    listing_open = today - timedelta(days=8)
    listing_close = today - timedelta(days=5)
    listing_day = w0[4] if w0[4] >= today else w1[1]

    in_ipos = [
        IpoItem(
            id="in:demo-bharat-grid",
            country="IN",
            name="Bharat Grid Power Ltd",
            symbol="BHARATGRID",
            exchange="NSE/BSE",
            board="Mainboard",
            status="open",
            open_date=open_start.isoformat(),
            close_date=open_end.isoformat(),
            allotment_date=(open_end + timedelta(days=1)).isoformat(),
            listing_date=(open_end + timedelta(days=3)).isoformat(),
            price_range="₹140–₹148",
            lot_size=100,
            min_investment=14800.0,
            issue_size_text="₹1,250 Cr",
            subscription_times=4.2,
            url="https://theipolist.in/ipo/bharat-grid-power",
            source="demo",
        ),
        IpoItem(
            id="in:demo-kaveri-precision",
            country="IN",
            name="Kaveri Precision SME",
            symbol="KAVERI",
            exchange="NSE SME",
            board="SME",
            status="open",
            open_date=closing_start.isoformat(),
            close_date=closing_end.isoformat(),
            allotment_date=(closing_end + timedelta(days=1)).isoformat(),
            listing_date=(closing_end + timedelta(days=3)).isoformat(),
            price_range="₹86–₹90",
            lot_size=1600,
            min_investment=144000.0,
            issue_size_text="₹42 Cr",
            subscription_times=11.6,
            url="https://theipolist.in/ipo/kaveri-precision-sme",
            source="demo",
        ),
        IpoItem(
            id="in:demo-deccan-bio",
            country="IN",
            name="Deccan BioLabs Ltd",
            symbol="DECCANBIO",
            exchange="NSE/BSE",
            board="Mainboard",
            status="upcoming",
            open_date=upcoming_open.isoformat(),
            close_date=upcoming_close.isoformat(),
            allotment_date=(upcoming_close + timedelta(days=1)).isoformat(),
            listing_date=upcoming_list.isoformat(),
            price_range="₹310–₹326",
            lot_size=46,
            min_investment=14996.0,
            issue_size_text="₹680 Cr",
            url="https://theipolist.in/ipo/deccan-biolabs",
            source="demo",
        ),
        IpoItem(
            id="in:demo-sahara-fin",
            country="IN",
            name="Apex Microfin India",
            symbol="APEXFIN",
            exchange="NSE/BSE",
            board="Mainboard",
            status="closed",
            open_date=listing_open.isoformat(),
            close_date=listing_close.isoformat(),
            allotment_date=(listing_close + timedelta(days=1)).isoformat(),
            listing_date=listing_day.isoformat(),
            price_range="₹210–₹222",
            lot_size=65,
            min_investment=14430.0,
            issue_size_text="₹510 Cr",
            subscription_times=18.4,
            listing_gain_pct=24.5,
            url="https://theipolist.in/ipo/apex-microfin-india",
            source="demo",
        ),
    ]

    return CalendarSnapshot(
        earnings=earnings,
        us_ipos=us_ipos,
        in_ipos=in_ipos,
        earnings_fetched_at=now_s,
        us_ipos_fetched_at=now_s,
        in_ipos_fetched_at=now_s,
        is_demo=True,
    )


# ---------------------------------------------------------------------------
# Feed parsers
# ---------------------------------------------------------------------------

def _parse_finnhub_earnings(payload: object) -> list[EarningsItem]:
    if not isinstance(payload, dict):
        return []
    rows = payload.get("earningsCalendar")
    if not isinstance(rows, list):
        return []
    out: list[EarningsItem] = []
    seen: set[tuple[str, str, str]] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        sym = _normalize_earnings_symbol(row.get("symbol", ""))
        rep_date = _parse_iso_date_str(row.get("date"))
        if not sym or not rep_date:
            continue
        hour = _normalize_hour(row.get("hour", ""))
        key = (sym, rep_date, hour)
        if key in seen:
            continue
        seen.add(key)
        rev_est = _safe_float(row.get("revenueEstimate"))
        rev_act = _safe_float(row.get("revenueActual"))
        is_major = (
            sym in _MAJOR_SYMBOLS
            or (rev_est is not None and rev_est >= MAJOR_REVENUE_THRESHOLD_USD)
            or (rev_act is not None and rev_act >= MAJOR_REVENUE_THRESHOLD_USD)
        )
        out.append(EarningsItem(
            symbol=sym,
            company_name=_LOCAL_NAME_MAP.get(sym, ""),
            report_date=rep_date,
            hour=hour,
            quarter=_safe_int(row.get("quarter")),
            year=_safe_int(row.get("year")),
            eps_estimate=_safe_float(row.get("epsEstimate")),
            eps_actual=_safe_float(row.get("epsActual")),
            revenue_estimate=rev_est,
            revenue_actual=rev_act,
            is_major=is_major,
            source="finnhub",
        ))
    out.sort(key=lambda x: (x.report_date, not x.is_major, x.symbol))
    return out


def _parse_finnhub_ipos(payload: object) -> list[IpoItem]:
    if not isinstance(payload, dict):
        return []
    rows = payload.get("ipoCalendar")
    if not isinstance(rows, list):
        return []
    out: list[IpoItem] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = _clean_str(row.get("name"))
        sym = _normalize_earnings_symbol(row.get("symbol", ""))
        if not name and sym:
            name = sym
        if not name:
            continue
        ipo_date = _parse_iso_date_str(row.get("date"))
        ipo_id = f"us:{sym or _slugify(name)}:{ipo_date or 'tbd'}"
        if ipo_id in seen:
            continue
        seen.add(ipo_id)
        shares = _safe_float(row.get("numberOfShares"))
        deal_val = _safe_float(row.get("totalSharesValue"))
        out.append(IpoItem(
            id=ipo_id,
            country="US",
            name=name,
            symbol=sym,
            exchange=_clean_str(row.get("exchange")),
            status=_normalize_us_ipo_status(row.get("status", "")),
            open_date=ipo_date,
            listing_date=ipo_date,
            price_range=_format_us_price_range(row.get("price")),
            shares=shares,
            deal_value=deal_val,
            issue_size_text=format_compact_money(deal_val, "$") if deal_val else "",
            source="finnhub",
        ))
    out.sort(key=lambda x: (x.open_date or "9999-99-99", x.name.upper()))
    return out


def _extract_list_payload(payload: object) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("ipos", "data", "issues", "items", "results"):
            val = payload.get(key)
            if isinstance(val, list):
                return val
    return []


def _in_relevant_window(item: IpoItem, today: date) -> bool:
    if item.status in ("open", "upcoming"):
        return True
    lo = (today - timedelta(days=14)).isoformat()
    hi = (today + timedelta(days=90)).isoformat()
    for d in (item.open_date, item.close_date, item.listing_date, item.allotment_date):
        if d and lo <= d <= hi:
            return True
    return False


def _parse_theipolist_ipos(payload: object, today: date) -> list[IpoItem]:
    rows = _extract_list_payload(payload)
    out: list[IpoItem] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = _clean_str(row.get("name"))
        if not name:
            continue
        slug = _clean_str(row.get("slug")) or _slugify(name)
        ipo_id = f"in:{slug}"
        if ipo_id in seen:
            continue
        open_d = _parse_iso_date_str(row.get("open_date"))
        close_d = _parse_iso_date_str(row.get("close_date"))
        allot_d = _parse_iso_date_str(row.get("allotment_date"))
        list_d = _parse_iso_date_str(row.get("listing_date"))
        min_p = _safe_float(row.get("price_band_min_inr"))
        max_p = _safe_float(row.get("price_band_max_inr"))
        lot = _safe_int(row.get("lot_size_shares"))
        min_inv = (max_p * lot) if (max_p is not None and lot is not None and lot > 0) else None
        if min_inv is None and min_p is not None and lot is not None and lot > 0:
            min_inv = min_p * lot
        raw_url = _clean_str(row.get("url")) or (f"/ipo/{slug}" if slug else "")
        issue_raw = row.get("issue_size_cr") if row.get("issue_size_cr") not in (None, "") else row.get("issue_size")
        status = _normalize_in_status(
            row.get("status", ""),
            open_date=open_d,
            close_date=close_d,
            listing_date=list_d,
            today=today,
        )
        board = _normalize_in_board(row.get("board", ""))
        if not _is_valid_in_ipo_entry(
            board=board,
            status=status,
            open_date=open_d,
            close_date=close_d,
            listing_date=list_d,
            today=today,
        ):
            continue
        item = IpoItem(
            id=ipo_id,
            country="IN",
            name=name,
            symbol=_clean_str(row.get("symbol")).upper(),
            exchange="NSE SME" if board == "SME" else "NSE/BSE",
            board=board,
            status=status,
            open_date=open_d,
            close_date=close_d,
            allotment_date=allot_d,
            listing_date=list_d,
            price_range=_format_in_price_range(min_p, max_p),
            lot_size=lot,
            min_investment=min_inv,
            issue_size_text=_format_in_issue_size(issue_raw),
            subscription_times=_safe_float(row.get("subscription_times")),
            listing_gain_pct=_safe_float(row.get("listing_gain_percent")),
            url=_safe_https_url(raw_url, base="https://theipolist.in"),
            source="theipolist",
        )
        if not _in_relevant_window(item, today):
            continue
        seen.add(ipo_id)
        out.append(item)
    out.sort(key=lambda x: (x.open_date or x.listing_date or "9999-99-99", x.name.upper()))
    return out


def _parse_ipos_markets_ipos(payload: object, today: date) -> list[IpoItem]:
    rows = _extract_list_payload(payload)
    out: list[IpoItem] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = _clean_str(row.get("name"))
        if not name:
            continue
        slug = _clean_str(row.get("slug")) or _slugify(name)
        ipo_id = f"in:{slug}"
        if ipo_id in seen:
            continue
        open_d = _parse_iso_date_str(row.get("open"))
        close_d = _parse_iso_date_str(row.get("close"))
        list_d = _parse_iso_date_str(row.get("listing"))
        price_val = _safe_float(row.get("price"))
        band_raw = _clean_str(row.get("band"))
        board = _normalize_in_board(row.get("board", ""))
        status = _normalize_in_status(
            row.get("stage", ""),
            open_date=open_d,
            close_date=close_d,
            listing_date=list_d,
            today=today,
        )
        if not _is_valid_in_ipo_entry(
            board=board,
            offer_type=_clean_str(row.get("offer_type")),
            stage=_clean_str(row.get("stage")),
            status=status,
            open_date=open_d,
            close_date=close_d,
            listing_date=list_d,
            today=today,
        ):
            continue
        url = _safe_https_url(f"https://ipos.markets/ipo/{slug}") if slug else ""
        item = IpoItem(
            id=ipo_id,
            country="IN",
            name=name,
            symbol=_clean_str(row.get("symbol")).upper(),
            exchange="NSE SME" if board == "SME" else "NSE/BSE",
            board=board,
            status=status,
            open_date=open_d,
            close_date=close_d,
            listing_date=list_d,
            price_range=_format_in_price_range(None, price_val if not band_raw else None, band_text=band_raw),
            issue_size_text=_format_in_issue_size(row.get("size")),
            subscription_times=_safe_float(row.get("sub")),
            listing_gain_pct=_safe_float(row.get("gain")),
            url=url,
            source="ipos.markets",
        )
        if not _in_relevant_window(item, today):
            continue
        seen.add(ipo_id)
        out.append(item)
    out.sort(key=lambda x: (x.open_date or x.listing_date or "9999-99-99", x.name.upper()))
    return out


# ---------------------------------------------------------------------------
# Service with isolated session, TTLs, cooldowns, and atomic JSON cache
# ---------------------------------------------------------------------------

class CalendarFeedService:
    """Thread-safe calendar feed fetcher and atomic cache store."""

    def __init__(
        self,
        cache_path: Path,
        *,
        get_api_key: Callable[[], Optional[str]] = lambda: None,
        get_api_keys: Optional[Callable[[], list[str]]] = None,
        fetcher=None,
    ):
        self.cache_path = Path(cache_path)
        self._get_api_key = get_api_key
        self._get_api_keys = get_api_keys
        self._fetcher = fetcher
        self._lock = threading.RLock()
        self._thread_local = threading.local()
        self._all_sessions: list = []
        self._in_flight: set[str] = set()
        self._snapshot: CalendarSnapshot = self._load_cache()
        self._last_error_at: dict[str, float] = {}
        self._last_attempt_key_fp: dict[str, str] = {}

    def _get_api_keys_list(self) -> list[str]:
        keys: list[str] = []
        if self._get_api_keys is not None:
            try:
                raw_list = self._get_api_keys() or []
            except Exception:
                raw_list = []
            for item in raw_list:
                k = _clean_str(item)
                if k and k not in keys:
                    keys.append(k)
        if not keys:
            try:
                k = _clean_str(self._get_api_key())
            except Exception:
                k = ""
            if k:
                keys.append(k)
        return keys

    def _scrub_secrets(self, text: str, secrets: list[str]) -> str:
        out = str(text or "")
        for s in secrets:
            out = _scrub_secret(out, s)
        return _scrub_secret(out, "")

    def _load_cache(self) -> CalendarSnapshot:
        try:
            raw = self.cache_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            snap = CalendarSnapshot.from_dict(data)
            snap.is_demo = False
            return snap
        except FileNotFoundError:
            return CalendarSnapshot()
        except Exception as exc:
            log.warning("calendar_cache.json unreadable (%s); starting empty", type(exc).__name__)
            return CalendarSnapshot()

    def _save_cache(self, snap: CalendarSnapshot) -> None:
        if snap.is_demo:
            return
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(self.cache_path, snap.to_dict())
        except Exception as exc:
            log.warning("could not save calendar_cache.json (%s)", type(exc).__name__)

    def _get_session(self):
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            import requests
            sess = requests.Session()
            sess.headers.update({
                "User-Agent": _USER_AGENT,
                "Accept": "application/json, text/plain, */*",
            })
            self._thread_local.session = sess
            with self._lock:
                self._all_sessions.append(sess)
        return sess

    def _http_get_json_ex(
        self,
        url: str,
        params: Optional[dict] = None,
        headers: Optional[dict[str, str]] = None,
        secret: str = "",
    ) -> tuple[Optional[object], str, int]:
        """Fetch JSON payload safely. Returns ``(payload, error_msg, status_code)`` without leaking secrets."""
        req_headers = {"User-Agent": _USER_AGENT}
        if headers:
            req_headers.update(headers)
        try:
            if self._fetcher is not None:
                resp = self._fetcher(url, params=params, headers=req_headers, timeout=_HTTP_TIMEOUT)
                if isinstance(resp, (dict, list)):
                    if isinstance(resp, dict) and resp.get("error"):
                        return None, _scrub_secret(f"Feed error: {resp.get('error')}", secret), 200
                    return resp, "", 200
                status = int(getattr(resp, "status_code", 200))
                if status in (401, 403):
                    return None, "Finnhub API key was rejected.", status
                if status == 429:
                    return None, "Rate limit reached; retrying later.", status
                if status != 200:
                    return None, f"Feed returned HTTP {status}.", status
                data = resp.json()
                if isinstance(data, dict) and data.get("error"):
                    return None, _scrub_secret(f"Feed error: {data.get('error')}", secret), status
                return data, "", status
            sess = self._get_session()
            resp = sess.get(url, params=params, headers=req_headers, timeout=_HTTP_TIMEOUT)
            status = int(getattr(resp, "status_code", 0))
            if status in (401, 403):
                return None, "Finnhub API key was rejected.", status
            if status == 429:
                return None, "Rate limit reached; retrying later.", status
            if status != 200:
                return None, f"Feed returned HTTP {status}.", status
            data = resp.json()
            if isinstance(data, dict) and data.get("error"):
                return None, _scrub_secret(f"Feed error: {data.get('error')}", secret), status
            return data, "", status
        except ValueError:
            return None, "Feed returned invalid JSON.", 0
        except Exception as exc:
            err_name = type(exc).__name__
            log.warning("calendar fetch failed (%s)", _scrub_secret(err_name, secret))
            return None, _scrub_secret(f"Could not reach feed ({err_name}).", secret), 0

    def _http_get_json(
        self,
        url: str,
        params: Optional[dict] = None,
        headers: Optional[dict[str, str]] = None,
        secret: str = "",
    ) -> tuple[Optional[object], str]:
        """Fetch JSON payload safely. Returns ``(payload, error_msg)`` without leaking secrets."""
        payload, err, _status = self._http_get_json_ex(
            url, params=params, headers=headers, secret=secret
        )
        return payload, err

    def _fetch_finnhub_with_failover(
        self,
        url: str,
        params: dict,
        keys: list[str],
    ) -> tuple[Optional[object], str]:
        """Try healthy Finnhub keys in order using X-Finnhub-Token header, failing over on 401/403/429."""
        last_err = ""
        for idx, k in enumerate(keys):
            payload, err, status = self._http_get_json_ex(
                url,
                params=params,
                headers={"X-Finnhub-Token": k},
                secret=k,
            )
            if not err:
                return payload, ""
            last_err = self._scrub_secrets(err, keys)
            if status in (401, 403, 429) and idx + 1 < len(keys):
                continue
            break
        return None, last_err

    def _needs_refresh(
        self,
        feed_name: str,
        fetched_at: Optional[str],
        error_msg: str,
        ttl_s: float,
        *,
        key_fp: str,
        now_utc: datetime,
        now_mono: float,
        force: bool,
    ) -> bool:
        if force:
            return True
        if (
            feed_name in ("earnings", "us_ipos")
            and feed_name in self._last_attempt_key_fp
            and (bool(error_msg) or not fetched_at)
        ):
            if key_fp != self._last_attempt_key_fp[feed_name]:
                return True
        if error_msg:
            err_at = self._last_error_at.get(feed_name)
            if err_at is None:
                return True
            return (now_mono - err_at) >= ERROR_RETRY_S
        if not fetched_at:
            return True
        dt = _parse_iso_utc(fetched_at)
        if dt is None:
            return True
        age_s = (now_utc - dt).total_seconds()
        return age_s >= ttl_s

    def needs_any_refresh(
        self,
        today_et: date,
        today_in: Optional[date] = None,
        *,
        now: Optional[datetime] = None,
    ) -> bool:
        """Read-only check: True if any non-in-flight feed is stale or needs retry."""
        _ = today_et, today_in
        keys = self._get_api_keys_list()
        key_fp = _key_fingerprint("\n".join(sorted(set(keys)))) if keys else ""
        now_utc = now if now is not None else datetime.now(timezone.utc)
        now_mono = time.monotonic()
        with self._lock:
            snap = self._snapshot
            if "earnings" not in self._in_flight and self._needs_refresh(
                "earnings", snap.earnings_fetched_at, snap.earnings_error, EARNINGS_TTL_S,
                key_fp=key_fp, now_utc=now_utc, now_mono=now_mono, force=False,
            ):
                return True
            if "us_ipos" not in self._in_flight and self._needs_refresh(
                "us_ipos", snap.us_ipos_fetched_at, snap.us_ipos_error, US_IPO_TTL_S,
                key_fp=key_fp, now_utc=now_utc, now_mono=now_mono, force=False,
            ):
                return True
            if "in_ipos" not in self._in_flight and self._needs_refresh(
                "in_ipos", snap.in_ipos_fetched_at, snap.in_ipos_error, INDIA_IPO_TTL_S,
                key_fp="", now_utc=now_utc, now_mono=now_mono, force=False,
            ):
                return True
        return False

    def get_snapshot(self) -> CalendarSnapshot:
        with self._lock:
            s = self._snapshot
            return CalendarSnapshot(
                earnings=list(s.earnings),
                us_ipos=list(s.us_ipos),
                in_ipos=list(s.in_ipos),
                earnings_fetched_at=s.earnings_fetched_at,
                us_ipos_fetched_at=s.us_ipos_fetched_at,
                in_ipos_fetched_at=s.in_ipos_fetched_at,
                earnings_error=s.earnings_error,
                us_ipos_error=s.us_ipos_error,
                in_ipos_error=s.in_ipos_error,
                is_demo=s.is_demo,
            )

    def refresh(
        self,
        today: date,
        *,
        today_in: Optional[date] = None,
        force: bool = False,
        demo: bool = False,
        allow_network: bool = True,
    ) -> CalendarSnapshot:
        """Refresh stale calendar feeds outside the lock and save atomically."""
        if demo:
            return build_demo_calendar(today)
        if not allow_network:
            return self.get_snapshot()

        eff_today_in = today_in if today_in is not None else today
        keys = self._get_api_keys_list()
        has_key = bool(keys)
        key_fp = _key_fingerprint("\n".join(sorted(set(keys)))) if keys else ""
        now_utc = datetime.now(timezone.utc)
        now_mono = time.monotonic()

        with self._lock:
            snap = self._snapshot
            want_earnings = ("earnings" not in self._in_flight) and self._needs_refresh(
                "earnings", snap.earnings_fetched_at, snap.earnings_error, EARNINGS_TTL_S,
                key_fp=key_fp, now_utc=now_utc, now_mono=now_mono, force=force,
            )
            want_us_ipos = ("us_ipos" not in self._in_flight) and self._needs_refresh(
                "us_ipos", snap.us_ipos_fetched_at, snap.us_ipos_error, US_IPO_TTL_S,
                key_fp=key_fp, now_utc=now_utc, now_mono=now_mono, force=force,
            )
            want_in_ipos = ("in_ipos" not in self._in_flight) and self._needs_refresh(
                "in_ipos", snap.in_ipos_fetched_at, snap.in_ipos_error, INDIA_IPO_TTL_S,
                key_fp="", now_utc=now_utc, now_mono=now_mono, force=force,
            )
            claimed: list[str] = []
            if want_earnings:
                self._in_flight.add("earnings")
                claimed.append("earnings")
            if want_us_ipos:
                self._in_flight.add("us_ipos")
                claimed.append("us_ipos")
            if want_in_ipos:
                self._in_flight.add("in_ipos")
                claimed.append("in_ipos")

        if not claimed:
            return self.get_snapshot()

        # Perform network calls outside self._lock so UI reads stay instantaneous.
        earn_res = None
        us_res = None
        in_res = None
        now_s = now_utc.isoformat(timespec="seconds")

        try:
            if want_earnings:
                if not has_key:
                    earn_res = (None, _NO_KEY_EARNINGS_MSG, "")
                else:
                    params = {
                        "from": (today - timedelta(days=7)).isoformat(),
                        "to": (today + timedelta(days=35)).isoformat(),
                    }
                    payload, err = self._fetch_finnhub_with_failover(FINNHUB_EARNINGS_URL, params, keys)
                    if err:
                        earn_res = (None, self._scrub_secrets(err, keys), key_fp)
                    else:
                        earn_res = (_parse_finnhub_earnings(payload), "", key_fp)

            if want_us_ipos:
                if not has_key:
                    us_res = (None, _NO_KEY_US_IPO_MSG, "")
                else:
                    params = {
                        "from": (today - timedelta(days=7)).isoformat(),
                        "to": (today + timedelta(days=60)).isoformat(),
                    }
                    payload, err = self._fetch_finnhub_with_failover(FINNHUB_IPO_URL, params, keys)
                    if err:
                        us_res = (None, self._scrub_secrets(err, keys), key_fp)
                    else:
                        us_res = (_parse_finnhub_ipos(payload), "", key_fp)

            if want_in_ipos:
                payload, err = self._http_get_json(THEIPOLIST_URL)
                items = _parse_theipolist_ipos(payload, eff_today_in) if not err else []
                if items:
                    in_res = (items, "")
                else:
                    fb_payload, fb_err = self._http_get_json(IPOS_MARKETS_URL)
                    fb_items = _parse_ipos_markets_ipos(fb_payload, eff_today_in) if not fb_err else []
                    if fb_items:
                        in_res = (fb_items, "")
                    elif err == "" and fb_err == "":
                        in_res = ([], "")
                    else:
                        msg = fb_err or err or "Could not load India IPO calendar."
                        in_res = (None, msg)

            changed = False
            done_mono = time.monotonic()
            with self._lock:
                cur = self._snapshot
                if earn_res is not None:
                    items, err, used_fp = earn_res
                    self._last_attempt_key_fp["earnings"] = used_fp
                    if err:
                        cur.earnings_error = err
                        self._last_error_at["earnings"] = done_mono
                    else:
                        cur.earnings = items or []
                        cur.earnings_fetched_at = now_s
                        cur.earnings_error = ""
                        self._last_error_at.pop("earnings", None)
                    changed = True

                if us_res is not None:
                    items, err, used_fp = us_res
                    self._last_attempt_key_fp["us_ipos"] = used_fp
                    if err:
                        cur.us_ipos_error = err
                        self._last_error_at["us_ipos"] = done_mono
                    else:
                        cur.us_ipos = items or []
                        cur.us_ipos_fetched_at = now_s
                        cur.us_ipos_error = ""
                        self._last_error_at.pop("us_ipos", None)
                    changed = True

                if in_res is not None:
                    items, err = in_res
                    if err:
                        cur.in_ipos_error = err
                        self._last_error_at["in_ipos"] = done_mono
                    else:
                        cur.in_ipos = items or []
                        cur.in_ipos_fetched_at = now_s
                        cur.in_ipos_error = ""
                        self._last_error_at.pop("in_ipos", None)
                    changed = True

                if changed:
                    self._save_cache(cur)
        finally:
            with self._lock:
                for feed in claimed:
                    self._in_flight.discard(feed)
        return self.get_snapshot()

    def close(self) -> None:
        with self._lock:
            sessions = list(self._all_sessions)
            self._all_sessions.clear()
        if hasattr(self._thread_local, "session"):
            self._thread_local.session = None
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass
