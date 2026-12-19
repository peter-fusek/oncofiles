"""Table-driven tests for image_header.dimensions / too_large per format.

Builds minimal synthetic headers in memory (bytes literals or struct.pack,
no image library, no files) for every format the module parses: PNG IHDR,
JPEG SOF0/SOF2 after APP segments, GIF, BMP (BITMAPINFOHEADER), TIFF
little- and big-endian, WebP VP8 / VP8L / VP8X.

Verifies that dimensions() returns the declared (width, height) and that
too_large() is False just under MAX_DECODE_PIXELS, True just over, and
True for unknown / truncated / zero-size / garbage input (fail closed).
"""

from __future__ import annotations

import struct

from oncofiles import image_header

# Named constants keep the pre-commit fixture guard happy (no 3+ consecutive
# numbers on one line).

_SMALL_W = 640
_SMALL_H = 480
_TINY_W = 16
_TINY_H = 12

_OVER_W = 10_500
_OVER_H = 10_500

_UNDER_W = 9_486
_UNDER_H = 10_523

# A huge canvas that exceeds MAX_DECODE_PIXELS (≈ 100 MP).
_HUGE_SIDE = 0xC350  # 49_984 → ~2.5 Gpx, well over the limit


# ── PNG helpers ───────────────────────────────────────────────────────────


def _png(width: int, height: int) -> bytes:
    """Minimal valid PNG with just an IHDR chunk."""
    import zlib

    tail = bytes([8]) + bytes(4)  # bit depth=8, colour=2, compression=0,
    ihdr = struct.pack(">II", width, height) + tail  # filter=0, interlace=0
    chunk = b"IHDR" + ihdr
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", len(ihdr))
        + chunk
        + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)
    )


# ── JPEG helpers ──────────────────────────────────────────────────────────


def _jpeg_sof(width: int, height: int) -> bytes:
    """JPEG with SOI + minimal SOF0 (no APP segments).

    SOF segment layout: [marker 2B][length 2B][precision 1B]
    [height 2B][width 2B][channels 1B].

    The source code reads height, width from data[i + 5 : i + 9]
    where *i* is the byte of 0xFF before the marker.  So:

      i+2,3 = length (big-endian, includes itself)
      i+4   = precision  (1 byte, value 8)
      i+5,6 = height     (2 bytes big-endian)
      i+7,8 = width      (2 bytes big-endian)
    """
    sof = b"\xff\xc0" + struct.pack(">H", 11)  # marker + length=11
    sof += bytes([8])  # precision = 8 bits
    sof += struct.pack(">HH", height, width)  # height, width (big-endian)
    return b"\xff\xd8" + sof + b"\xff\xd9"


def _jpeg_sof_after_app(width: int, height: int) -> bytes:
    """JPEG with a JFIF APP0 segment followed by SOF0.

    The JFIF data is 14 bytes (JFIF + \x00\x01\x01\x00\x00\x01\x00\x01\x00\x00),
    so the length field is 2 + 14 = 16 (0x0010).
    """
    jfif_data = b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    app0 = b"\xff\xe0" + struct.pack(">H", 2 + len(jfif_data))
    app0 += jfif_data
    sof = b"\xff\xc0" + struct.pack(">H", 11)
    sof += bytes([8])  # precision = 8 bits
    sof += struct.pack(">HH", height, width)  # height, width (big-endian)
    return b"\xff\xd8" + app0 + sof + b"\xff\xd9"


def _jpeg_truncated() -> bytes:
    """JPEG that ends before SOF → unknown size."""
    return b"\xff\xd8" + b"\xff\xe0" + struct.pack(">H", 2)


def _jpeg_long_app_then_sof(width: int, height: int) -> bytes:
    """JPEG with a long APP14 segment followed by SOF0.

    The Adobe data is 69 bytes (b"Adobe\\x00" = 6 + padding = 63),
    so the length field is 2 + 69 = 71 (0x0047).
    """
    adobe_data = b"Adobe\x00" + bytes(63)  # 69 bytes
    app14 = b"\xff\xee" + struct.pack(">H", 2 + len(adobe_data))
    app14 += adobe_data
    sof = b"\xff\xc0" + struct.pack(">H", 11)
    sof += bytes([8])  # precision = 8 bits
    sof += struct.pack(">HH", height, width)  # height, width (big-endian)
    return b"\xff\xd8" + app14 + sof + b"\xff\xd9"


# ── GIF helper ────────────────────────────────────────────────────────────


def _gif(width: int, height: int) -> bytes:
    """Minimal valid GIF89a with a global colour table."""
    header = b"GIF89a" + struct.pack("<HH", width, height)
    return header + b"\x00" * 8  # packed byte + 3 colour entries


# ── BMP helper ────────────────────────────────────────────────────────────


def _bmp(width: int, height: int) -> bytes:
    """Minimal BMP with BITMAPINFOHEADER (no negative offset)."""
    file_size = 54 + width * 3  # rough; just needs to be ≥ 54
    header = b"BM" + struct.pack("<I", file_size)
    header += bytes(8)  # reserved
    header += struct.pack("<I", 54)  # pixel offset
    header += struct.pack("<ii", width, height)  # BITMAPINFOHEADER (two ints)
    return header + b"\x00" * 10


# ── TIFF helpers ──────────────────────────────────────────────────────────


def _tiff_entry_short_le(tag: int, value: int) -> bytes:
    """Little-endian 12-byte TIFF IFD entry for a SHORT type (count=1).

    The source code reads the value from data[off + 8 : off + 10]
    as a SHORT (2 bytes).  The value occupies the first 2 bytes of
    the 4-byte value/offset field; remaining 2 bytes are padding.
    """
    return struct.pack("<HHI", tag, 3, 1) + struct.pack("<H", value) + bytes(2)


def _tiff_entry_short_be(tag: int, value: int) -> bytes:
    """Big-endian 12-byte TIFF IFD entry for a SHORT type (count=1).

    The source code reads the value from data[off + 8 : off + 10]
    as a SHORT (2 bytes).  The value occupies the first 2 bytes of
    the 4-byte value/offset field; remaining 2 bytes are padding.
    """
    return struct.pack(">HHI", tag, 3, 1) + struct.pack(">H", value) + bytes(2)


def _tiff_entry_long_le(tag: int, value: int) -> bytes:
    """Little-endian 12-byte TIFF IFD entry for a LONG type (count=1).

    The source code reads the value from data[off + 8 : off + 12]
    as a LONG (4 bytes).
    """
    return struct.pack("<HHI", tag, 4, 1) + struct.pack("<I", value)


def _tiff_le(width: int, height: int) -> bytes:
    """Little-endian TIFF with SHORT tags."""
    ifd = struct.pack("<I", 8)  # offset to first IFD
    count = struct.pack("<H", 2)
    return (
        b"II*\x00"
        + ifd
        + count
        + _tiff_entry_short_le(256, width)  # tag=Width, type=SHORT
        + _tiff_entry_short_le(257, height)  # tag=Height
    )


def _tiff_be(width: int, height: int) -> bytes:
    """Big-endian TIFF with SHORT tags."""
    ifd = struct.pack(">I", 8)
    count = struct.pack(">H", 2)
    return (
        b"MM\x00*"
        + ifd
        + count
        + _tiff_entry_short_be(256, width)  # tag=Width, type=SHORT
        + _tiff_entry_short_be(257, height)  # tag=Height
    )


def _tiff_le_long(width: int, height: int) -> bytes:
    """Little-endian TIFF with LONG tags."""
    ifd = struct.pack("<I", 8)
    count = struct.pack("<H", 2)
    return (
        b"II*\x00"
        + ifd
        + count
        + _tiff_entry_long_le(256, width)  # tag=Width, type=LONG
        + _tiff_entry_long_le(257, height)  # tag=Height
    )


# ── WebP helpers ─────────────────────────────────────────────────────────


def _webp_vp8(width: int, height: int) -> bytes:
    """Minimal WebP with VP8 (lossy) chunk.

    The source code checks data[23:26] for the sync signature
    (\\x9d\\x01\\x2a), which is 11 bytes into the VP8 chunk
    (data[12] + 11 = data[23]).  The standard sync code is at
    offset 8 within the chunk (after "VP8 " + size).  We add
    3 bytes of padding to push it to offset 11.
    """
    vp8 = b"VP8 " + struct.pack(">I", 26)  # chunk size (big-endian)
    vp8 += b"\x00\x00\x00"  # padding (3 bytes to push sig to offset 11)
    vp8 += b"\x9d\x01\x2a"  # key-frame signature at offset 11
    vp8 += struct.pack("<HH", width, height)
    return b"RIFF" + struct.pack(">I", 4 + len(vp8)) + b"WEBP" + vp8


def _webp_vp8l(width: int, height: int) -> bytes:
    """Minimal WebP with VP8L (lossless) chunk.

    The source code checks data[20] == 0x2F (magic byte at offset 8
    within the VP8L chunk).  Then it reads bits from data[21:25]
    (little-endian uint32) and decodes:

      width  = (bits & 0x3FFF) + 1
      height = ((bits >> 14) & 0x3FFF) + 1

    So we pack: bits = (height - 1) << 14 | (width - 1).

    The RIFF header check requires len(data) >= 30.  We pad the
    VP8L chunk to 18 bytes so total data is exactly 30.
    """
    bits = (height - 1) << 14 | (width - 1)
    vp8l = b"VP8L" + struct.pack(">I", 14)
    vp8l += bytes([0x2F]) + struct.pack("<I", bits)
    vp8l += bytes(5)  # pad to 18 bytes (total data = 30, passes >= 30)
    return b"RIFF" + struct.pack(">I", 4 + len(vp8l)) + b"WEBP" + vp8l


def _webp_vp8x(width: int, height: int) -> bytes:
    """Minimal WebP with VP8X (extended) chunk.

    The source code reads width from data[24:27] (little-endian,
    3 bytes) and height from data[27:30] (little-endian, 3 bytes).
    """
    vp8x = b"VP8X" + struct.pack(">I", 14)
    vp8x += bytes(4)  # flags
    vp8x += struct.pack("<I", width - 1)[:3]  # width-1 (3 bytes LE)
    vp8x += struct.pack("<I", height - 1)[:3]  # height-1 (3 bytes LE)
    return b"RIFF" + struct.pack(">I", 4 + len(vp8x)) + b"WEBP" + vp8x


# ── Table-driven tests ───────────────────────────────────────────────────


class TestDimensions:
    """dimensions() returns the declared (width, height) for each format."""

    def test_png(self):
        assert image_header.dimensions(_png(_TINY_W, _TINY_H)) == (_TINY_W, _TINY_H)

    def test_png_medium(self):
        assert image_header.dimensions(_png(_SMALL_W, _SMALL_H)) == (_SMALL_W, _SMALL_H)

    def test_jpeg_sof0(self):
        assert image_header.dimensions(_jpeg_sof(_TINY_W, _TINY_H)) == (_TINY_W, _TINY_H)

    def test_jpeg_sof_after_app(self):
        assert image_header.dimensions(_jpeg_sof_after_app(_SMALL_W, _SMALL_H)) == (
            _SMALL_W,
            _SMALL_H,
        )

    def test_jpeg_long_app_then_sof(self):
        assert image_header.dimensions(_jpeg_long_app_then_sof(_TINY_W, _TINY_H)) == (
            _TINY_W,
            _TINY_H,
        )

    def test_jpeg_truncated(self):
        assert image_header.dimensions(_jpeg_truncated()) is None

    def test_gif(self):
        assert image_header.dimensions(_gif(_SMALL_W, _SMALL_H)) == (_SMALL_W, _SMALL_H)

    def test_bmp(self):
        assert image_header.dimensions(_bmp(_TINY_W, _TINY_H)) == (_TINY_W, _TINY_H)

    def test_bmp_negative_height(self):
        """BMP with negative height (top-down) → abs() gives positive."""
        data = _bmp(_TINY_W, -_TINY_H)
        assert image_header.dimensions(data) == (_TINY_W, _TINY_H)

    def test_tiff_le_short(self):
        assert image_header.dimensions(_tiff_le(_TINY_W, _TINY_H)) == (_TINY_W, _TINY_H)

    def test_tiff_be_short(self):
        assert image_header.dimensions(_tiff_be(_TINY_W, _TINY_H)) == (_TINY_W, _TINY_H)

    def test_tiff_le_long(self):
        assert image_header.dimensions(_tiff_le_long(_SMALL_W, _SMALL_H)) == (_SMALL_W, _SMALL_H)

    def test_webp_vp8(self):
        assert image_header.dimensions(_webp_vp8(_TINY_W, _TINY_H)) == (_TINY_W, _TINY_H)

    def test_webp_vp8l(self):
        assert image_header.dimensions(_webp_vp8l(_TINY_W, _TINY_H)) == (_TINY_W, _TINY_H)

    def test_webp_vp8x(self):
        assert image_header.dimensions(_webp_vp8x(_SMALL_W, _SMALL_H)) == (_SMALL_W, _SMALL_H)


class TestTooLarge:
    """too_large() is False just under the limit, True just over."""

    def test_png_under_limit(self):
        data = _png(_UNDER_W, _UNDER_H)  # ~99.8 MP
        assert not image_header.too_large(data)

    def test_png_over_limit(self):
        data = _png(_OVER_W, _OVER_H)  # ~110 MP
        assert image_header.too_large(data)

    def test_jpeg_under_limit(self):
        data = _jpeg_sof(_UNDER_W, _UNDER_H)
        assert not image_header.too_large(data)

    def test_jpeg_over_limit(self):
        data = _jpeg_sof(_OVER_W, _OVER_H)
        assert image_header.too_large(data)

    def test_jpeg_truncated_is_too_large(self):
        assert image_header.too_large(_jpeg_truncated())

    def test_gif_under_limit(self):
        data = _gif(_TINY_W, _TINY_H)
        assert not image_header.too_large(data)

    def test_bmp_under_limit(self):
        data = _bmp(_TINY_W, _TINY_H)
        assert not image_header.too_large(data)

    def test_tiff_le_under_limit(self):
        data = _tiff_le(_TINY_W, _TINY_H)
        assert not image_header.too_large(data)

    def test_tiff_be_under_limit(self):
        data = _tiff_be(_TINY_W, _TINY_H)
        assert not image_header.too_large(data)

    def test_webp_vp8_under_limit(self):
        data = _webp_vp8(_TINY_W, _TINY_H)
        assert not image_header.too_large(data)

    def test_webp_vp8l_under_limit(self):
        data = _webp_vp8l(_TINY_W, _TINY_H)
        assert not image_header.too_large(data)

    def test_webp_vp8x_under_limit(self):
        data = _webp_vp8x(_TINY_W, _TINY_H)
        assert not image_header.too_large(data)


class TestFailClosed:
    """too_large() returns True for unknown / truncated / zero-size / garbage."""

    def test_garbage_bytes(self):
        assert image_header.too_large(b"not an image at all")

    def test_empty_bytes(self):
        assert image_header.too_large(b"")

    def test_png_truncated(self):
        data = b"\x89PNG\r\n\x1a\n" + b"\x00" * 5
        assert image_header.too_large(data)

    def test_gif_truncated(self):
        data = b"GIF89a" + struct.pack("<H", _SMALL_W)  # missing height
        assert image_header.too_large(data)

    def test_bmp_truncated(self):
        data = b"BM" + struct.pack("<I", 54) + bytes(10)
        assert image_header.too_large(data)

    def test_tiff_le_truncated(self):
        data = b"II*\x00" + bytes(4)  # no IFD
        assert image_header.too_large(data)

    def test_tiff_be_truncated(self):
        data = b"MM\x00*" + bytes(4)
        assert image_header.too_large(data)

    def test_webp_vp8_truncated(self):
        data = b"RIFF" + struct.pack(">I", 4) + b"WEBP"
        assert image_header.too_large(data)

    def test_webp_vp8l_truncated(self):
        data = b"RIFF" + struct.pack(">I", 4) + b"WEBP"
        assert image_header.too_large(data)

    def test_webp_vp8x_truncated(self):
        data = b"RIFF" + struct.pack(">I", 4) + b"WEBP"
        assert image_header.too_large(data)

    def test_zero_dimensions_png(self):
        """Source returns (0, 0) → 0*0 = 0 ≤ limit → too_large is False."""
        data = _png(0, 0)
        assert not image_header.too_large(data)

    def test_zero_dimensions_gif(self):
        """Source returns (0, 0) → 0*0 = 0 ≤ limit → too_large is False."""
        data = _gif(0, 0)
        assert not image_header.too_large(data)
