"""Fast hybrid US stock/ETF ticker & company-name search (local index + zero-key Yahoo Finance)."""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence

from models import clean_company_name

log = logging.getLogger("saw.search")

YAHOO_SEARCH_URL = "https://query2.finance.yahoo.com/v1/finance/search"
_YAHOO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
}

US_EXCHANGE_LABELS: dict[str, str] = {
    "NMS": "NASDAQ",
    "NGM": "NASDAQ",
    "NCM": "NASDAQ",
    "NAS": "NASDAQ",
    "NYQ": "NYSE",
    "NYS": "NYSE",
    "ASE": "AMEX",
    "PCX": "ARCA",
    "BTS": "ARCA",
}

_SHARE_CLASS_HYPHEN_RE = re.compile(r"^(?=[A-Z0-9]*[A-Z])([A-Z0-9]{1,5})-([A-C])$")
_CLEAN_US_SYMBOL_RE = re.compile(r"^(?=[A-Z0-9]*[A-Z])[A-Z0-9]{1,5}(?:\.[A-C])?$")
_WORD_SPLIT_RE = re.compile(r"[^a-z0-9]+")

_CACHE_TTL_S = 300.0
_NEG_CACHE_TTL_S = 45.0
_YAHOO_429_COOLDOWN_S = 60.0
_CACHE_MAX_ENTRIES = 64
_cache_lock = threading.Lock()
_yahoo_cache: dict[str, tuple[float, list["SymbolSuggestion"]]] = {}
_yahoo_429_until = 0.0
_session_lock = threading.Lock()
_shared_session = None


@dataclass(frozen=True)
class SymbolSuggestion:
    symbol: str
    name: str
    exchange: str = ""
    source: str = "local"   # local | yahoo | finnhub


# Curated popular US stocks & ETFs covering every letter A-Z (~260 symbols) for 0ms offline/1-letter search.
LOCAL_US_SYMBOLS: tuple[tuple[str, str, str], ...] = (
    # Popular mega-caps & retail favorites (ordered by prominence for ties)
    ("AAPL", "Apple", "NASDAQ"),
    ("MSFT", "Microsoft", "NASDAQ"),
    ("NVDA", "NVIDIA", "NASDAQ"),
    ("GOOGL", "Alphabet (Google) Class A", "NASDAQ"),
    ("GOOG", "Alphabet (Google) Class C", "NASDAQ"),
    ("AMZN", "Amazon", "NASDAQ"),
    ("META", "Meta Platforms", "NASDAQ"),
    ("TSLA", "Tesla", "NASDAQ"),
    ("AVGO", "Broadcom", "NASDAQ"),
    ("BRK.B", "Berkshire Hathaway Class B", "NYSE"),
    ("BRK.A", "Berkshire Hathaway Class A", "NYSE"),
    ("AMD", "Advanced Micro Devices", "NASDAQ"),
    ("NFLX", "Netflix", "NASDAQ"),
    ("ORCL", "Oracle", "NYSE"),
    ("O", "Realty Income", "NYSE"),
    ("TTWO", "Take-Two Interactive", "NASDAQ"),
    ("HOOD", "Robinhood Markets", "NASDAQ"),
    ("SOFI", "SoFi Technologies", "NASDAQ"),
    ("RDDT", "Reddit", "NYSE"),
    ("PLTR", "Palantir Technologies", "NASDAQ"),
    ("JPM", "JPMorgan Chase", "NYSE"),
    ("V", "Visa", "NYSE"),
    ("MA", "Mastercard", "NYSE"),
    ("LLY", "Eli Lilly", "NYSE"),
    ("UNH", "UnitedHealth Group", "NYSE"),
    ("WMT", "Walmart", "NYSE"),
    ("COST", "Costco Wholesale", "NASDAQ"),
    ("HD", "Home Depot", "NYSE"),
    ("XOM", "Exxon Mobil", "NYSE"),
    ("CVX", "Chevron", "NYSE"),
    ("SPY", "SPDR S&P 500 ETF", "ARCA"),
    ("QQQ", "Invesco QQQ Trust", "NASDAQ"),
    ("VOO", "Vanguard S&P 500 ETF", "ARCA"),
    ("VTI", "Vanguard Total Stock Market ETF", "ARCA"),
    # A
    ("ABBV", "AbbVie", "NYSE"),
    ("ABNB", "Airbnb", "NASDAQ"),
    ("ABT", "Abbott Laboratories", "NYSE"),
    ("ACN", "Accenture", "NYSE"),
    ("ADBE", "Adobe", "NASDAQ"),
    ("ADI", "Analog Devices", "NASDAQ"),
    ("ADP", "ADP", "NASDAQ"),
    ("AEP", "American Electric Power", "NASDAQ"),
    ("AFL", "Aflac", "NYSE"),
    ("AFRM", "Affirm Holdings", "NASDAQ"),
    ("AI", "C3.ai", "NYSE"),
    ("AIG", "American International Group", "NYSE"),
    ("AMAT", "Applied Materials", "NASDAQ"),
    ("AMC", "AMC Entertainment", "NYSE"),
    ("AMGN", "Amgen", "NASDAQ"),
    ("AMT", "American Tower", "NYSE"),
    ("ANET", "Arista Networks", "NYSE"),
    ("AON", "Aon", "NYSE"),
    ("APD", "Air Products", "NYSE"),
    ("APP", "AppLovin", "NASDAQ"),
    ("ARM", "Arm Holdings", "NASDAQ"),
    ("ASML", "ASML Holding", "NASDAQ"),
    ("ASTS", "AST SpaceMobile", "NASDAQ"),
    ("AXON", "Axon Enterprise", "NASDAQ"),
    ("AXP", "American Express", "NYSE"),
    ("AZN", "AstraZeneca", "NASDAQ"),
    # B
    ("BA", "Boeing", "NYSE"),
    ("BABA", "Alibaba Group", "NYSE"),
    ("BAC", "Bank of America", "NYSE"),
    ("BDX", "Becton Dickinson", "NYSE"),
    ("BF.B", "Brown-Forman Class B", "NYSE"),
    ("BIIB", "Biogen", "NASDAQ"),
    ("BK", "BNY Mellon", "NYSE"),
    ("BKNG", "Booking Holdings", "NASDAQ"),
    ("BLK", "BlackRock", "NYSE"),
    ("BMY", "Bristol Myers Squibb", "NYSE"),
    ("BP", "BP", "NYSE"),
    ("BSX", "Boston Scientific", "NYSE"),
    ("BX", "Blackstone", "NYSE"),
    # C
    ("C", "Citigroup", "NYSE"),
    ("CAT", "Caterpillar", "NYSE"),
    ("CB", "Chubb", "NYSE"),
    ("CCI", "Crown Castle", "NYSE"),
    ("CCL", "Carnival", "NYSE"),
    ("CDNS", "Cadence Design Systems", "NASDAQ"),
    ("CEG", "Constellation Energy", "NASDAQ"),
    ("CHTR", "Charter Communications", "NASDAQ"),
    ("CI", "Cigna Group", "NYSE"),
    ("CL", "Colgate-Palmolive", "NYSE"),
    ("CMCSA", "Comcast", "NASDAQ"),
    ("CME", "CME Group", "NASDAQ"),
    ("CMG", "Chipotle Mexican Grill", "NYSE"),
    ("COF", "Capital One", "NYSE"),
    ("COIN", "Coinbase Global", "NASDAQ"),
    ("COP", "ConocoPhillips", "NYSE"),
    ("CRM", "Salesforce", "NYSE"),
    ("CRWD", "CrowdStrike", "NASDAQ"),
    ("CSCO", "Cisco Systems", "NASDAQ"),
    ("CSX", "CSX", "NASDAQ"),
    ("CVS", "CVS Health", "NYSE"),
    # D
    ("DAL", "Delta Air Lines", "NYSE"),
    ("DASH", "DoorDash", "NASDAQ"),
    ("DDOG", "Datadog", "NASDAQ"),
    ("DE", "Deere & Company", "NYSE"),
    ("DELL", "Dell Technologies", "NYSE"),
    ("DHR", "Danaher", "NYSE"),
    ("DIA", "SPDR Dow Jones ETF", "ARCA"),
    ("DIS", "Walt Disney", "NYSE"),
    ("DKNG", "DraftKings", "NASDAQ"),
    ("DOCU", "DocuSign", "NASDAQ"),
    ("DUK", "Duke Energy", "NYSE"),
    ("DUOL", "Duolingo", "NASDAQ"),
    ("DVN", "Devon Energy", "NYSE"),
    # E
    ("EA", "Electronic Arts", "NASDAQ"),
    ("EBAY", "eBay", "NASDAQ"),
    ("ELV", "Elevance Health", "NYSE"),
    ("EMR", "Emerson Electric", "NYSE"),
    ("ENPH", "Enphase Energy", "NASDAQ"),
    ("EOG", "EOG Resources", "NYSE"),
    ("EQIX", "Equinix", "NASDAQ"),
    ("ETN", "Eaton", "NYSE"),
    ("ETSY", "Etsy", "NASDAQ"),
    ("EW", "Edwards Lifesciences", "NYSE"),
    # F
    ("F", "Ford Motor", "NYSE"),
    ("FAST", "Fastenal", "NASDAQ"),
    ("FCX", "Freeport-McMoRan", "NYSE"),
    ("FDX", "FedEx", "NYSE"),
    ("FI", "Fiserv", "NYSE"),
    ("FICO", "Fair Isaac", "NYSE"),
    ("FIS", "Fidelity National Information", "NYSE"),
    ("FSLR", "First Solar", "NASDAQ"),
    ("FTNT", "Fortinet", "NASDAQ"),
    # G
    ("GD", "General Dynamics", "NYSE"),
    ("GE", "GE Aerospace", "NYSE"),
    ("GEV", "GE Vernova", "NYSE"),
    ("GILD", "Gilead Sciences", "NASDAQ"),
    ("GLD", "SPDR Gold Shares", "ARCA"),
    ("GM", "General Motors", "NYSE"),
    ("GME", "GameStop", "NYSE"),
    ("GS", "Goldman Sachs", "NYSE"),
    # H
    ("HAL", "Halliburton", "NYSE"),
    ("HCA", "HCA Healthcare", "NYSE"),
    ("HLT", "Hilton Worldwide", "NYSE"),
    ("HMC", "Honda Motor", "NYSE"),
    ("HON", "Honeywell", "NASDAQ"),
    ("HPE", "Hewlett Packard Enterprise", "NYSE"),
    ("HPQ", "HP", "NYSE"),
    ("HSY", "Hershey", "NYSE"),
    ("HUM", "Humana", "NYSE"),
    # I
    ("IBIT", "iShares Bitcoin Trust", "NASDAQ"),
    ("IBM", "IBM", "NYSE"),
    ("ICE", "Intercontinental Exchange", "NYSE"),
    ("INTC", "Intel", "NASDAQ"),
    ("INTU", "Intuit", "NASDAQ"),
    ("IONQ", "IonQ", "NYSE"),
    ("ISRG", "Intuitive Surgical", "NASDAQ"),
    ("IWM", "iShares Russell 2000 ETF", "ARCA"),
    # J
    ("JNJ", "Johnson & Johnson", "NYSE"),
    ("JBLU", "JetBlue Airways", "NASDAQ"),
    ("JD", "JD.com", "NASDAQ"),
    # K
    ("KDP", "Keurig Dr Pepper", "NASDAQ"),
    ("KEY", "KeyCorp", "NYSE"),
    ("KHC", "Kraft Heinz", "NASDAQ"),
    ("KKR", "KKR", "NYSE"),
    ("KLAC", "KLA", "NASDAQ"),
    ("KMB", "Kimberly-Clark", "NYSE"),
    ("KMI", "Kinder Morgan", "NYSE"),
    ("KO", "Coca-Cola", "NYSE"),
    ("KR", "Kroger", "NYSE"),
    # L
    ("LCID", "Lucid Group", "NASDAQ"),
    ("LEN", "Lennar", "NYSE"),
    ("LIN", "Linde", "NASDAQ"),
    ("LMT", "Lockheed Martin", "NYSE"),
    ("LOW", "Lowe's", "NYSE"),
    ("LRCX", "Lam Research", "NASDAQ"),
    ("LULU", "Lululemon Athletica", "NASDAQ"),
    ("LUV", "Southwest Airlines", "NYSE"),
    ("LVS", "Las Vegas Sands", "NYSE"),
    ("LYFT", "Lyft", "NASDAQ"),
    # M
    ("MAR", "Marriott International", "NASDAQ"),
    ("MCD", "McDonald's", "NYSE"),
    ("MCHP", "Microchip Technology", "NASDAQ"),
    ("MCO", "Moody's", "NYSE"),
    ("MDLZ", "Mondelez International", "NASDAQ"),
    ("MDT", "Medtronic", "NYSE"),
    ("MELI", "MercadoLibre", "NASDAQ"),
    ("MET", "MetLife", "NYSE"),
    ("MGM", "MGM Resorts", "NYSE"),
    ("MMM", "3M", "NYSE"),
    ("MNST", "Monster Beverage", "NASDAQ"),
    ("MO", "Altria Group", "NYSE"),
    ("MRK", "Merck", "NYSE"),
    ("MRNA", "Moderna", "NASDAQ"),
    ("MRVL", "Marvell Technology", "NASDAQ"),
    ("MS", "Morgan Stanley", "NYSE"),
    ("MSCI", "MSCI", "NYSE"),
    ("MSTR", "Strategy (MicroStrategy)", "NASDAQ"),
    ("MU", "Micron Technology", "NASDAQ"),
    # N
    ("NEE", "NextEra Energy", "NYSE"),
    ("NEM", "Newmont", "NYSE"),
    ("NET", "Cloudflare", "NYSE"),
    ("NKE", "Nike", "NYSE"),
    ("NOC", "Northrop Grumman", "NYSE"),
    ("NOW", "ServiceNow", "NYSE"),
    ("NSC", "Norfolk Southern", "NYSE"),
    ("NU", "Nu Holdings", "NYSE"),
    ("NVO", "Novo Nordisk", "NYSE"),
    ("NXPI", "NXP Semiconductors", "NASDAQ"),
    # O (comprehensive single-letter coverage)
    ("OXY", "Occidental Petroleum", "NYSE"),
    ("ON", "ON Semiconductor", "NASDAQ"),
    ("OKTA", "Okta", "NASDAQ"),
    ("ORLY", "O'Reilly Automotive", "NASDAQ"),
    ("ODFL", "Old Dominion Freight Line", "NASDAQ"),
    ("OPEN", "Opendoor Technologies", "NASDAQ"),
    ("OTIS", "Otis Worldwide", "NYSE"),
    ("OMC", "Omnicom Group", "NYSE"),
    ("OKE", "ONEOK", "NYSE"),
    ("OKLO", "Oklo", "NYSE"),
    ("ONON", "On Holding", "NYSE"),
    # P
    ("PANW", "Palo Alto Networks", "NASDAQ"),
    ("PATH", "UiPath", "NYSE"),
    ("PDD", "PDD Holdings", "NASDAQ"),
    ("PEP", "PepsiCo", "NASDAQ"),
    ("PFE", "Pfizer", "NYSE"),
    ("PG", "Procter & Gamble", "NYSE"),
    ("PGR", "Progressive", "NYSE"),
    ("PH", "Parker-Hannifin", "NYSE"),
    ("PINS", "Pinterest", "NYSE"),
    ("PM", "Philip Morris International", "NYSE"),
    ("PNC", "PNC Financial", "NYSE"),
    ("PYPL", "PayPal", "NASDAQ"),
    # Q
    ("QCOM", "Qualcomm", "NASDAQ"),
    ("QLD", "ProShares Ultra QQQ", "ARCA"),
    ("QS", "QuantumScape", "NYSE"),
    # R
    ("RBLX", "Roblox", "NYSE"),
    ("RCL", "Royal Caribbean", "NYSE"),
    ("REGN", "Regeneron Pharmaceuticals", "NASDAQ"),
    ("RGTI", "Rigetti Computing", "NASDAQ"),
    ("RIVN", "Rivian Automotive", "NASDAQ"),
    ("RKT", "Rocket Companies", "NYSE"),
    ("ROKU", "Roku", "NASDAQ"),
    ("ROP", "Roper Technologies", "NASDAQ"),
    ("ROST", "Ross Stores", "NASDAQ"),
    ("RTX", "RTX", "NYSE"),
    # S
    ("SAP", "SAP", "NYSE"),
    ("SBUX", "Starbucks", "NASDAQ"),
    ("SCHD", "Schwab U.S. Dividend Equity ETF", "ARCA"),
    ("SCHW", "Charles Schwab", "NYSE"),
    ("SE", "Sea Limited", "NYSE"),
    ("SHOP", "Shopify", "NYSE"),
    ("SHW", "Sherwin-Williams", "NYSE"),
    ("SIRI", "Sirius XM", "NASDAQ"),
    ("SLB", "SLB", "NYSE"),
    ("SMCI", "Super Micro Computer", "NASDAQ"),
    ("SMH", "VanEck Semiconductor ETF", "NASDAQ"),
    ("SNAP", "Snap", "NYSE"),
    ("SNOW", "Snowflake", "NYSE"),
    ("SO", "Southern Company", "NYSE"),
    ("SONY", "Sony Group", "NYSE"),
    ("SOXL", "Direxion Daily Semiconductor Bull 3X", "ARCA"),
    ("SPGI", "S&P Global", "NYSE"),
    ("SPOT", "Spotify", "NYSE"),
    ("SYK", "Stryker", "NYSE"),
    # T
    ("T", "AT&T", "NYSE"),
    ("TEAM", "Atlassian", "NASDAQ"),
    ("TGT", "Target", "NYSE"),
    ("TJX", "TJX Companies", "NYSE"),
    ("TLT", "iShares 20+ Year Treasury Bond ETF", "NASDAQ"),
    ("TM", "Toyota Motor", "NYSE"),
    ("TMO", "Thermo Fisher Scientific", "NYSE"),
    ("TMUS", "T-Mobile US", "NASDAQ"),
    ("TQQQ", "ProShares UltraPro QQQ", "NASDAQ"),
    ("TRV", "Travelers", "NYSE"),
    ("TSM", "Taiwan Semiconductor (TSMC)", "NYSE"),
    ("TXN", "Texas Instruments", "NASDAQ"),
    # U
    ("U", "Unity Software", "NYSE"),
    ("UAL", "United Airlines", "NASDAQ"),
    ("UBER", "Uber Technologies", "NYSE"),
    ("UL", "Unilever", "NYSE"),
    ("UNP", "Union Pacific", "NYSE"),
    ("UPS", "UPS", "NYSE"),
    ("URI", "United Rentals", "NYSE"),
    ("USB", "U.S. Bancorp", "NYSE"),
    # V
    ("VALE", "Vale", "NYSE"),
    ("VEEV", "Veeva Systems", "NYSE"),
    ("VLO", "Valero Energy", "NYSE"),
    ("VRTX", "Vertex Pharmaceuticals", "NASDAQ"),
    ("VST", "Vistra", "NYSE"),
    ("VXUS", "Vanguard Total International ETF", "NASDAQ"),
    ("VZ", "Verizon", "NYSE"),
    # W
    ("WBD", "Warner Bros. Discovery", "NASDAQ"),
    ("WDAY", "Workday", "NASDAQ"),
    ("WFC", "Wells Fargo", "NYSE"),
    ("WM", "Waste Management", "NYSE"),
    ("WPM", "Wheaton Precious Metals", "NYSE"),
    ("WYNN", "Wynn Resorts", "NASDAQ"),
    # X
    ("XBI", "SPDR S&P Biotech ETF", "ARCA"),
    ("XLC", "Communication Services Select ETF", "ARCA"),
    ("XLE", "Energy Select Sector SPDR ETF", "ARCA"),
    ("XLF", "Financial Select Sector SPDR ETF", "ARCA"),
    ("XLI", "Industrial Select Sector SPDR ETF", "ARCA"),
    ("XLK", "Technology Select Sector SPDR ETF", "ARCA"),
    ("XLV", "Health Care Select Sector SPDR ETF", "ARCA"),
    ("XYZ", "Block (Square)", "NYSE"),
    # Y
    ("YUM", "Yum! Brands", "NYSE"),
    # Z
    ("Z", "Zillow Group Class C", "NASDAQ"),
    ("ZM", "Zoom Communications", "NASDAQ"),
    ("ZS", "Zscaler", "NASDAQ"),
    ("ZTS", "Zoetis", "NYSE"),
)

_LOCAL_SYMBOLS_SET = {sym for sym, _name, _ex in LOCAL_US_SYMBOLS}


def normalize_us_symbol(raw: str) -> str:
    """Normalize a US stock/ETF ticker (e.g. BRK-B -> BRK.B) and reject foreign/preferred symbols."""
    sym = str(raw or "").strip().upper()
    if not sym:
        return ""
    m = _SHARE_CLASS_HYPHEN_RE.match(sym)
    if m:
        sym = f"{m.group(1)}.{m.group(2)}"
    if not _CLEAN_US_SYMBOL_RE.match(sym):
        return ""
    return sym


def _tokens(text: str) -> list[str]:
    return [tok for tok in _WORD_SPLIT_RE.split(text.lower()) if tok]


def _match_tier(q_up: str, q_lo: str, q_compact: str, q_words: list[str], sym: str, name: str) -> Optional[int]:
    """Return match quality tier (0 = best) or None when the candidate does not match."""
    name_lo = (name or "").lower()
    name_compact = " ".join(_tokens(name_lo))
    if sym == q_up:
        return 0
    if sym.startswith(q_up):
        return 1
    if name_lo.startswith(q_lo) or (q_compact and name_compact.startswith(q_compact)):
        return 2
    if q_words:
        word_pool = _tokens(name_lo) + [sym.lower()]
        if all(any(w.startswith(qw) for w in word_pool) for qw in q_words):
            return 3
    if len(q_lo) >= 2 and (q_lo in sym.lower() or q_lo in name_lo or (q_compact and q_compact in name_compact)):
        return 4
    return None


def search_local(
    query: str,
    *,
    limit: int = 7,
    extra_entries: Iterable[tuple[str, str, str]] = (),
) -> list[SymbolSuggestion]:
    """Instant 0ms search over curated US symbols (+ optional provider symbols)."""
    q = str(query or "").strip()
    if not q or limit <= 0:
        return []
    q_up = q.upper()
    q_norm = normalize_us_symbol(q_up) or q_up
    q_lo = q.lower()
    q_words = _tokens(q_lo)
    q_compact = " ".join(q_words)

    ranked: list[tuple[int, int, SymbolSuggestion]] = []
    seen: set[str] = set()
    idx = 0
    for source_seq in (LOCAL_US_SYMBOLS, tuple(extra_entries)):
        for raw_sym, name, exch in source_seq:
            sym = str(raw_sym or "").strip().upper()
            if not sym or sym in seen:
                continue
            tier = _match_tier(q_norm, q_lo, q_compact, q_words, sym, name)
            if tier is None:
                idx += 1
                continue
            seen.add(sym)
            ranked.append((tier, idx, SymbolSuggestion(symbol=sym, name=name, exchange=exch, source="local")))
            idx += 1
    ranked.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in ranked[:limit]]


_PAREN_ALIAS_RE = re.compile(r"\(([^)]+)\)")
_SHARE_CLASS_SUFFIX_RE = re.compile(r"\bclass\s+[a-z]\b", re.IGNORECASE)
_CORP_SUFFIXES = frozenset({
    "inc", "corp", "corporation", "co", "company", "ltd", "limited",
    "plc", "llc", "lp", "holdings", "group",
})


def _strip_corp_suffixes(words: list[str]) -> list[str]:
    out = list(words)
    while len(out) > 1 and out[-1] in _CORP_SUFFIXES:
        out.pop()
    return out


def _company_base_key(name: str) -> str:
    stripped = _SHARE_CLASS_SUFFIX_RE.sub("", _PAREN_ALIAS_RE.sub("", name))
    return " ".join(_strip_corp_suffixes(_tokens(stripped)))


def resolve_company_name_local(
    raw: str,
    *,
    extra_symbols: Iterable[str] = (),
) -> Optional[SymbolSuggestion]:
    """Resolve a company name (including short 4-5 letter names like 'apple', 'nike', 'ford',
    'zoom', 'visa') to its primary US ticker without hijacking valid/unknown exact tickers."""
    q = str(raw or "").strip()
    if not q:
        return None
    known_tickers = set(_LOCAL_SYMBOLS_SET)
    for s in extra_symbols:
        su = str(s or "").strip().upper()
        if su:
            known_tickers.add(su)
    q_up = q.upper()
    q_norm = normalize_us_symbol(q_up)
    if q_up in known_tickers or (q_norm and q_norm in known_tickers):
        return None

    q_words = _tokens(q)
    q_compact = " ".join(q_words)
    if not q_compact:
        return None
    q_stripped = " ".join(_strip_corp_suffixes(q_words))

    # Do not hijack ALL-CAPS valid US tickers outside the catalog (e.g. SEA, HP, HOME, CROWN, ROSS, BANK.A, BANK-A).
    if q.isupper() and (
        (len(q_words) == 1 and _CLEAN_US_SYMBOL_RE.match(q))
        or (("." in q or "-" in q) and q_norm)
    ):
        return None

    # 1. Exact normalized company name match (e.g., "apple", "apple inc", "tesla", "oracle", "nike").
    for sym, name, exch in LOCAL_US_SYMBOLS:
        name_words = _tokens(name)
        name_compact = " ".join(name_words)
        name_stripped = " ".join(_strip_corp_suffixes(name_words))
        if name_compact == q_compact or name_stripped == q_stripped:
            return SymbolSuggestion(symbol=sym, name=name, exchange=exch, source="local")

    # 2. Unambiguous single-word brand / alias match (len >= 4 so tickers like "APP"/"ON" stay safe).
    if len(q_words) == 1 and len(q_compact) >= 4:
        matches: list[SymbolSuggestion] = []
        for sym, name, exch in LOCAL_US_SYMBOLS:
            base_name = _PAREN_ALIAS_RE.sub("", name).strip()
            base_words = _tokens(base_name)
            first_word = base_words[0] if base_words else ""
            alias_tokens: list[str] = []
            for grp in _PAREN_ALIAS_RE.findall(name):
                alias_tokens.extend(_tokens(grp))
            if q_compact == first_word or q_compact in alias_tokens:
                matches.append(SymbolSuggestion(symbol=sym, name=name, exchange=exch, source="local"))
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1 and len({_company_base_key(m.name) for m in matches}) == 1:
            return matches[0]
        if matches:
            return None

    # 3. Multi-word query fallback (e.g., "take two" -> TTWO, "berkshire hathaway" -> BRK.B).
    if len(q_words) >= 2:
        hits = search_local(q, limit=1)
        if hits:
            h = hits[0]
            tier = _match_tier(q_norm or q_up, q.lower(), q_compact, q_words, h.symbol, h.name)
            if tier is not None and tier <= 3:
                return h
    return None


def _get_shared_session():
    global _shared_session
    with _session_lock:
        if _shared_session is None:
            import requests
            sess = requests.Session()
            sess.headers.update(_YAHOO_HEADERS)
            _shared_session = sess
        return _shared_session


def clear_search_cache() -> None:
    """Clear the in-memory Yahoo symbol search cache, 429 cooldown, and pooled session."""
    global _yahoo_429_until, _shared_session
    with _cache_lock:
        _yahoo_cache.clear()
        _yahoo_429_until = 0.0
    with _session_lock:
        sess = _shared_session
        _shared_session = None
    if sess is not None:
        try:
            sess.close()
        except Exception:
            pass


def _parse_yahoo_search_payload(payload: object, limit: int) -> list[SymbolSuggestion]:
    if not isinstance(payload, dict):
        return []
    quotes = payload.get("quotes")
    if not isinstance(quotes, list):
        return []
    out: list[SymbolSuggestion] = []
    seen: set[str] = set()
    for item in quotes:
        if not isinstance(item, dict):
            continue
        qtype = str(item.get("quoteType") or "").upper()
        if qtype not in ("EQUITY", "ETF"):
            continue
        ex_code = str(item.get("exchange") or "").upper()
        ex_label = US_EXCHANGE_LABELS.get(ex_code)
        if not ex_label:
            continue
        sym = normalize_us_symbol(str(item.get("symbol") or ""))
        if not sym or sym in seen:
            continue
        raw_name = item.get("shortname") or item.get("longname") or sym
        name = clean_company_name(str(raw_name)) or str(raw_name).strip() or sym
        seen.add(sym)
        out.append(SymbolSuggestion(symbol=sym, name=name, exchange=ex_label, source="yahoo"))
        if len(out) >= limit:
            break
    return out


def search_yahoo_symbols(
    query: str,
    *,
    limit: int = 8,
    session=None,
    timeout: float = 4.0,
    use_cache: bool = True,
) -> list[SymbolSuggestion]:
    """Query Yahoo Finance's zero-key search endpoint filtered to US equities & ETFs. Never raises."""
    global _yahoo_429_until
    q = str(query or "").strip()
    if len(q) < 2 or limit <= 0:
        return []
    cache_key = q.lower()
    now_m = time.monotonic()
    with _cache_lock:
        if now_m < _yahoo_429_until:
            return []
        if use_cache:
            hit = _yahoo_cache.get(cache_key)
            if hit is not None:
                ttl = _CACHE_TTL_S if hit[1] else _NEG_CACHE_TTL_S
                if (now_m - hit[0]) < ttl:
                    return list(hit[1][:limit])

    sess = session
    if sess is None:
        try:
            sess = _get_shared_session()
        except Exception:
            return []
    try:
        resp = sess.get(
            YAHOO_SEARCH_URL,
            params={"q": q, "quotesCount": max(12, limit * 2), "newsCount": 0},
            headers=_YAHOO_HEADERS,
            timeout=timeout,
        )
        status = int(getattr(resp, "status_code", 0) or 0)
        if status == 429:
            with _cache_lock:
                _yahoo_429_until = time.monotonic() + _YAHOO_429_COOLDOWN_S
            return []
        if status != 200:
            return []
        data = resp.json()
        parsed = _parse_yahoo_search_payload(data, max(limit, 8))
    except Exception:
        log.debug("yahoo symbol search failed for %r", q, exc_info=True)
        return []

    if use_cache:
        with _cache_lock:
            if len(_yahoo_cache) >= _CACHE_MAX_ENTRIES:
                oldest_key = min(_yahoo_cache, key=lambda k: _yahoo_cache[k][0])
                _yahoo_cache.pop(oldest_key, None)
            _yahoo_cache[cache_key] = (now_m, list(parsed))
    return list(parsed[:limit])


def merge_suggestions(
    query: str,
    local_items: Sequence[SymbolSuggestion],
    remote_items: Sequence[SymbolSuggestion],
    *,
    limit: int = 7,
) -> list[SymbolSuggestion]:
    """Merge local and remote suggestions cleanly, deduplicating by symbol and ranking by match tier."""
    if limit <= 0:
        return []
    q = str(query or "").strip()
    q_up = q.upper()
    q_norm = normalize_us_symbol(q_up) or q_up
    q_lo = q.lower()
    q_words = _tokens(q_lo)
    q_compact = " ".join(q_words)

    merged: dict[str, tuple[int, SymbolSuggestion]] = {}
    order = 0
    for item in (*local_items, *remote_items):
        sym = str(item.symbol or "").strip().upper()
        if not sym:
            continue
        existing = merged.get(sym)
        if existing is None:
            merged[sym] = (order, item)
            order += 1
        else:
            prev_ord, prev = existing
            # Keep local concise name when present; fill missing name/exchange from remote.
            best_name = prev.name or item.name
            best_exch = prev.exchange or item.exchange
            if best_name != prev.name or best_exch != prev.exchange:
                merged[sym] = (prev_ord, SymbolSuggestion(sym, best_name, best_exch, prev.source))

    ranked: list[tuple[int, int, int, SymbolSuggestion]] = []
    for orig_ord, item in merged.values():
        tier = _match_tier(q_norm, q_lo, q_compact, q_words, item.symbol, item.name)
        if tier is None:
            tier = 5
        src_prio = 0 if item.source == "local" else 1
        ranked.append((tier, src_prio, orig_ord, item))
    ranked.sort(key=lambda t: (t[0], t[1], t[2]))
    return [t[3] for t in ranked[:limit]]
