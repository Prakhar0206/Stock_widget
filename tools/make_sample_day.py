"""Generates tests/data/sample_day.json: a deterministic synthetic regular session (390 one-minute
readings) for AAPL (SELL) and TTWO (BUY), with a gap, a flat stretch, a zero tick and a bad tick.

Also provides optional OHLC and extended-hours (PH / RH / AH) fixture helpers for tests without
causing side effects on import.
"""
from __future__ import annotations

import argparse
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

DEFAULT_SEED = 20261014
DEFAULT_OUTPUT = Path(__file__).resolve().parent.parent / "tests" / "data" / "sample_day.json"


def walk(start: float, n: int, vol: float, rng: Optional[random.Random] = None) -> list[float]:
    """Generate a deterministic random walk of `n` prices rounded to 2 decimal places."""
    r = rng if rng is not None else random.Random(DEFAULT_SEED)
    p, out = start, []
    for _ in range(n):
        p = max(1.0, p * (1 + r.gauss(0, vol)))
        out.append(round(p, 2))
    return out


def build_sample_day(seed: int = DEFAULT_SEED) -> dict:
    """Return the canonical deterministic regular-session fixture compatible with sample_day.json."""
    rng = random.Random(seed)
    aapl = walk(201.00, 390, 0.0009, rng=rng)
    aapl[100:130] = [aapl[99]] * 30                                 # flat stretch
    for i in range(200, 390):                                       # gap up at minute 200
        aapl[i] = round(aapl[i] * 1.045, 2)
    aapl[250] = 0                                                   # zero tick
    aapl[300] = round(aapl[299] * 1.6, 2)                           # bad tick (>25%)
    ttwo = walk(206.00, 390, 0.0012, rng=rng)
    for i in range(150, 390):
        ttwo[i] = round(ttwo[i] * 0.965, 2)                         # gap down at minute 150
    return {"AAPL": aapl, "TTWO": ttwo, "prev_close": {"AAPL": 200.0, "TTWO": 205.0}}


def prices_to_ohlc_bars(
    symbol: str,
    prices: list[float],
    start_utc: datetime,
    prev_close: Optional[float] = None,
    spread_pct: float = 0.001,
    session: str = "RH",
    source: str = "yahoo_1m",
) -> list[dict]:
    """Convert a 1-minute price series into JSON-serializable 1m OHLC bar dicts."""
    bars = []
    prev_px = prev_close if prev_close is not None else (prices[0] if prices else 0.0)
    for idx, close_px in enumerate(prices):
        if close_px <= 0:
            continue
        open_px = prev_px if prev_px > 0 else close_px
        hi = round(max(open_px, close_px) * (1.0 + spread_pct), 2)
        lo = round(max(0.01, min(open_px, close_px) * (1.0 - spread_pct)), 2)
        ts = (start_utc + timedelta(minutes=idx)).astimezone(timezone.utc)
        bars.append({
            "symbol": symbol,
            "time": ts.isoformat(),
            "open": round(open_px, 2),
            "high": hi,
            "low": lo,
            "close": round(close_px, 2),
            "prev_close": prev_close,
            "session": session,
            "source": source,
        })
        prev_px = close_px
    return bars


def build_extended_hours_day(
    seed: int = DEFAULT_SEED,
    day_start_et_date: tuple[int, int, int] = (2026, 10, 14),
) -> dict:
    """Build deterministic PH (04:00-09:30 ET), RH (09:30-16:00 ET), and AH (16:00-20:00 ET)
    1-minute price and OHLC bar fixtures for AAPL and TTWO."""
    base = build_sample_day(seed=seed)
    rng = random.Random(seed + 1)
    y, m, d = day_start_et_date
    et_tz = ZoneInfo("America/New_York")
    ph_start = datetime(y, m, d, 4, 0, tzinfo=et_tz).astimezone(timezone.utc)
    rh_start = datetime(y, m, d, 9, 30, tzinfo=et_tz).astimezone(timezone.utc)
    ah_start = datetime(y, m, d, 16, 0, tzinfo=et_tz).astimezone(timezone.utc)

    extended = {}
    for sym, prev_c in base["prev_close"].items():
        rh = base[sym]
        ph = walk(prev_c, 330, 0.0005, rng=rng)
        last_valid_rh = next((p for p in reversed(rh) if p > 0), prev_c)
        ah = walk(last_valid_rh, 240, 0.0005, rng=rng)
        bars = (
            prices_to_ohlc_bars(sym, ph, ph_start, prev_close=prev_c, session="PH")
            + prices_to_ohlc_bars(sym, rh, rh_start, prev_close=prev_c, session="RH")
            + prices_to_ohlc_bars(sym, ah, ah_start, prev_close=prev_c, session="AH")
        )
        extended[sym] = {"PH": ph, "RH": rh, "AH": ah, "ohlc": bars}
    return {**base, "extended": extended}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Generate deterministic replay/OHLC test fixtures.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Output JSON path")
    parser.add_argument("--include-extended", action="store_true",
                        help="Include PH/RH/AH series and 1m OHLC bars in output")
    args = parser.parse_args(argv)
    payload = build_extended_hours_day() if args.include_extended else build_sample_day()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
