"""Deterministic pure-stdlib Lucide monochrome icon PNG generator.

Rasterizes the 34 Command Bento core icons (24x24 Lucide viewBox) using a 4x
supersampled, exact Euclidean SDF anti-aliased vector rasterizer with rounded
caps/joins. Outputs pure-white (255, 255, 255, alpha) RGBA PNG masks into
``ui/icons/<name>_<size>.png`` for sizes 12, 14, and 16 px.

Zero third-party dependencies (stdlib ``argparse``, ``math``, ``pathlib``,
``struct``, ``zlib`` only).
"""
from __future__ import annotations

import argparse
import math
import struct
import zlib
from pathlib import Path
from typing import Callable, Iterable

SUPPORTED_SIZES = (12, 14, 16)
STROKE_PX_BY_SIZE = {12: 1.20, 14: 1.32, 16: 1.42}
SUPERSAMPLE = 4
ICONS_DIR = Path(__file__).resolve().parent.parent / "ui" / "icons"

Point = tuple[float, float]
SdfFn = Callable[[float, float], float]


# ---------------------------------------------------------------------------
# Exact 2D SDF vector primitives (24x24 viewBox)
# ---------------------------------------------------------------------------
def _seg_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    vx, vy = x2 - x1, y2 - y1
    wx, wy = px - x1, py - y1
    vv = vx * vx + vy * vy
    if vv <= 1e-12:
        return math.hypot(wx, wy)
    t = max(0.0, min(1.0, (wx * vx + wy * vy) / vv))
    return math.hypot(px - (x1 + t * vx), py - (y1 + t * vy))


def seg(x1: float, y1: float, x2: float, y2: float) -> SdfFn:
    return lambda px, py: _seg_dist(px, py, x1, y1, x2, y2)


def poly(pts: Iterable[Point], closed: bool = False) -> SdfFn:
    plist = list(pts)
    segs: list[tuple[float, float, float, float]] = []
    for i in range(len(plist) - 1):
        segs.append((plist[i][0], plist[i][1], plist[i + 1][0], plist[i + 1][1]))
    if closed and len(plist) > 2:
        segs.append((plist[-1][0], plist[-1][1], plist[0][0], plist[0][1]))

    def _sdf(px: float, py: float) -> float:
        d = 1e9
        for x1, y1, x2, y2 in segs:
            v = _seg_dist(px, py, x1, y1, x2, y2)
            if v < d:
                d = v
        return d

    return _sdf


def circle(cx: float, cy: float, r: float) -> SdfFn:
    return lambda px, py: abs(math.hypot(px - cx, py - cy) - r)


def arc(cx: float, cy: float, r: float, start_deg: float, end_deg: float, step_deg: float = 5.0) -> SdfFn:
    span = end_deg - start_deg
    steps = max(2, int(math.ceil(abs(span) / max(1.0, step_deg))))
    pts: list[Point] = []
    for i in range(steps + 1):
        ang = math.radians(start_deg + span * (i / steps))
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    return poly(pts, closed=False)


def rrect(x: float, y: float, w: float, h: float, rx: float = 0.0) -> SdfFn:
    hw, hh = w * 0.5, h * 0.5
    cx, cy = x + hw, y + hh
    rad = max(0.0, min(rx, hw, hh))
    bx, by = hw - rad, hh - rad

    def _sdf(px: float, py: float) -> float:
        dx = abs(px - cx) - bx
        dy = abs(py - cy) - by
        outside = math.hypot(max(dx, 0.0), max(dy, 0.0))
        inside = min(max(dx, dy), 0.0)
        return abs(outside + inside - rad)

    return _sdf


def qbezier(p0: Point, p1: Point, p2: Point, n: int = 16) -> SdfFn:
    pts: list[Point] = []
    for i in range(n + 1):
        t = i / n
        mt = 1.0 - t
        pts.append((
            mt * mt * p0[0] + 2.0 * mt * t * p1[0] + t * t * p2[0],
            mt * mt * p0[1] + 2.0 * mt * t * p1[1] + t * t * p2[1],
        ))
    return poly(pts, closed=False)


def cbezier(p0: Point, p1: Point, p2: Point, p3: Point, n: int = 20) -> SdfFn:
    pts: list[Point] = []
    for i in range(n + 1):
        t = i / n
        mt = 1.0 - t
        mt2, t2 = mt * mt, t * t
        pts.append((
            mt2 * mt * p0[0] + 3.0 * mt2 * t * p1[0] + 3.0 * mt * t2 * p2[0] + t2 * t * p3[0],
            mt2 * mt * p0[1] + 3.0 * mt2 * t * p1[1] + 3.0 * mt * t2 * p2[1] + t2 * t * p3[1],
        ))
    return poly(pts, closed=False)


def dot(cx: float, cy: float, r: float) -> tuple[str, SdfFn]:
    return ("fill", lambda px, py: math.hypot(px - cx, py - cy) - r)


# ---------------------------------------------------------------------------
# 34 Core Lucide Icons (24x24 viewBox)
# ---------------------------------------------------------------------------
def _build_icon_specs() -> dict[str, list[SdfFn | tuple[str, SdfFn]]]:
    specs: dict[str, list[SdfFn | tuple[str, SdfFn]]] = {}

    specs["calendar"] = [
        rrect(3.5, 5.0, 17.0, 15.5, 2.2),
        seg(8.0, 2.8, 8.0, 6.4),
        seg(16.0, 2.8, 16.0, 6.4),
        seg(3.5, 10.0, 20.5, 10.0),
    ]

    specs["filter"] = [
        poly([(3, 4.5), (21, 4.5), (14, 12.6), (14, 19.2), (10, 21.0), (10, 12.6)], closed=True),
    ]

    specs["bell"] = [
        cbezier((6.2, 16.5), (6.2, 11.2), (7.6, 6.2), (12.0, 6.2)),
        cbezier((17.8, 16.5), (17.8, 11.2), (16.4, 6.2), (12.0, 6.2)),
        seg(6.2, 16.5, 4.0, 17.8),
        seg(17.8, 16.5, 20.0, 17.8),
        seg(4.0, 17.8, 20.0, 17.8),
        arc(12.0, 18.2, 2.6, 15.0, 165.0),
        arc(12.0, 4.3, 1.5, 190.0, 350.0),
    ]

    gear_teeth: list[SdfFn] = []
    for k in range(8):
        a = math.radians(k * 45.0)
        gear_teeth.append(seg(
            12.0 + 7.2 * math.cos(a),
            12.0 + 7.2 * math.sin(a),
            12.0 + 9.6 * math.cos(a),
            12.0 + 9.6 * math.sin(a),
        ))
    specs["settings"] = [circle(12, 12, 3.2), circle(12, 12, 7.2)] + gear_teeth

    sun_rays: list[SdfFn] = []
    for k in range(8):
        a = math.radians(k * 45.0)
        sun_rays.append(seg(
            12.0 + 7.4 * math.cos(a),
            12.0 + 7.4 * math.sin(a),
            12.0 + 9.8 * math.cos(a),
            12.0 + 9.8 * math.sin(a),
        ))
    specs["sun"] = [circle(12, 12, 4.2)] + sun_rays

    specs["moon"] = [
        arc(12.4, 12.2, 7.9, 25.0, 278.0),
        qbezier((13.5, 4.4), (9.8, 10.6), (19.6, 15.5)),
    ]

    specs["wifi_off"] = [
        arc(12, 18.0, 11.4, 222.0, 252.0),
        arc(12, 18.0, 11.4, 286.0, 318.0),
        arc(12, 18.0, 7.8, 224.0, 246.0),
        arc(12, 18.0, 7.8, 294.0, 316.0),
        arc(12, 18.0, 4.3, 228.0, 312.0),
        dot(12, 18.8, 1.1),
        seg(3.2, 3.2, 20.8, 20.8),
    ]

    specs["cloud_off"] = [
        arc(7.6, 15.0, 4.4, 90.0, 245.0),
        seg(7.6, 19.4, 16.4, 19.4),
        arc(16.8, 15.2, 4.2, -55.0, 32.0),
        arc(12.0, 10.6, 5.2, 242.0, 355.0),
        seg(3.2, 3.2, 20.8, 20.8),
    ]

    specs["arrow_left"] = [
        seg(19.5, 12, 4.8, 12),
        poly([(11.5, 5.2), (4.8, 12), (11.5, 18.8)]),
    ]

    specs["plus"] = [
        seg(12, 5.0, 12, 19.0),
        seg(5.0, 12, 19.0, 12),
    ]

    specs["refresh"] = [
        arc(12, 12, 7.6, 32.0, 320.0),
        poly([(18.8, 3.8), (18.4, 8.4), (13.8, 8.0)]),
    ]

    specs["help"] = [
        circle(12, 12, 9.0),
        cbezier((9.3, 9.3), (9.5, 6.8), (14.6, 6.8), (14.6, 9.4)),
        cbezier((14.6, 9.4), (14.6, 11.4), (12.0, 11.7), (12.0, 13.8)),
        dot(12.0, 16.9, 1.0),
    ]

    specs["external_link"] = [
        poly([(18.5, 13.5), (18.5, 19.2), (4.8, 19.2), (4.8, 5.5), (10.5, 5.5)]),
        seg(14.5, 4.5, 20.0, 4.5),
        seg(20.0, 4.5, 20.0, 10.0),
        seg(11.0, 13.0, 19.8, 4.7),
    ]

    specs["move"] = [
        seg(12, 3.2, 12, 20.8),
        seg(3.2, 12, 20.8, 12),
        poly([(9.2, 5.8), (12, 3.0), (14.8, 5.8)]),
        poly([(9.2, 18.2), (12, 21.0), (14.8, 18.2)]),
        poly([(5.8, 9.2), (3.0, 12), (5.8, 14.8)]),
        poly([(18.2, 9.2), (21.0, 12), (18.2, 14.8)]),
    ]

    specs["volume_x"] = [
        poly([(11.2, 5.2), (6.4, 9.0), (3.2, 9.0), (3.2, 15.0), (6.4, 15.0), (11.2, 18.8)], closed=True),
        seg(15.2, 9.2, 20.8, 14.8),
        seg(20.8, 9.2, 15.2, 14.8),
    ]

    specs["volume_2"] = [
        poly([(11.0, 5.2), (6.2, 9.0), (3.0, 9.0), (3.0, 15.0), (6.2, 15.0), (11.0, 18.8)], closed=True),
        arc(12.2, 12.0, 4.2, -48.0, 48.0),
        arc(12.2, 12.0, 8.2, -52.0, 52.0),
    ]

    specs["check"] = [
        poly([(4.2, 12.5), (9.4, 17.7), (19.8, 6.8)]),
    ]

    specs["x"] = [
        seg(5.6, 5.6, 18.4, 18.4),
        seg(18.4, 5.6, 5.6, 18.4),
    ]

    specs["trash"] = [
        seg(3.8, 6.2, 20.2, 6.2),
        poly([(8.8, 6.2), (8.8, 3.8), (15.2, 3.8), (15.2, 6.2)]),
        poly([(5.8, 6.2), (6.8, 20.0), (17.2, 20.0), (18.2, 6.2)]),
        seg(10.0, 10.2, 10.3, 16.4),
        seg(14.0, 10.2, 13.7, 16.4),
    ]

    specs["pencil"] = [
        poly([(16.8, 3.8), (20.2, 7.2), (8.4, 19.0), (3.8, 20.2), (5.0, 15.6)], closed=True),
        seg(14.2, 6.4, 17.6, 9.8),
    ]

    specs["rotate_ccw"] = [
        arc(12, 12, 7.6, -135.0, 145.0),
        poly([(4.8, 4.0), (4.8, 8.8), (9.6, 8.8)]),
    ]

    specs["maximize"] = [
        poly([(3.8, 9.2), (3.8, 3.8), (9.2, 3.8)]),
        poly([(14.8, 3.8), (20.2, 3.8), (20.2, 9.2)]),
        poly([(3.8, 14.8), (3.8, 20.2), (9.2, 20.2)]),
        poly([(14.8, 20.2), (20.2, 20.2), (20.2, 14.8)]),
    ]

    specs["folder_open"] = [
        poly([(3.0, 18.6), (3.0, 6.2), (9.2, 6.2), (11.2, 8.6), (19.0, 8.6), (19.0, 11.4)]),
        poly([(3.0, 18.6), (5.6, 11.8), (21.2, 11.8), (18.6, 18.6)], closed=True),
    ]

    specs["grip"] = [
        dot(9.0, 6.0, 1.35),
        dot(15.0, 6.0, 1.35),
        dot(9.0, 12.0, 1.35),
        dot(15.0, 12.0, 1.35),
        dot(9.0, 18.0, 1.35),
        dot(15.0, 18.0, 1.35),
    ]

    specs["chevron_left"] = [
        poly([(15.2, 5.2), (8.6, 12.0), (15.2, 18.8)]),
    ]

    specs["chevron_right"] = [
        poly([(8.8, 5.2), (15.4, 12.0), (8.8, 18.8)]),
    ]

    specs["search"] = [
        circle(10.6, 10.6, 6.6),
        seg(15.4, 15.4, 20.4, 20.4),
    ]

    specs["key"] = [
        circle(8.2, 15.4, 4.4),
        seg(11.4, 12.2, 19.6, 4.0),
        seg(16.0, 7.6, 18.8, 10.4),
        seg(18.6, 5.0, 20.8, 7.2),
    ]

    specs["eye_off"] = [
        cbezier((2.8, 12.0), (6.0, 6.6), (18.0, 6.6), (21.2, 12.0)),
        cbezier((2.8, 12.0), (6.0, 17.4), (18.0, 17.4), (21.2, 12.0)),
        circle(12.0, 12.0, 2.7),
        seg(3.2, 3.2, 20.8, 20.8),
    ]

    specs["alert_triangle"] = [
        poly([(12.0, 3.8), (21.0, 19.5), (3.0, 19.5)], closed=True),
        seg(12.0, 9.2, 12.0, 13.6),
        dot(12.0, 16.5, 1.0),
    ]

    specs["clock"] = [
        circle(12.0, 12.0, 8.9),
        seg(12.0, 6.8, 12.0, 12.2),
        seg(12.0, 12.2, 15.8, 14.3),
    ]

    specs["sliders"] = [
        seg(5.5, 4.0, 5.5, 9.2),
        circle(5.5, 11.4, 2.2),
        seg(5.5, 13.6, 5.5, 20.0),
        seg(12.0, 4.0, 12.0, 13.8),
        circle(12.0, 16.0, 2.2),
        seg(12.0, 18.2, 12.0, 20.0),
        seg(18.5, 4.0, 18.5, 6.0),
        circle(18.5, 8.2, 2.2),
        seg(18.5, 10.4, 18.5, 20.0),
    ]

    specs["zap"] = [
        poly([(13.4, 2.8), (4.8, 13.4), (11.6, 13.4), (10.6, 21.2), (19.2, 10.6), (12.4, 10.6)], closed=True),
    ]

    specs["layers"] = [
        poly([(12.0, 3.4), (21.0, 8.0), (12.0, 12.6), (3.0, 8.0)], closed=True),
        poly([(3.0, 12.2), (12.0, 16.8), (21.0, 12.2)]),
        poly([(3.0, 16.2), (12.0, 20.8), (21.0, 16.2)]),
    ]

    return specs


ICON_SPECS = _build_icon_specs()


# ---------------------------------------------------------------------------
# Pure-stdlib RGBA PNG writer & 4x supersampled SDF rasterizer
# ---------------------------------------------------------------------------
def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def encode_rgba_png(width: int, height: int, alpha_bytes: bytes, rgb: tuple[int, int, int] = (255, 255, 255)) -> bytes:
    r, g, b = rgb
    rows = bytearray()
    idx = 0
    for _y in range(height):
        rows.append(0)  # filter type 0 (None)
        for _x in range(width):
            rows.append(r)
            rows.append(g)
            rows.append(b)
            rows.append(alpha_bytes[idx])
            idx += 1
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(rows), 9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def rasterize_icon_alpha(shapes: list[SdfFn | tuple[str, SdfFn]], size: int) -> bytes:
    stroke_px = STROKE_PX_BY_SIZE.get(size, 1.40)
    half_stroke = (stroke_px * 24.0 / float(size)) * 0.5
    ss = SUPERSAMPLE
    scale = 24.0 / float(size * ss)
    aa = max(0.04, scale * 0.65)
    inv_aa = 1.0 / aa
    inv_samples = 1.0 / float(ss * ss)

    stroke_fns: list[SdfFn] = []
    fill_fns: list[SdfFn] = []
    for sh in shapes:
        if isinstance(sh, tuple):
            fill_fns.append(sh[1])
        else:
            stroke_fns.append(sh)

    out = bytearray(size * size)
    for py in range(size):
        base_y = py * ss
        for px in range(size):
            base_x = px * ss
            acc = 0.0
            for sy in range(ss):
                vy = (base_y + sy + 0.5) * scale
                for sx in range(ss):
                    vx = (base_x + sx + 0.5) * scale
                    cov = 0.0
                    if stroke_fns:
                        d_min = 1e9
                        for fn in stroke_fns:
                            d = fn(vx, vy)
                            if d < d_min:
                                d_min = d
                        c = 0.5 + (half_stroke - d_min) * inv_aa
                        if c > cov:
                            cov = 1.0 if c >= 1.0 else (0.0 if c <= 0.0 else c)
                    if fill_fns and cov < 1.0:
                        d_min = 1e9
                        for fn in fill_fns:
                            d = fn(vx, vy)
                            if d < d_min:
                                d_min = d
                        c = 0.5 + (-d_min) * inv_aa
                        if c > cov:
                            cov = 1.0 if c >= 1.0 else (0.0 if c <= 0.0 else c)
                    acc += cov
            a = int(round(acc * inv_samples * 255.0))
            out[py * size + px] = 0 if a < 0 else (255 if a > 255 else a)
    return bytes(out)


def verify_png_bytes(data: bytes, expected_size: int) -> tuple[bool, str]:
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False, "invalid PNG signature"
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
    if (w, h, bit_depth, color_type) != (expected_size, expected_size, 8, 6):
        return False, f"unexpected header {(w, h, bit_depth, color_type)}"
    raw = zlib.decompress(bytes(idat))
    row_len = w * 4 + 1
    if len(raw) != h * row_len:
        return False, f"unexpected raw size {len(raw)}"
    has_transparent = False
    crisp_fg = 0
    nonzero = 0
    for y in range(h):
        base = y * row_len + 1
        for x in range(w):
            a = raw[base + x * 4 + 3]
            if a == 0:
                has_transparent = True
            else:
                nonzero += 1
                if a > 128:
                    crisp_fg += 1
    density = nonzero / float(w * h)
    if not has_transparent:
        return False, "missing transparent background pixels"
    if crisp_fg == 0:
        return False, "missing crisp foreground stroke pixels"
    if not (0.04 <= density <= 0.65):
        return False, f"stroke density {density:.3f} outside [0.04, 0.65]"
    return True, f"ok (density={density:.2f})"


def build_all(*, check_only: bool = False) -> int:
    if not check_only:
        ICONS_DIR.mkdir(parents=True, exist_ok=True)
    # Never create __init__.py inside ui/icons/ (would shadow ui/icons.py).
    init_file = ICONS_DIR / "__init__.py"
    if init_file.exists():
        print(f"ERROR: remove {init_file} so ui.icons resolves to ui/icons.py")
        return 1

    count = 0
    failures = 0
    for name in sorted(ICON_SPECS):
        shapes = ICON_SPECS[name]
        for size in SUPPORTED_SIZES:
            out_path = ICONS_DIR / f"{name}_{size}.png"
            expected_alpha = rasterize_icon_alpha(shapes, size)
            expected_png = encode_rgba_png(size, size, expected_alpha)
            if check_only:
                if not out_path.exists():
                    print(f"MISSING: {out_path}")
                    failures += 1
                    continue
                png = out_path.read_bytes()
                if png != expected_png:
                    print(f"FAIL: {name}_{size}.png -> bytes differ from regenerated PNG")
                    failures += 1
                    count += 1
                    continue
            else:
                png = expected_png
                out_path.write_bytes(png)
            ok, msg = verify_png_bytes(png, size)
            if not ok:
                print(f"FAIL: {name}_{size}.png -> {msg}")
                failures += 1
            count += 1
    print(f"{'Checked' if check_only else 'Built'} {count} PNG icons in {ICONS_DIR} ({failures} failures).")
    return 1 if failures else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Build Command Bento Lucide monochrome PNG icons.")
    ap.add_argument("--check", action="store_true", help="Verify existing icon PNGs without rewriting them.")
    args = ap.parse_args()
    return build_all(check_only=args.check)


if __name__ == "__main__":
    raise SystemExit(main())
