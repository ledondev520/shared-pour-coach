"""Rebuild shared_pour_coach/hal/assets/unifont16.bin.gz from an official GNU Unifont BDF.

    python3 tools/build_font.py unifont-17.0.03.bdf.gz

One 35-byte record per glyph, sorted by code point: uint16 code point, uint8 width (8 or 16),
32 bytes of 1-bit rows (narrow glyphs use the first 16 bytes).
"""
import gzip
import sys
from pathlib import Path

OUT = Path(__file__).parents[1] / "shared_pour_coach/hal/assets/unifont16.bin.gz"


def charset() -> set[int]:
    keep = {*range(0x20, 0x7F), *range(0xA1, 0x100), *map(ord, "℃½→←↑↓•–—…珈琲□")}
    for hi in range(0xA1, 0xF8):
        for lo in range(0xA1, 0xFF):
            try:
                keep.add(ord(bytes((hi, lo)).decode("gb2312")))
            except UnicodeDecodeError:
                pass
    return keep


def main(bdf: str) -> None:
    keep, glyphs, code, rows = charset(), {}, None, None
    with gzip.open(bdf, "rt", encoding="utf-8") as lines:
        for line in lines:
            if line.startswith("ENCODING "):
                code = int(line.split()[1])
            elif line.startswith("BITMAP"):
                rows = []
            elif line.startswith("ENDCHAR"):
                if code in keep:
                    glyphs[code] = (len(rows[0]) * 4, bytes.fromhex("".join(rows)).ljust(32, b"\0"))
                rows = None
            elif rows is not None:
                rows.append(line.strip())
    data = b"".join(c.to_bytes(2, "big") + bytes([w]) + bits for c, (w, bits) in sorted(glyphs.items()))
    OUT.write_bytes(gzip.compress(data, 9, mtime=0))
    print(f"{len(glyphs)} glyphs, {len(keep) - len(glyphs)} missing, {OUT.stat().st_size} bytes -> {OUT}")


if __name__ == "__main__":
    main(sys.argv[1])
