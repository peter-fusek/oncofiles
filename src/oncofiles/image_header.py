"""Image dimensions from the file header, without decoding (security review
2026-12-15: a small PNG / TIFF can declare a huge canvas that expands to GBs
of memory when decoded, a "decompression bomb"). Stdlib only.

``dimensions(data)`` returns ``(width, height)`` for PNG, JPEG, GIF, BMP,
TIFF and WebP, else None (unknown format or an unreadable header). Callers
refuse an image whose pixel count is unknown or above their limit.
"""

from __future__ import annotations

import struct

# One decoded RGB(A) pixel is up to four bytes: 100 MP is about 400 MB, the
# most one page may cost (a 50 MP phone photo is half of it).
MAX_DECODE_PIXELS = 100_000_000


def _png(data: bytes):
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24 and data[12:16] == b"IHDR":
        return struct.unpack(">II", data[16:24])
    return None


def _jpeg(data: bytes):
    if data[:2] != b"\xff\xd8":
        return None
    i, n = 2, len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        (length,) = struct.unpack(">H", data[i + 2 : i + 4])
        if length < 2:
            return None
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if i + 9 > n:
                return None
            height, width = struct.unpack(">HH", data[i + 5 : i + 9])
            return width, height
        i += 2 + length
    return None


def _gif(data: bytes):
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        return struct.unpack("<HH", data[6:10])
    return None


def _bmp(data: bytes):
    if data[:2] == b"BM" and len(data) >= 26:
        width, height = struct.unpack("<ii", data[18:26])
        return abs(width), abs(height)
    return None


def _tiff(data: bytes):
    if data[:4] == b"II*\x00":
        e = "<"
    elif data[:4] == b"MM\x00*":
        e = ">"
    else:
        return None
    try:
        (ifd,) = struct.unpack(e + "I", data[4:8])
        (count,) = struct.unpack(e + "H", data[ifd : ifd + 2])
        width = height = None
        for k in range(min(count, 512)):
            off = ifd + 2 + 12 * k
            tag, typ = struct.unpack(e + "HH", data[off : off + 4])
            if tag not in (256, 257):
                continue
            if typ == 3:  # SHORT
                (value,) = struct.unpack(e + "H", data[off + 8 : off + 10])
            elif typ == 4:  # LONG
                (value,) = struct.unpack(e + "I", data[off + 8 : off + 12])
            else:
                return None
            if tag == 256:
                width = value
            else:
                height = value
        return (width, height) if width and height else None
    except struct.error:
        return None


def _webp(data: bytes):
    if data[:4] != b"RIFF" or data[8:12] != b"WEBP" or len(data) < 30:
        return None
    chunk = data[12:16]
    if chunk == b"VP8X":
        width = 1 + int.from_bytes(data[24:27], "little")
        height = 1 + int.from_bytes(data[27:30], "little")
        return width, height
    if chunk == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
        width, height = struct.unpack("<HH", data[26:30])
        return width & 0x3FFF, height & 0x3FFF
    if chunk == b"VP8L" and data[20] == 0x2F:
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    return None


def dimensions(data: bytes) -> tuple[int, int] | None:
    """(width, height) from the header, or None when unknown."""
    for reader in (_png, _jpeg, _gif, _bmp, _tiff, _webp):
        try:
            size = reader(data)
        except (struct.error, IndexError):
            size = None
        if size:
            return int(size[0]), int(size[1])
    return None


def too_large(data: bytes, limit: int = MAX_DECODE_PIXELS) -> bool:
    """True when the image must not be decoded: unknown size or more than
    ``limit`` pixels (fail closed)."""
    size = dimensions(data)
    return size is None or size[0] * size[1] > limit
