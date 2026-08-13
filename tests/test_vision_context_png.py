from __future__ import annotations

import struct
import zlib

from src.polish.vision_context import _bitmap_to_png


def _png_payload(png: bytes) -> tuple[tuple[int, int], bytes]:
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    offset = 8
    dimensions: tuple[int, int] | None = None
    compressed = bytearray()
    while offset < len(png):
        length = struct.unpack(">I", png[offset : offset + 4])[0]
        kind = png[offset + 4 : offset + 8]
        payload = png[offset + 8 : offset + 8 + length]
        offset += 12 + length
        if kind == b"IHDR":
            dimensions = struct.unpack(">II", payload[:8])
        elif kind == b"IDAT":
            compressed.extend(payload)
        elif kind == b"IEND":
            break

    assert dimensions is not None
    return dimensions, zlib.decompress(bytes(compressed))


def test_bitmap_to_png_flips_bottom_up_bgra_to_top_down_rgba() -> None:
    # GetBitmapBits returns bottom-up BGRA rows. Each row here has four padding bytes.
    bitmap = bytes(
        [
            0,
            0,
            255,
            255,  # bottom-left: red
            0,
            255,
            0,
            255,  # bottom-right: green
            11,
            12,
            13,
            14,
            255,
            0,
            0,
            255,  # top-left: blue
            255,
            255,
            255,
            255,  # top-right: white
            21,
            22,
            23,
            24,
        ]
    )

    png = _bitmap_to_png(bitmap, width=2, height=2, bytes_per_line=12)

    assert png is not None
    dimensions, scanlines = _png_payload(png)
    assert dimensions == (2, 2)
    assert scanlines == bytes(
        [
            0,
            0,
            0,
            255,
            255,
            255,
            255,
            255,
            255,
            0,
            255,
            0,
            0,
            255,
            0,
            255,
            0,
            255,
        ]
    )


def test_bitmap_to_png_rejects_incomplete_bitmap() -> None:
    assert _bitmap_to_png(b"\0" * 7, width=2, height=1, bytes_per_line=8) is None
