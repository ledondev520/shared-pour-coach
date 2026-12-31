"""A small RGB canvas with Chinese text, PPM and PNG output, using only the stdlib.

Glyphs come from a 16 px bitmap font. They are enlarged with the Scale2x/Scale3x rules, then averaged
2:1, which turns staircase edges into clean anti-aliased ones at 24 to 128 px.
"""
from __future__ import annotations

import gzip
import struct
import zlib
from functools import lru_cache
from pathlib import Path

RGB = tuple[int, int, int]
SIZES = (16, 24, 32, 48, 64, 80, 96, 128)
_FACTORS = {16: (2,), 24: (3,), 32: (2, 2), 48: (3, 2), 64: (2, 2, 2), 96: (3, 2, 2), 128: (2, 2, 2, 2)}


def rgb(color: str) -> RGB:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


@lru_cache(1)
def _font() -> dict[int, tuple[int, bytes]]:
    data = gzip.decompress((Path(__file__).parent / "assets/unifont16.bin.gz").read_bytes())
    return {int.from_bytes(data[i:i + 2], "big"): (data[i + 2], data[i + 3:i + 35]) for i in range(0, len(data), 35)}


def _enlarge(grid: list[list[int]], n: int) -> list[list[int]]:
    """Scale2x / Scale3x on a 1-bit grid."""
    h, w, out = len(grid), len(grid[0]), []
    for y in range(h):
        up, row, down = grid[y - 1] if y else grid[y], grid[y], grid[y + 1] if y < h - 1 else grid[y]
        lines: list[list[int]] = [[] for _ in range(n)]
        for x in range(w):
            e, b, d = row[x], up[x], row[x - 1] if x else row[x]
            f, g = row[x + 1] if x < w - 1 else row[x], down[x]
            if b == g or d == f:
                for line in lines:
                    line.extend([e] * n)
            elif n == 2:
                lines[0].extend((d if d == b else e, f if b == f else e))
                lines[1].extend((d if d == g else e, f if g == f else e))
            else:
                a, c = up[x - 1] if x else up[x], up[x + 1] if x < w - 1 else up[x]
                k, m = down[x - 1] if x else down[x], down[x + 1] if x < w - 1 else down[x]
                lines[0].extend((d if d == b else e, b if (d == b and e != c) or (b == f and e != a) else e, f if b == f else e))
                lines[1].extend((d if (d == b and e != k) or (d == g and e != a) else e, e,
                                 f if (b == f and e != m) or (g == f and e != c) else e))
                lines[2].extend((d if d == g else e, g if (d == g and e != m) or (g == f and e != k) else e, f if g == f else e))
        out.extend(lines)
    return out


@lru_cache(2048)
def _glyph(char: str, size: int) -> tuple[int, tuple[tuple[tuple[int, int, int], ...], ...]]:
    """Width plus, for each row, runs of (start, length, coverage 1..4)."""
    width, bits = _font().get(ord(char)) or _font()[ord("□")]
    step = width // 8
    grid = [[bits[y * step + (x >> 3)] >> (7 - (x & 7)) & 1 for x in range(width)] for y in range(16)]
    base_size = size if size in _FACTORS else next((s for s in _FACTORS if s >= size), 128)
    for n in _FACTORS[base_size]:
        grid = _enlarge(grid, n)
    rows = []
    if size in _FACTORS:
        for y in range(0, len(grid), 2):
            a, b, runs = grid[y], grid[y + 1], []
            for x in range(0, len(a), 2):
                cover = a[x] + a[x + 1] + b[x] + b[x + 1]
                if cover and runs and runs[-1][2] == cover and runs[-1][0] + runs[-1][1] == x // 2:
                    runs[-1] = (runs[-1][0], runs[-1][1] + 1, cover)
                elif cover:
                    runs.append((x // 2, 1, cover))
            rows.append(tuple(runs))
    else:
        src_h, src_w = len(grid), len(grid[0])
        out_w, out_h = width * size // 16, size
        for oy in range(out_h):
            sy0 = oy * src_h // out_h
            sy1 = min(src_h - 1, (oy * 2 + 1) * src_h // (out_h * 2))
            a, b, runs = grid[sy0], grid[sy1], []
            for ox in range(out_w):
                sx0 = ox * src_w // out_w
                sx1 = min(src_w - 1, (ox * 2 + 1) * src_w // (out_w * 2))
                cover = a[sx0] + a[sx1] + b[sx0] + b[sx1]
                if cover and runs and runs[-1][2] == cover and runs[-1][0] + runs[-1][1] == ox:
                    runs[-1] = (runs[-1][0], runs[-1][1] + 1, cover)
                elif cover:
                    runs.append((ox, 1, cover))
            rows.append(tuple(runs))
    return width * size // 16, tuple(rows)


def text_width(text: str, size: int) -> int:
    font = _font()
    return sum((font.get(ord(c)) or (16,))[0] for c in text) * size // 16


class Raster:
    def __init__(self, width: int, height: int, color: RGB = (0, 0, 0), data: bytes | None = None) -> None:
        self.width, self.height = width, height
        self.px = bytearray(data if data is not None else bytes(color) * (width * height))
        if len(self.px) != width * height * 3:
            raise ValueError("pixel data does not match the size")

    def rect(self, x: int, y: int, w: int, h: int, color: RGB, radius: int = 0) -> None:
        radius = min(radius, w // 2, h // 2)
        for row in range(max(0, y), min(self.height, y + h)):
            edge = min(row - y, y + h - 1 - row)
            inset = 0 if edge >= radius else round(radius - (radius ** 2 - (radius - edge - 0.5) ** 2) ** 0.5)
            left, right = max(0, x + inset), min(self.width, x + w - inset)
            if right > left:
                self.px[(row * self.width + left) * 3:(row * self.width + right) * 3] = bytes(color) * (right - left)

    def text(self, x: int, y: int, text: str, size: int, color: RGB, bold: bool = False) -> None:
        """Draw with the top-left corner at (x, y); anything outside the canvas is clipped."""
        if bold:  # overstrike: the font has one weight
            self.text(x + max(1, size // 32), y, text, size, color)
        solid = bytes(color)
        for char in text:
            width, rows = _glyph(char, size)
            for dy, runs in enumerate(rows):
                if not 0 <= y + dy < self.height:
                    continue
                for start, length, cover in runs:
                    left, right = max(0, x + start), min(self.width, x + start + length)
                    if right <= left:
                        continue
                    at, end = ((y + dy) * self.width + left) * 3, ((y + dy) * self.width + right) * 3
                    if cover == 4:
                        self.px[at:end] = solid * (right - left)
                    else:
                        for i in range(at, end):
                            self.px[i] += (color[i % 3] - self.px[i]) * cover // 4
            x += width

    def image(self, x: int, y: int, w: int, h: int, source: Raster) -> None:
        """Nearest-neighbour copy of another raster into the given box, which must be on the canvas."""
        columns = [sx * source.width // w * 3 for sx in range(w)]
        for dy in range(h):
            base = dy * source.height // h * source.width * 3
            row = b"".join(source.px[base + c:base + c + 3] for c in columns)
            at = ((y + dy) * self.width + x) * 3
            self.px[at:at + w * 3] = row

    def ppm(self) -> bytes:
        return b"P6\n%d %d\n255\n" % (self.width, self.height) + bytes(self.px)

    def png(self) -> bytes:
        def chunk(kind: bytes, body: bytes) -> bytes:
            return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

        stride = self.width * 3
        lines = b"".join(b"\0" + self.px[i:i + stride] for i in range(0, len(self.px), stride))
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", self.width, self.height, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(lines, 6)) + chunk(b"IEND", b""))


def read_ppm(data: bytes) -> Raster:
    """Parse the binary PPM this module writes."""
    parts = data.split(b"\n", 3)
    if len(parts) != 4 or parts[0] != b"P6" or parts[2] != b"255":
        raise ValueError("not a binary PPM")
    width, height = map(int, parts[1].split())
    return Raster(width, height, data=parts[3])
