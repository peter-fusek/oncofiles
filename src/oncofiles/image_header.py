"""Image dimensions from the file header, without decoding (security review
2026-12-15: a small PNG / TIFF can declare a huge canvas that expands to GBs
of memory when decoded, a "decompression bomb"). Stdlib only.

``dimensions(data)`` returns ``(width, height)`` for PNG, JPEG, GIF, BMP,
TIFF, WebP and HEIC/HEIF, else None (unknown format or an unreadable header). Callers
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


# HEIC / HEIF (ISO base media): ``ftyp`` with a HEIF brand, then the image
# sizes in ``meta`` / ``iprp`` / ``ipco`` / ``ispe`` (#1618). Reads are bounded:
# a fixed number of boxes per level, only that one path, and the LARGEST
# declared size wins (a grid image lists its tiles and the full canvas).
_HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1", b"heif"}
_HEIF_MAX_BOXES = 64  # per level
_HEIF_MAX_SIZES = 64  # ispe boxes considered


def _iso_boxes(data: bytes, start: int, end: int):
    """(type, payload start, payload end) of the boxes in data[start:end];
    stops at the first malformed box or after ``_HEIF_MAX_BOXES``."""
    pos, seen = start, 0
    while pos + 8 <= end and seen < _HEIF_MAX_BOXES:
        size, kind = struct.unpack(">I4s", data[pos : pos + 8])
        head = 8
        if size == 1:
            if pos + 16 > end:
                return
            (size,) = struct.unpack(">Q", data[pos + 8 : pos + 16])
            head = 16
        elif size == 0:
            size = end - pos
        if size < head or pos + size > end:
            return
        yield kind, pos + head, pos + size
        pos += size
        seen += 1


def _heif(data: bytes):
    end = len(data)
    boxes = _iso_boxes(data, 0, end)
    first = next(boxes, None)
    if first is None or first[0] != b"ftyp":
        return None
    _kind, fs, fe = first
    brands = {data[i : i + 4] for i in range(fs, fe - 3, 4) if i != fs + 4}
    if not brands & _HEIF_BRANDS:
        return None
    best = None
    seen = 0
    for kind, ms, me in boxes:
        if kind != b"meta":
            continue
        for sub, ps, pe in _iso_boxes(data, ms + 4, me):  # meta is a full box
            if sub != b"iprp":
                continue
            for prop, cs, ce in _iso_boxes(data, ps, pe):
                if prop != b"ipco":
                    continue
                for item, ss, se in _iso_boxes(data, cs, ce):
                    if item != b"ispe" or se - ss < 12:
                        continue
                    seen += 1
                    if seen > _HEIF_MAX_SIZES:
                        return None
                    width, height = struct.unpack(">II", data[ss + 4 : ss + 12])
                    if not width or not height:
                        return None
                    if best is None or width * height > best[0] * best[1]:
                        best = (width, height)
        break  # one meta box (the file-level one)
    return best


def dimensions(data: bytes) -> tuple[int, int] | None:
    """(width, height) from the header, or None when unknown."""
    for reader in (_png, _jpeg, _gif, _bmp, _tiff, _webp, _heif):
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
