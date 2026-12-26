"""Multi-root-safe monochrome Lucide icon loader backed by pre-rendered PNG masks.

Loads 4x-supersampled transparent RGBA PNG masks from ``ui/icons/<name>_<size>.png``,
tints them in memory with pure stdlib (no Pillow / cairosvg / tksvg), and caches
``tk.PhotoImage`` instances *per Tk root* via ``WeakKeyDictionary`` so multiple
sequential or simultaneous ``tk.Tk()`` instances never collide with
``pyimageN doesn't exist`` errors.
"""
from __future__ import annotations

import base64
import math
import struct
import tkinter as tk
import weakref
import zlib
from pathlib import Path
from typing import Optional

from ui.common import (
    ACCENT,
    ACCENT_FG,
    AMBER,
    DIM,
    FG,
    FG_SECONDARY,
    FG_WHITE,
    GREEN,
    MUTED,
    RED,
)

ICONS_DIR = Path(__file__).resolve().parent / "icons"
SUPPORTED_SIZES = (12, 14, 16)

CORE_ICONS: tuple[str, ...] = (
    "alert_triangle",
    "arrow_left",
    "bell",
    "calendar",
    "check",
    "chevron_left",
    "chevron_right",
    "clock",
    "cloud_off",
    "external_link",
    "eye_off",
    "filter",
    "folder_open",
    "grip",
    "help",
    "key",
    "layers",
    "maximize",
    "moon",
    "move",
    "pencil",
    "plus",
    "refresh",
    "rotate_ccw",
    "search",
    "settings",
    "sliders",
    "sun",
    "trash",
    "volume_2",
    "volume_x",
    "wifi_off",
    "x",
    "zap",
)

_ICON_ALIASES: dict[str, str] = {
    "help_circle": "help",
    "refresh_cw": "refresh",
    "trash2": "trash",
    "trash_2": "trash",
    "key_round": "key",
    "grip_vertical": "grip",
    "maximize2": "maximize",
    "maximize_2": "maximize",
}

ICON_TONES: dict[str, str] = {
    "muted": MUTED,
    "secondary": FG_SECONDARY,
    "primary": FG,
    "white": FG_WHITE,
    "accent": ACCENT,
    "accent_fg": ACCENT_FG,
    "green": GREEN,
    "red": RED,
    "amber": AMBER,
    "dim": DIM,
}

_ALPHA_CACHE: dict[tuple[str, int], tuple[int, int, bytes]] = {}
_ROOT_CACHE: weakref.WeakKeyDictionary[tk.Misc, dict[tuple[str, str, int], tk.PhotoImage]] = weakref.WeakKeyDictionary()
_BOUND_ROOTS: weakref.WeakSet[tk.Misc] = weakref.WeakSet()


def _normalize_name(name: str) -> str:
    norm = str(name or "").strip().lower().replace("-", "_").replace(" ", "_")
    return _ICON_ALIASES.get(norm, norm)


def _snap_size(size: int) -> int:
    try:
        s = int(size)
    except (TypeError, ValueError):
        return 14
    return min(SUPPORTED_SIZES, key=lambda cand: (abs(cand - s), -cand))


def _resolve_hex(tone: str) -> str:
    raw = str(tone or "muted").strip()
    key = raw.lower()
    if key in ICON_TONES:
        return ICON_TONES[key]
    if raw.startswith("#") and len(raw) == 7:
        try:
            int(raw[1:], 16)
            return raw.upper()
        except ValueError:
            pass
    return MUTED


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def _encode_tinted_png(width: int, height: int, alpha_bytes: bytes, rgb: tuple[int, int, int]) -> bytes:
    r, g, b = rgb
    rows = bytearray()
    idx = 0
    for _y in range(height):
        rows.append(0)
        for _x in range(width):
            rows.append(r)
            rows.append(g)
            rows.append(b)
            rows.append(alpha_bytes[idx])
            idx += 1
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(rows), 6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _decode_png_alpha(data: bytes) -> tuple[int, int, bytes]:
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Invalid PNG header")
    pos = 8
    w = h = color_type = bit_depth = 0
    idat = bytearray()
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        chunk = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            w, h, bit_depth, color_type, *_ = struct.unpack(">IIBBBBB", chunk)
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
    if bit_depth != 8 or color_type != 6 or w <= 0 or h <= 0:
        raise ValueError(f"Unsupported PNG format: {w}x{h} bd={bit_depth} ct={color_type}")
    raw = zlib.decompress(bytes(idat))
    bpp = 4
    stride = w * bpp
    recon = bytearray(h * stride)
    src = 0
    for y in range(h):
        ftype = raw[src]
        src += 1
        row_off = y * stride
        prev_off = row_off - stride
        for x in range(stride):
            val = raw[src + x]
            a = recon[row_off + x - bpp] if x >= bpp else 0
            b = recon[prev_off + x] if y > 0 else 0
            c = recon[prev_off + x - bpp] if (y > 0 and x >= bpp) else 0
            if ftype == 0:
                pass
            elif ftype == 1:
                val = (val + a) & 0xFF
            elif ftype == 2:
                val = (val + b) & 0xFF
            elif ftype == 3:
                val = (val + ((a + b) >> 1)) & 0xFF
            elif ftype == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                val = (val + pr) & 0xFF
            recon[row_off + x] = val
        src += stride
    alpha = bytes(recon[3::4])
    return w, h, alpha


def _fallback_circle_alpha(size: int) -> tuple[int, int, bytes]:
    """Built-in anti-aliased circle fallback if an unknown icon name is requested."""
    cx = cy = size * 0.5
    r = size * 0.34
    stroke = max(1.1, size * 0.1) * 0.5
    out = bytearray(size * size)
    for y in range(size):
        for x in range(size):
            d = abs(math.hypot((x + 0.5) - cx, (y + 0.5) - cy) - r)
            cov = max(0.0, min(1.0, 0.5 + (stroke - d)))
            out[y * size + x] = int(round(cov * 255))
    return size, size, bytes(out)


def _load_alpha_mask_ex(name: str, size: int) -> tuple[int, int, bytes, bool]:
    norm = _normalize_name(name)
    snapped = _snap_size(size)
    key = (norm, snapped)
    cached = _ALPHA_CACHE.get(key)
    if cached is not None:
        return cached[0], cached[1], cached[2], False
    path = ICONS_DIR / f"{norm}_{snapped}.png"
    if path.is_file():
        try:
            mask = _decode_png_alpha(path.read_bytes())
            _ALPHA_CACHE[key] = mask
            return mask[0], mask[1], mask[2], False
        except Exception:
            fb = _fallback_circle_alpha(snapped)
            return fb[0], fb[1], fb[2], True
    mask = _fallback_circle_alpha(snapped)
    _ALPHA_CACHE[key] = mask
    return mask[0], mask[1], mask[2], False


def _load_alpha_mask(name: str, size: int) -> tuple[int, int, bytes]:
    w, h, alpha, _transient = _load_alpha_mask_ex(name, size)
    return w, h, alpha


def _resolve_root(master: Optional[tk.Misc]) -> Optional[tk.Misc]:
    target = master if master is not None else getattr(tk, "_default_root", None)
    if target is None:
        return None
    root_fn = getattr(target, "_root", None)
    if callable(root_fn):
        try:
            return root_fn()
        except Exception:
            pass
    try:
        return target.winfo_toplevel()
    except Exception:
        return target


def _ensure_destroy_hook(root: tk.Misc) -> None:
    if root in _BOUND_ROOTS:
        return
    try:
        root_ref = weakref.ref(root)

        def _on_destroy(event):
            r = root_ref()
            if r is not None and getattr(event, "widget", None) is r:
                _ROOT_CACHE.pop(r, None)

        root.bind("<Destroy>", _on_destroy, add="+")
        _BOUND_ROOTS.add(root)
    except tk.TclError:
        pass


def list_icons() -> list[str]:
    """Return sorted canonical icon names available on disk."""
    found: set[str] = set()
    if ICONS_DIR.is_dir():
        for p in ICONS_DIR.glob("*_*.png"):
            stem = p.stem
            parts = stem.rsplit("_", 1)
            if len(parts) == 2 and parts[1].isdigit():
                found.add(parts[0])
    return sorted(found) if found else list(CORE_ICONS)


def get_icon(
    name: str,
    *,
    tone: str = "muted",
    size: int = 14,
    master: Optional[tk.Misc] = None,
) -> tk.PhotoImage:
    """Return a cached, tinted ``tk.PhotoImage`` scoped to the target Tk root."""
    norm = _normalize_name(name)
    snapped = _snap_size(size)
    hex_color = _resolve_hex(tone)
    root = _resolve_root(master)
    if root is None:
        raise RuntimeError("get_icon() requires an active Tk root (pass master=widget).")

    try:
        alive = bool(root.winfo_exists())
    except tk.TclError:
        alive = False
    if not alive:
        raise tk.TclError("Target Tk root has been destroyed.")

    _ensure_destroy_hook(root)
    per_root = _ROOT_CACHE.get(root)
    if per_root is None:
        per_root = {}
        _ROOT_CACHE[root] = per_root

    cache_key = (norm, hex_color, snapped)
    img = per_root.get(cache_key)
    if img is not None:
        return img

    w, h, alpha, transient_fallback = _load_alpha_mask_ex(norm, snapped)
    png_bytes = _encode_tinted_png(w, h, alpha, _hex_to_rgb(hex_color))
    b64 = base64.b64encode(png_bytes)
    img = tk.PhotoImage(master=root, data=b64, format="png")
    if not transient_fallback:
        per_root[cache_key] = img
    return img


def clear_icon_cache(master: Optional[tk.Misc] = None) -> None:
    """Clear cached ``PhotoImage`` references for a specific Tk root or all roots."""
    if master is None:
        _ROOT_CACHE.clear()
        return
    root = _resolve_root(master)
    if root is not None:
        _ROOT_CACHE.pop(root, None)
