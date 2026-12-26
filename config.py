"""config.json loading, defaults, API-budget check, paths."""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from models import PRIORITIES

IST = ZoneInfo("Asia/Kolkata")
MAX_CALLS_PER_MIN = 48          # 80% of the 60/min free-tier limit, PER API KEY
ADAPTIVE_MIN_POLL_S = 3         # fastest Regular Hours (RH) adaptive REST cadence
EXTENDED_MIN_POLL_S = 12        # matches YAHOO_EXT_TTL_S=12s in PH/AH so extended quotes never churn quota
STATUS_RESERVE_CALLS_PER_MIN = 2  # reserve budget for 60s /stock/market-status & ad-hoc ticker checks
_KEY_SPLIT = re.compile(r"[,;\s]+")           # keys never contain commas, semicolons or whitespace


class BudgetError(ValueError):
    pass


def calls_per_minute(symbols: int, poll_seconds: int) -> Decimal:
    return Decimal(symbols + 1) * 60 / Decimal(poll_seconds)


def max_calls_per_minute(num_keys: int = 1) -> int:
    """The safe ceiling grows with the pool: 48 calls/min for every independent key."""
    return MAX_CALLS_PER_MIN * max(1, int(num_keys))


def check_budget(symbols: int, poll_seconds: int, num_keys: int = 1) -> Decimal:
    """Refuse any setting above 48 calls/min per key."""
    if poll_seconds <= 0:
        raise BudgetError("poll_seconds must be above 0.")
    max_cpm = max_calls_per_minute(num_keys)
    cpm = calls_per_minute(symbols, poll_seconds)
    if cpm > max_cpm:
        pool = f" ({num_keys} keys x {MAX_CALLS_PER_MIN})" if num_keys > 1 else ""
        raise BudgetError(f"{symbols} symbols every {poll_seconds} s is {cpm:.0f} calls per minute; "
                          f"the limit is {max_cpm}{pool}.")
    return cpm


def min_poll_seconds(symbols: int, num_keys: int = 1) -> int:
    """Fastest poll interval (whole seconds) that stays inside the budget."""
    return max(1, math.ceil(Decimal(symbols + 1) * 60 / max_calls_per_minute(num_keys)))


def adaptive_poll_seconds(
    symbols: int,
    num_keys: int = 1,
    *,
    session: Optional[str] = None,
    min_poll_s: int = ADAPTIVE_MIN_POLL_S,
    extended_min_s: int = EXTENDED_MIN_POLL_S,
) -> int:
    """Dynamic safe poll interval (whole seconds) for active trading sessions.
    Regular Hours uses `min_poll_s` (3s floor); PRE/AFTER uses `extended_min_s` (12s floor)
    to align with Yahoo extended-hours caching without wasting Finnhub quota."""
    n = max(1, int(symbols))
    k = max(1, int(num_keys))
    budget = max(1, max_calls_per_minute(k) - STATUS_RESERVE_CALLS_PER_MIN)
    raw = math.ceil(Decimal(n) * 60 / Decimal(budget))
    sess_key = str(session or "").upper()
    floor_s = int(extended_min_s) if sess_key in ("PRE", "AFTER", "PH", "AH") else int(min_poll_s)
    return max(1, floor_s, raw)


@dataclass(frozen=True)
class Config:
    poll_seconds: int = 60
    stale_after_seconds: int = 180
    max_symbols: int = 30
    level_rearm_band_pct: Decimal = Decimal("0.5")
    default_priority: str = "MEDIUM"
    pop_seconds: int = 10
    escalation_seconds: int = 120
    sound: bool = True
    toast: bool = True
    quiet_hours_ist: Optional[tuple] = None      # (start, end) as datetime.time
    hotkeys_enabled: bool = True
    extended_hours: bool = True
    # Intentional: Config() defaults adaptive_polling=False for legacy unit tests, while
    # parse_config()/load_config() enable adaptive_polling=True for real user configs.
    adaptive_polling: bool = False
    look: dict = field(default_factory=dict)     # desktop-layer look settings
    api_keys: list = field(default_factory=list, repr=False)
    num_keys: int = 1


def _dec(v) -> Decimal:
    if isinstance(v, bool):
        raise ValueError("expected a number")
    try:
        d = v if isinstance(v, Decimal) else Decimal(str(v))
    except ArithmeticError:
        raise ValueError("expected a number")
    if not d.is_finite():
        raise ValueError("expected a finite number")
    return d


def _obj(d, key):
    v = d.get(key, {})
    if not isinstance(v, dict):
        raise ValueError(f"{key} must be an object")
    return v


def _int(d, key, default, lo=1, hi=None):
    v = d.get(key, default)
    if isinstance(v, bool) or not isinstance(v, (int, Decimal)):
        raise ValueError(f"{key} must be a whole number >= {lo}")
    if isinstance(v, Decimal):
        if not v.is_finite() or v != v.to_integral_value() or v.adjusted() > 12:
            raise ValueError(f"{key} must be a whole number >= {lo}")
    if v < lo:
        raise ValueError(f"{key} must be a whole number >= {lo}")
    if hi is not None and v > hi:
        raise ValueError(f"{key} must be <= {hi}")
    return int(v)


def _bool(d, key, default):
    v = d.get(key, default)
    if not isinstance(v, bool):
        raise ValueError(f"{key} must be true or false")
    return v


def _parse_quiet(v):
    if v in (None, "none"):
        return None
    try:
        s = datetime.strptime(v["start"], "%H:%M").time()
        e = datetime.strptime(v["end"], "%H:%M").time()
    except Exception:
        raise ValueError('quiet_hours_ist must be null or {"start": "HH:MM", "end": "HH:MM"}')
    if s == e:
        raise ValueError("Quiet Hours start and end times must be different.")
    return (s, e)


def _split_keys(raw) -> list:
    if not isinstance(raw, str):
        return []
    out = []
    for part in _KEY_SPLIT.split(raw):
        key = clean_api_key(part)
        if key and key not in out:
            out.append(key)
    return out


def _parse_api_keys(v) -> list:
    if v is None:
        return []
    if isinstance(v, str):
        return _split_keys(v)
    if isinstance(v, list):
        out = []
        for item in v:
            if not isinstance(item, str):
                raise ValueError("api_keys must be a list of strings")
            for key in _split_keys(item):
                if key not in out:
                    out.append(key)
        return out
    raise ValueError("api_keys must be a list of strings")


def parse_config(d: dict, num_env_keys: int = 0, *, env_keys: Optional[list[str]] = None) -> Config:
    """Raises ValueError with a readable message when anything is wrong.
    Legacy keys (`fees`, `zone_band`, `zone_defaults`, `level_alert_mode`, `cooldown_min`)
    are silently ignored so existing config.json files continue to load cleanly."""
    if not isinstance(d, dict):
        raise ValueError("top level must be an object")
    rearm_band = _dec(d.get("level_rearm_band_pct", "0.5"))
    if not (Decimal(0) <= rearm_band < Decimal(100)):
        raise ValueError("level_rearm_band_pct must be between 0 and 100")
    prio = d.get("default_priority", "MEDIUM")
    if prio not in PRIORITIES:
        raise ValueError("default_priority must be LOW, MEDIUM, HIGH or CUSTOM")
    api_keys = _parse_api_keys(d.get("api_keys"))
    if env_keys is not None:
        num_keys = max(1, len(combine_api_keys(env_keys, api_keys)))
    else:
        num_keys = max(1, int(num_env_keys) + len(api_keys))
    max_symbols = _int(d, "max_symbols", 30, hi=500)
    fits_15s = (num_keys >= 4 and calls_per_minute(max_symbols, 15) <= max_calls_per_minute(num_keys))
    default_poll = 15 if fits_15s else 60
    raw_poll = d.get("poll_seconds")
    if raw_poll is None:
        poll_s = default_poll
    else:
        poll_s = _int(d, "poll_seconds", default_poll, hi=3600)
        # Intentional: legacy saved configs with 60s polling auto-upgrade to 15s when 4+ keys fit budget.
        if poll_s == 60 and fits_15s:
            poll_s = 15
    cfg = Config(
        poll_seconds=poll_s,
        stale_after_seconds=_int(d, "stale_after_seconds", 180, hi=86400),
        max_symbols=max_symbols,
        level_rearm_band_pct=rearm_band,
        default_priority=prio,
        pop_seconds=_int(d, "pop_seconds", 10, hi=300),
        escalation_seconds=_int(d, "escalation_seconds", 120, hi=3600),
        sound=_bool(d, "sound", True),
        toast=_bool(d, "toast", True),
        quiet_hours_ist=_parse_quiet(d.get("quiet_hours_ist")),
        hotkeys_enabled=_bool(d, "hotkeys_enabled", True),
        extended_hours=_bool(d, "extended_hours", True),
        adaptive_polling=_bool(d, "adaptive_polling", True),
        look=dict(_obj(d, "look")),
        api_keys=api_keys,
        num_keys=num_keys,
    )
    check_budget(cfg.max_symbols, cfg.poll_seconds, num_keys=cfg.num_keys)
    return cfg


def _recover_config(data: dict, num_env_keys: int = 0, *, env_keys: Optional[list[str]] = None) -> Config:
    """Recover valid config fields (especially api_keys and look) when another field is invalid."""
    clean: dict = {}
    try:
        api_keys = _parse_api_keys(data.get("api_keys"))
        clean["api_keys"] = api_keys
    except Exception:
        api_keys = []
    try:
        look = dict(_obj(data, "look"))
        clean["look"] = look
    except Exception:
        look = {}

    if env_keys is not None:
        num_keys = max(1, len(combine_api_keys(env_keys, api_keys)))
    else:
        num_keys = max(1, int(num_env_keys) + len(api_keys))
    # Recover valid (max_symbols, poll_seconds) together before testing single fields so
    # e.g. (max_symbols=50, poll_seconds=120) is not dropped against default poll_seconds=60.
    if "max_symbols" in data and "poll_seconds" in data:
        pair_cand = dict(clean)
        pair_cand["max_symbols"] = data["max_symbols"]
        pair_cand["poll_seconds"] = data["poll_seconds"]
        try:
            parse_config(pair_cand, num_env_keys=num_env_keys, env_keys=env_keys)
            clean["max_symbols"] = data["max_symbols"]
            clean["poll_seconds"] = data["poll_seconds"]
        except Exception:
            pass
    for key in (
        "level_rearm_band_pct",
        "default_priority",
        "max_symbols",
        "poll_seconds",
        "stale_after_seconds",
        "pop_seconds",
        "escalation_seconds",
        "sound",
        "toast",
        "quiet_hours_ist",
        "hotkeys_enabled",
        "extended_hours",
        "adaptive_polling",
    ):
        if key not in data or key in clean:
            continue
        candidate = dict(clean)
        candidate[key] = data[key]
        try:
            parse_config(candidate, num_env_keys=num_env_keys, env_keys=env_keys)
            clean[key] = data[key]
        except Exception:
            pass

    try:
        return parse_config(clean, num_env_keys=num_env_keys, env_keys=env_keys)
    except Exception:
        clean.pop("poll_seconds", None)
        try:
            return parse_config(clean, num_env_keys=num_env_keys, env_keys=env_keys)
        except Exception:
            clean.pop("max_symbols", None)
            try:
                return parse_config(clean, num_env_keys=num_env_keys, env_keys=env_keys)
            except Exception:
                default_poll = 15 if num_keys >= 4 else 60
                return Config(poll_seconds=default_poll, num_keys=num_keys, adaptive_polling=True,
                              api_keys=api_keys, look=look)


def _reject_json_constant(value: str):
    raise ValueError(f"Invalid JSON constant: {value}")


def load_config(path: Path, num_env_keys: int = 0, *, env_keys: Optional[list[str]] = None):
    """Returns (Config, warnings). Missing file -> defaults, no warning. Invalid -> defaults + warning."""
    path = Path(path)
    num_keys = max(1, len(combine_api_keys(env_keys, [])) if env_keys is not None else int(num_env_keys))
    default_poll = 15 if num_keys >= 4 else 60
    if not path.exists():
        return Config(poll_seconds=default_poll, num_keys=num_keys, adaptive_polling=True), []
    try:
        data = json.loads(
            path.read_text(encoding="utf-8-sig"),
            parse_float=Decimal,
            parse_constant=_reject_json_constant,
        )
    except Exception as exc:
        return Config(poll_seconds=default_poll, num_keys=num_keys, adaptive_polling=True), [
            f"config.json is invalid ({exc}); using built-in defaults."
        ]
    try:
        from store import register_keys_for_redaction
        raw_keys = data.get("api_keys") if isinstance(data, dict) else None
        reg: list[str] = list(env_keys or [])
        if isinstance(raw_keys, str):
            reg.extend(_split_keys(raw_keys))
        elif isinstance(raw_keys, list):
            for item in raw_keys:
                if isinstance(item, str):
                    reg.extend(_split_keys(item))
        if reg:
            register_keys_for_redaction(reg)
    except Exception:
        pass
    try:
        return parse_config(data, num_env_keys=num_env_keys, env_keys=env_keys), []
    except Exception as exc:
        if isinstance(data, dict):
            recovered = _recover_config(data, num_env_keys=num_env_keys, env_keys=env_keys)
            return recovered, [f"config.json is invalid ({exc}); using built-in defaults for invalid fields."]
        return Config(poll_seconds=default_poll, num_keys=num_keys, adaptive_polling=True), [
            f"config.json is invalid ({exc}); using built-in defaults."
        ]


def dump_config(cfg: Config) -> dict:
    """Serialize Config into a JSON-safe config.json dictionary."""
    qh = None
    if cfg.quiet_hours_ist is not None:
        s, e = cfg.quiet_hours_ist
        qh = {"start": s.strftime("%H:%M"), "end": e.strftime("%H:%M")}
    clean_look = {
        k: (float(v) if isinstance(v, Decimal) else v)
        for k, v in (cfg.look or {}).items()
    }
    return {
        "poll_seconds": int(cfg.poll_seconds),
        "stale_after_seconds": int(cfg.stale_after_seconds),
        "max_symbols": int(cfg.max_symbols),
        "level_rearm_band_pct": str(cfg.level_rearm_band_pct),
        "default_priority": str(cfg.default_priority),
        "pop_seconds": int(cfg.pop_seconds),
        "escalation_seconds": int(cfg.escalation_seconds),
        "sound": bool(cfg.sound),
        "toast": bool(cfg.toast),
        "quiet_hours_ist": qh,
        "hotkeys_enabled": bool(cfg.hotkeys_enabled),
        "extended_hours": bool(cfg.extended_hours),
        "adaptive_polling": bool(cfg.adaptive_polling),
        "look": clean_look,
        "api_keys": list(cfg.api_keys or []),
    }


def save_config(
    path: Path,
    cfg: Config,
    *,
    env_keys: Optional[list[str]] = None,
    num_env_keys: Optional[int] = None,
) -> None:
    """Validate and atomically write Config to `path`."""
    from store import atomic_write_json, register_keys_for_redaction

    to_redact = list(cfg.api_keys or []) + list(env_keys or [])
    if to_redact:
        register_keys_for_redaction(to_redact)
    data = dump_config(cfg)
    if num_env_keys is not None:
        parse_config(data, num_env_keys=int(num_env_keys), env_keys=None)
    else:
        parse_config(data, num_env_keys=len(env_keys or []), env_keys=env_keys)
    atomic_write_json(Path(path), data)


def in_quiet_hours(cfg: Config, now_utc: datetime) -> bool:
    if cfg.quiet_hours_ist is None:
        return False
    s, e = cfg.quiet_hours_ist
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    t = now_utc.astimezone(IST).time()
    return (s <= t < e) if s <= e else (t >= s or t < e)


def data_dir(override: Optional[Path] = None) -> Path:
    """%APPDATA%\\StockAlertWidget (falls back to ~/.StockAlertWidget when APPDATA is unset)."""
    if override is not None:
        p = Path(override)
    else:
        base = os.environ.get("APPDATA")
        p = (Path(base) if base else Path.home()) / ("StockAlertWidget" if base else ".StockAlertWidget")
    p.mkdir(parents=True, exist_ok=True)
    return p


def clean_api_key(raw) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    key = raw.strip().strip('"\'').strip()
    return key or None


def get_api_key(environ: Optional[dict[str, str]] = None) -> Optional[str]:
    env = os.environ if environ is None else environ
    return clean_api_key(env.get("FINNHUB_API_KEY"))


def get_api_keys(environ: Optional[dict[str, str]] = None) -> list[str]:
    env = os.environ if environ is None else environ
    keys: list[str] = []
    names = ["FINNHUB_API_KEY", "FINNHUB_API_KEYS"] + [f"FINNHUB_API_KEY_{i}" for i in range(1, 11)]
    for name in names:
        for key in _split_keys(env.get(name)):
            if key not in keys:
                keys.append(key)
    return keys


def combine_api_keys(env_keys: list[str], config_keys: list[str]) -> list[str]:
    """Combine environment and config.json API keys, preserving order and deduplicating."""
    out: list[str] = []
    for src in (env_keys or (), config_keys or ()):
        for raw in src:
            key = clean_api_key(raw)
            if key and key not in out:
                out.append(key)
    return out


def mask_api_key(key: str) -> str:
    """Return a masked display string showing only the last 4 characters when long enough."""
    cleaned = clean_api_key(key) or ""
    if len(cleaned) >= 6:
        return f"••••{cleaned[-4:]}"
    return "••••"
