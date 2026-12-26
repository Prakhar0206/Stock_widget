"""Manual trade figures and percentage target math (Decimal only, ROUND_HALF_UP)."""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from models import StockConfig, TradeInfo

CENT = Decimal("0.01")
ZERO = Decimal(0)


def D(x) -> Decimal:
    return x if isinstance(x, Decimal) else Decimal(str(x))


def q2(x) -> Decimal:
    return D(x).quantize(CENT, rounding=ROUND_HALF_UP)


def order_value(shares, price) -> Decimal:
    return q2(D(shares) * D(price))


def _pos_finite(v) -> Optional[Decimal]:
    if v is None or isinstance(v, bool):
        return None
    try:
        d = D(v)
    except Exception:
        return None
    return d if (d.is_finite() and d > 0) else None


def pct_distance(price, base) -> Optional[Decimal]:
    """Unrounded percent distance of price from base."""
    b = _pos_finite(base)
    if b is None:
        return None
    try:
        p = D(price)
    except Exception:
        return None
    if not p.is_finite():
        return None
    return (p - b) / b * 100


def pct_distance_2dp(price, base) -> Optional[Decimal]:
    p = pct_distance(price, base)
    return None if p is None else q2(p)


def price_from_pct(base, pct) -> Decimal:
    """Level price = base x (1 + pct/100), unrounded (use q2 for display)."""
    b = D(base)
    p = D(pct)
    if not b.is_finite() or not p.is_finite():
        raise ValueError("Non-finite value in price_from_pct")
    return b * (1 + p / 100)


def pct_from_price(base, price) -> Optional[Decimal]:
    return pct_distance(price, base)


def effective_buy_price(trade: Optional[TradeInfo]) -> Optional[Decimal]:
    """User-entered buy_price adjusted by manual fees/shares when both shares & fees are set."""
    if trade is None:
        return None
    bp = _pos_finite(trade.buy_price)
    if bp is None:
        return None
    sh = _pos_finite(trade.shares)
    fe = _pos_finite(trade.fees)
    if sh is not None and fe is not None:
        return bp + (fe / sh)
    return bp


def resolve_pct_base(
    stock: StockConfig,
    pct_base: str = "auto",
    prev_close: Optional[Decimal] = None,
    ref_price: Optional[Decimal] = None,
) -> tuple[Optional[Decimal], str]:
    """Resolve the dollar base for a `%` alert condition and return (base_price, base_label)."""
    trade = stock.trade
    pc = _pos_finite(prev_close)
    custom_ref = _pos_finite(ref_price)

    if pct_base == "custom":
        if custom_ref is not None:
            return custom_ref, f"ref ${q2(custom_ref):.2f}"
        return None, ""

    if pct_base == "prev_close":
        return (pc, "prev close") if pc is not None else (None, "")

    buy_p = _pos_finite(trade.buy_price) if trade is not None else None
    sell_p = _pos_finite(trade.sell_price) if trade is not None else None
    shares = _pos_finite(trade.shares) if trade is not None else None
    fees = _pos_finite(trade.fees) if trade is not None else None

    if pct_base == "sell_price":
        if sell_p is not None:
            return sell_p, "sell price"
        return None, ""

    # "buy_price" or "auto"
    if buy_p is not None:
        if stock.category in ("HOLD", "SELL") and shares is not None and fees is not None:
            return effective_buy_price(trade), "breakeven"
        lbl = "entry price" if stock.category == "BUY" else "buy price"
        return buy_p, lbl

    if pct_base == "buy_price":
        return None, ""

    if pct_base == "auto" and sell_p is not None:
        return sell_p, "sell price"

    if pc is not None:
        return pc, "prev close"
    return None, ""


def manual_trade_summary(trade: Optional[TradeInfo], price: Optional[Decimal] = None) -> dict:
    """Summarize simple math solely from user-entered trade fields (never guesses fees)."""
    if trade is None:
        return {}
    out: dict = {}
    fees = trade.fees if (trade.fees is not None and isinstance(trade.fees, Decimal) and trade.fees.is_finite()) else ZERO
    buy_p = _pos_finite(trade.buy_price)
    sell_p = _pos_finite(trade.sell_price)
    shares = _pos_finite(trade.shares)
    live_p = _pos_finite(price)
    if buy_p is not None:
        eff = effective_buy_price(trade)
        out["buy_price"] = buy_p
        out["cost_per_share"] = eff
        if shares is not None:
            out["shares"] = shares
            out["cost_total"] = q2(buy_p * shares + fees)
            if live_p is not None:
                out["live_pnl"] = q2((live_p - buy_p) * shares - fees)
            if sell_p is not None:
                out["target_pnl"] = q2((sell_p - buy_p) * shares - fees)
    elif sell_p is not None and shares is not None:
        out["sell_total"] = q2(sell_p * shares - fees)
    return out
