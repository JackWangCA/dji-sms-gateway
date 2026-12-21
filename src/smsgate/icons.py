"""App icons as PNG, drawn with the standard library (iOS needs PNG Home Screen icons).

A violet-to-indigo gradient square with a white speech bubble. Cached after first render.
"""
import functools
import struct
import zlib

TOP = (0x7A, 0x73, 0xFF)      # soft violet
BOTTOM = (0x4B, 0x3F, 0xE0)   # deep indigo


def _png(width, height, rows):
    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + bytes(r) for r in rows)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _coverage(dist):
    """Anti-aliasing: signed distance (px, negative inside) -> 0..1 coverage."""
    return max(0.0, min(1.0, 0.5 - dist))


def _rounded_rect_dist(x, y, cx, cy, hw, hh, r):
    qx, qy = abs(x - cx) - (hw - r), abs(y - cy) - (hh - r)
    ox, oy = max(qx, 0.0), max(qy, 0.0)
    return (ox * ox + oy * oy) ** 0.5 + min(max(qx, qy), 0.0) - r


@functools.lru_cache(maxsize=4)
def icon(size):
    s = float(size)
    cx, cy = s * 0.5, s * 0.46
    hw, hh, r = s * 0.29, s * 0.21, s * 0.11
    dots = [(cx - s * 0.11, cy), (cx, cy), (cx + s * 0.11, cy)]
    dot_r = s * 0.032
    # tail: triangle below the bubble, left of centre
    t1, t2, t3 = (cx - s * 0.16, cy + hh - s * 0.02), (cx - s * 0.02, cy + hh - s * 0.02), (cx - s * 0.20, cy + hh + s * 0.12)

    def in_tail(px, py):
        def side(a, b):
            return (b[0] - a[0]) * (py - a[1]) - (b[1] - a[1]) * (px - a[0])
        d1, d2, d3 = side(t1, t2), side(t2, t3), side(t3, t1)
        return not ((d1 < 0 or d2 < 0 or d3 < 0) and (d1 > 0 or d2 > 0 or d3 > 0))

    rows = []
    for yi in range(size):
        y = yi + 0.5
        t = yi / max(1, size - 1)
        bg = [round(TOP[k] + (BOTTOM[k] - TOP[k]) * t) for k in range(3)]
        row = bytearray()
        for xi in range(size):
            x = xi + 0.5
            a = _coverage(_rounded_rect_dist(x, y, cx, cy, hw, hh, r))
            if a < 1 and in_tail(x, y):
                a = 1.0
            px = [bg[k] + (255 - bg[k]) * a for k in range(3)]
            if a > 0:
                for dx, dy in dots:
                    d = ((x - dx) ** 2 + (y - dy) ** 2) ** 0.5 - dot_r
                    c = _coverage(d)
                    if c:
                        px = [px[k] + (bg[k] - px[k]) * c for k in range(3)]
            row += bytes(int(v) for v in px)
        rows.append(row)
    return _png(size, size, rows)
