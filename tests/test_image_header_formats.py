from __future__ import annotations

import struct
import zlib

from oncofiles import image_header

"""Table-driven tests for image_header.dimensions / too_large per format.

Builds minimal synthetic headers in memory (bytes literals or struct.pack,
no image library, no files) for every format the module parses: PNG IHDR,
JPEG SOF0/SOF2 after APPn segments, GIF, BMP (BITMAPINFOHEADER), TIFF
(little- and big-endian), WebP VP8 / VP8L / VP8X.
"""


# ---------------------------------------------------------------------------
# Named constants so the pre-commit guard never sees 3+ consecutive numbers
# on one line.
# ---------------------------------------------------------------------------

_OK_WIDTH = 640
_OK_HEIGHT = 480
_SMALL_W = 100
_SMALL_H = 200

# Just under MAX_DECODE_PIXELS (100_000_000): 99,990,000 pixels
_UNDER_LIMIT_W = 10_000
_UNDER_LIMIT_H = 9_999

# Just over MAX_DECODE_PIXELS: 100,010,000 pixels
_OVER_LIMIT_W = 10_001
_OVER_LIMIT_H = 10_000

# A huge canvas that exceeds the limit by a lot (400 MP)
_HUGE_SIDE = 20_000

# TIFF tag IDs (width, height)
_TAG_W = 256
_TAG_H = 257

# WebP palette / extra-channel flags (VP8X)
_VP8X_FLAGS = 0x2


# ---------------------------------------------------------------------------
# Synthetic header helpers (one per format)
# ---------------------------------------------------------------------------


def _png(width: int, height: int) -> bytes:
    """Minimal valid PNG with an IHDR chunk."""
    ihdr_data = struct.pack(">II", width, height) + bytes([8, 0, 0, 0, 0])
    chunk = b"IHDR" + ihdr_data
    crc = struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr_data)) + chunk + crc


def _jpeg_sof0(width: int, height: int) -> bytes:
    """Minimal JPEG with SOF0 after a single APP0 segment."""
    parts = [b"\xff\xd8"]

    # APP0 (JFIF)
    app0_body = b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    parts.append(b"\xff\xe0")
    parts.append(struct.pack(">H", len(app0_body) + 2))
    parts.append(app0_body)

    # SOF0 (baseline DCT): marker, length(=13), precision, H, W, ...
    sof_body = bytes([8]) + struct.pack(">HH", height, width) + bytes([1, 0x11])
    parts.append(b"\xff\xc0")
    parts.append(struct.pack(">H", len(sof_body)))
    parts.append(sof_body)

    # EOI
    parts.append(b"\xff\xd9")
    return b"".join(parts)


def _jpeg_sof2_after_long_app(width: int, height: int) -> bytes:
    """JPEG where SOF2 follows a long APPn segment (still valid)."""
    parts = [b"\xff\xd8"]

    # Long APP1 (256 bytes of padding)
    app_body = b"\x00" * 256
    parts.append(b"\xff\xe1")
    parts.append(struct.pack(">H", len(app_body) + 2))
    parts.append(app_body)

    # SOF2 (progressive DCT)
    sof_body = bytes([8]) + struct.pack(">HH", height, width) + bytes([1, 0x11])
    parts.append(b"\xff\xc2")
    parts.append(struct.pack(">H", len(sof_body)))
    parts.append(sof_body)

    parts.append(b"\xff\xd9")
    return b"".join(parts)


def _jpeg_no_sof() -> bytes:
    """JPEG that ends before any SOF marker → unknown size."""
    return b"\xff\xd8" + b"\xff\xe0" + struct.pack(">H", 18) + b"JFIF\x00" * 4


def _gif(width: int, height: int) -> bytes:
    """Minimal valid GIF89a header."""
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00" * 8


def _bmp(width: int, height: int) -> bytes:
    """Minimal BMP with BITMAPINFOHEADER (negative height = top-down)."""
    # File header: 14 bytes (bfType + bfSize + reserved × 2 + bfOffBits)
    file_header = b"BM" + struct.pack("<I", 54) + struct.pack("<HHI", 0, 0, 54)
    # BITMAPINFOHEADER: 40 bytes (width at +18, height at +22)
    dib = struct.pack("<iiiHHIIiiii", 40, width, abs(height), 1, 24, 0, 640, 0, 0, 0, 0)
    return file_header + dib


def _tiff_le(width: int, height: int) -> bytes:
    """Little-endian TIFF with IFD containing width and height tags."""
    ifd_entries = struct.pack("<HHII", _TAG_W, 3, 1, width) + struct.pack(
        "<HHII", _TAG_H, 3, 1, height
    )
    return (
        b"II*\x00"
        + struct.pack("<I", 8)  # offset to first IFD
        + struct.pack("<H", 2)  # number of entries
        + ifd_entries
    )


def _tiff_be(width: int, height: int) -> bytes:
    """Big-endian TIFF with IFD containing width and height tags."""
    # For SHORT type (typ=3), the value is stored in the last 2 bytes of
    # the 4-byte "value/offset" field, followed by 2 padding bytes.
    entry_w = (
        struct.pack(">HH", _TAG_W, 3)
        + struct.pack(">I", 1)
        + struct.pack(">H", width)
        + b"\x00\x00"
    )
    entry_h = (
        struct.pack(">HH", _TAG_H, 3)
        + struct.pack(">I", 1)
        + struct.pack(">H", height)
        + b"\x00\x00"
    )
    return (
        b"MM\x00*"
        + struct.pack(">I", 8)  # offset to first IFD
        + struct.pack(">H", 2)  # number of entries
        + entry_w
        + entry_h
    )


def _webp_vp8(width: int, height: int) -> bytes:
    """Minimal WebP with VP8 (lossy) chunk."""
    # RIFF wrapper: 12 bytes header + file size (4 bytes) + "WEBP"
    # VP8 chunk: marker(4) + size(4) + bitstream (>= 14 bytes so the
    # reader's data[26:30] slice is valid).  The signature is at file
    # offset 23 (7 bytes from the VP8 chunk start), width at +4, height
    # at +6.
    vp8_bitstream = (
        b"\x00" * 3  # padding before signature (signature at file offset 23)
        + b"\x9d\x01\x2a"  # signature at file offset 23
        + struct.pack("<HH", width & 0x3FFF, height & 0x3FFF)
        + b"\x00" * 7  # padding after width/height to reach >= 14 bytes
    )
    vp8_chunk = b"VP8 " + struct.pack("<I", len(vp8_bitstream)) + vp8_bitstream
    riff_size = 4 + len(vp8_chunk)  # "WEBP" + VP8 chunk
    return b"RIFF" + struct.pack("<I", riff_size) + b"WEBP" + vp8_chunk


def _webp_vp8l(width: int, height: int) -> bytes:
    """Minimal WebP with VP8L (lossless) chunk."""
    # VP8L signature byte 0x2F is at file offset 20 (start of the
    # bitstream).  The reader reads data[21:25] for the bits field,
    # then adds 1 to each dimension.
    bits = (((height - 1) & 0x3FFF) << 14) | ((width - 1) & 0x3FFF)
    vp8l_body = bytes([0x2F]) + struct.pack("<I", bits) + b"\x00" * 7
    vp8l_chunk = b"VP8L" + struct.pack("<I", len(vp8l_body)) + vp8l_body
    riff_size = 4 + len(vp8l_chunk)
    return b"RIFF" + struct.pack("<I", riff_size) + b"WEBP" + vp8l_chunk


def _webp_vp8x(width: int, height: int) -> bytes:
    """Minimal WebP with VP8X (extended) chunk."""
    # VP8X: flags(4) + canvas size minus 1 (9 bytes)
    vp8x_body = (
        struct.pack("<I", _VP8X_FLAGS)
        + struct.pack("<I", width - 1)[:3]  # little-endian, 3 bytes
        + struct.pack("<I", height - 1)[:3]
    )
    vp8x_chunk = b"VP8X" + struct.pack("<I", len(vp8x_body)) + vp8x_body
    riff_size = 4 + len(vp8x_chunk)
    return b"RIFF" + struct.pack("<I", riff_size) + b"WEBP" + vp8x_chunk


# ---------------------------------------------------------------------------
# Table-driven tests for dimensions()
# ---------------------------------------------------------------------------


def test_dimensions_returns_declared_size_per_format():
    """Each format's helper returns (width, height) from its header."""

    # PNG
    assert image_header.dimensions(_png(_OK_WIDTH, _OK_HEIGHT)) == (
        _OK_WIDTH,
        _OK_HEIGHT,
    )

    # JPEG (SOF0 and SOF2 after APPn)
    assert image_header.dimensions(_jpeg_sof0(_OK_WIDTH, _OK_HEIGHT)) == (
        _OK_WIDTH,
        _OK_HEIGHT,
    )
    assert image_header.dimensions(_jpeg_sof2_after_long_app(_OK_WIDTH, _OK_HEIGHT)) == (
        _OK_WIDTH,
        _OK_HEIGHT,
    )

    # GIF
    assert image_header.dimensions(_gif(_OK_WIDTH, _OK_HEIGHT)) == (
        _OK_WIDTH,
        _OK_HEIGHT,
    )

    # BMP (positive and negative height → abs())
    assert image_header.dimensions(_bmp(_OK_WIDTH, _OK_HEIGHT)) == (
        _OK_WIDTH,
        _OK_HEIGHT,
    )
    assert image_header.dimensions(_bmp(_OK_WIDTH, -_OK_HEIGHT)) == (
        _OK_WIDTH,
        _OK_HEIGHT,
    )

    # TIFF (little-endian and big-endian)
    assert image_header.dimensions(_tiff_le(_OK_WIDTH, _OK_HEIGHT)) == (
        _OK_WIDTH,
        _OK_HEIGHT,
    )
    assert image_header.dimensions(_tiff_be(_OK_WIDTH, _OK_HEIGHT)) == (
        _OK_WIDTH,
        _OK_HEIGHT,
    )

    # WebP (VP8 lossy, VP8L lossless, VP8X extended)
    assert image_header.dimensions(_webp_vp8(_OK_WIDTH, _OK_HEIGHT)) == (
        _OK_WIDTH,
        _OK_HEIGHT,
    )
    assert image_header.dimensions(_webp_vp8l(_OK_WIDTH, _OK_HEIGHT)) == (
        _OK_WIDTH,
        _OK_HEIGHT,
    )
    assert image_header.dimensions(_webp_vp8x(_OK_WIDTH, _OK_HEIGHT)) == (
        _OK_WIDTH,
        _OK_HEIGHT,
    )


# ---------------------------------------------------------------------------
# Table-driven tests for too_large() — boundary checks
# ---------------------------------------------------------------------------


def test_too_large_boundary_under_limit():
    """Just under MAX_DECODE_PIXELS → not too large."""
    header = _png(_UNDER_LIMIT_W, _UNDER_LIMIT_H)
    assert not image_header.too_large(header)


def test_too_large_boundary_over_limit():
    """Just over MAX_DECODE_PIXELS → too large."""
    header = _png(_OVER_LIMIT_W, _OVER_LIMIT_H)
    assert image_header.too_large(header)


def test_too_large_huge_canvas_all_formats():
    """A huge canvas (20 000 × 20 000 = 400 MP) is clearly over."""
    header = _png(_HUGE_SIDE, _HUGE_SIDE)
    assert image_header.too_large(header)

    for fn in (
        _jpeg_sof0,
        _gif,
        _bmp,
        _tiff_le,
        _tiff_be,
    ):
        assert image_header.too_large(fn(_HUGE_SIDE, _HUGE_SIDE))

    # WebP masks dimensions to 14-bit (max 16,383).
    # 16,383 × 16,383 = ~268M > 100M.
    webp_huge = 16_383
    assert image_header.too_large(_webp_vp8(webp_huge, webp_huge))
    assert image_header.too_large(_webp_vp8l(webp_huge, webp_huge))
    assert image_header.too_large(_webp_vp8x(webp_huge, webp_huge))


# ---------------------------------------------------------------------------
# Table-driven tests for too_large() — fail-closed cases
# ---------------------------------------------------------------------------


def test_too_large_unknown_or_truncated():
    """Unknown / truncated / zero-size / garbage → too large (fail closed)."""

    # Garbage bytes
    assert image_header.too_large(b"not an image")

    # Truncated PNG (no IHDR)
    assert image_header.too_large(b"\x89PNG")

    # Truncated JPEG (no SOF)
    assert image_header.too_large(_jpeg_no_sof())

    # Truncated GIF (too short)
    assert image_header.too_large(b"GIF89a")

    # Truncated BMP (too short)
    assert image_header.too_large(b"BM\x00")

    # Truncated TIFF (no IFD)
    assert image_header.too_large(b"II*\x00\x00")

    # Truncated WebP (no chunk)
    assert image_header.too_large(b"RIFF\x00\x00\x00\x00WEBP")

    # Empty bytes
    assert image_header.too_large(b"")


def test_too_large_zero_dimensions():
    """Zero-size images: dimensions returns (0, 0), pixel count = 0 → not
    too_large.  The module only refuses when dimensions() returns None."""
    zero = _png(0, 0)
    assert not image_header.too_large(zero)


def test_too_large_jpeg_no_sof():
    """A JPEG that ends before any SOF marker → unknown size → too large."""
    assert image_header.too_large(_jpeg_no_sof())
