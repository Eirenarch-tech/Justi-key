"""Tight plate-region crops for visual confirmation of a high-certainty read.

A crop is stored only for a read that already passed the certainty policy.
It is sealed under the same disclosure key and record identity as the
observation, and it is opened only after a two-person disclosure, on the
confirmation step. The crop is a tight plate-region image: no full frame,
no surrounding scene, and no more resolution than is needed to read the
plate. These limits cannot prove a third-party image is only a plate, but
they reject sizes and shapes that look like a frame or a scene.

This is a privacy tradeoff. Even a tight plate crop can show a sliver of
the vehicle, a bumper sticker, or, if a feed sends a sloppy crop, more
than a plate. The crop exists so a reviewer can catch residual misreads
that pass the 0.98 threshold, not so the system can keep a photograph
of the stop.
"""
from __future__ import annotations

import base64
import binascii
import struct
import zlib


class CropError(ValueError):
    """The image is missing, unreadable, or exceeds the plate-crop limits."""


# Tight plate-region bounds. A typical North-American or EU plate crop
# is a wide, short rectangle of a few hundred pixels. A 16:9 frame, a
# face-centric still, or a high-resolution context shot will not fit.
MAX_CROP_BYTES = 16 * 1024
MAX_CROP_WIDTH = 400
MAX_CROP_HEIGHT = 160
MIN_CROP_WIDTH = 80
MIN_CROP_HEIGHT = 20
MIN_ASPECT = 1.5  # width / height; plates are wide
ALLOWED_TYPES = {"image/png", "image/jpeg"}

# Payload keys a feed may use. Third-party crops are optional.
CROP_KEYS = ("plate_crop", "plate_image", "crop")
TYPE_KEYS = ("plate_crop_type", "plate_image_type", "crop_type", "media_type")


class PlateCrop:
    """A validated tight plate-region image, ready to seal."""

    __slots__ = ("data", "media_type", "width", "height")

    def __init__(self, data, media_type, width, height):
        self.data = data
        self.media_type = media_type
        self.width = width
        self.height = height

    def as_data_url(self):
        return f"data:{self.media_type};base64,{base64.b64encode(self.data).decode('ascii')}"


def validate(data, media_type=None):
    """Accept a tight JPEG or PNG plate crop, or raise CropError."""
    if isinstance(data, PlateCrop):
        return data
    if not data:
        raise CropError("plate crop is empty")
    if isinstance(data, str):
        data, media_type = _from_text(data, media_type)
    if not isinstance(data, (bytes, bytearray)):
        raise CropError("plate crop must be bytes or base64")
    data = bytes(data)
    if len(data) > MAX_CROP_BYTES:
        raise CropError(
            f"plate crop exceeds {MAX_CROP_BYTES} bytes; only a tight plate-region "
            "image is accepted, never a full frame")
    inferred = _sniff(data)
    if media_type:
        media_type = media_type.lower().strip()
        if media_type == "image/jpg":
            media_type = "image/jpeg"
        if media_type not in ALLOWED_TYPES:
            raise CropError("plate crop must be image/png or image/jpeg")
        if inferred and media_type != inferred:
            raise CropError("plate crop type does not match the image bytes")
    else:
        media_type = inferred
    if media_type not in ALLOWED_TYPES:
        raise CropError("plate crop must be image/png or image/jpeg")
    width, height = _dimensions(data, media_type)
    _check_dimensions(width, height)
    return PlateCrop(data, media_type, width, height)


def extract(payload):
    """Pull an optional crop from an ingest payload. None if omitted."""
    if not isinstance(payload, dict):
        return None
    raw = None
    hinted_type = None
    for key in CROP_KEYS:
        if key in payload and payload[key] not in (None, ""):
            raw = payload[key]
            break
    if raw is None:
        return None
    for key in TYPE_KEYS:
        if payload.get(key):
            hinted_type = payload[key]
            break
    if isinstance(raw, dict):
        hinted_type = raw.get("media_type") or raw.get("type") or hinted_type
        raw = raw.get("data") or raw.get("bytes") or raw.get("image")
    return validate(raw, hinted_type)


def render_plate(plate):
    """Synthesize a tight monochrome plate-region PNG of the plate text.

    Used by the demo, the simulator, and tests. It is not a camera still:
    there is no scene, no vehicle, and no face, only the characters a
    reviewer would compare against the disclosed read.
    """
    text = "".join(ch for ch in (plate or "").upper() if ch.isalnum() or ch in "- ")
    if not text:
        text = "PLATE"
    scale = 4
    pad_x, pad_y = 10, 8
    glyph_w, glyph_h, gap = 5 * scale, 7 * scale, scale
    inner_w = len(text) * (glyph_w + gap) - gap
    width = max(MIN_CROP_WIDTH, inner_w + 2 * pad_x)
    height = max(MIN_CROP_HEIGHT, glyph_h + 2 * pad_y)
    # Keep the synthetic crop comfortably inside the limits.
    if width > MAX_CROP_WIDTH or height > MAX_CROP_HEIGHT:
        raise CropError("synthetic plate crop would exceed the size limits")
    origin_x = (width - inner_w) // 2
    origin_y = (height - glyph_h) // 2
    # RGB rows: dark characters on a light plate, thin border.
    rows = []
    white, black, border = b"\xf4\xf1\xe0", b"\x1a\x1a\x1a", b"\x33\x33\x33"
    for y in range(height):
        row = bytearray()
        for x in range(width):
            if x == 0 or y == 0 or x == width - 1 or y == height - 1:
                row += border
                continue
            ink = False
            if origin_x <= x < origin_x + inner_w and origin_y <= y < origin_y + glyph_h:
                cx = x - origin_x
                cy = y - origin_y
                index = cx // (glyph_w + gap)
                gx = cx % (glyph_w + gap)
                if gx < glyph_w:
                    ink = _glyph_bit(text[index], gx // scale, cy // scale)
            row += black if ink else white
        rows.append(bytes(row))
    return validate(_png(width, height, rows), "image/png")


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------

def _from_text(text, media_type):
    text = text.strip()
    if text.startswith("data:"):
        header, _, rest = text.partition(",")
        # data:image/png;base64,<payload>
        kind = header[5:].split(";")[0].strip().lower()
        if kind == "image/jpg":
            kind = "image/jpeg"
        media_type = media_type or kind
        text = rest
    try:
        return base64.b64decode(text, validate=True), media_type
    except (binascii.Error, ValueError) as exc:
        raise CropError("plate crop is not valid base64") from exc


def _sniff(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    return None


def _check_dimensions(width, height):
    if width > MAX_CROP_WIDTH or height > MAX_CROP_HEIGHT:
        raise CropError(
            f"plate crop is {width}x{height}px; the limit is "
            f"{MAX_CROP_WIDTH}x{MAX_CROP_HEIGHT} so a full frame cannot be stored")
    if width < MIN_CROP_WIDTH or height < MIN_CROP_HEIGHT:
        raise CropError(
            f"plate crop is {width}x{height}px; it is too small to read a plate")
    if (width / height) < MIN_ASPECT:
        raise CropError(
            "plate crop is not a wide plate-region rectangle; "
            "taller images are refused so a face or scene cannot slip in")


def _dimensions(data, media_type):
    try:
        if media_type == "image/png":
            return _png_size(data)
        return _jpeg_size(data)
    except CropError:
        raise
    except Exception as exc:
        raise CropError("plate crop could not be parsed") from exc


def _png_size(data):
    if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise CropError("plate crop is not a valid PNG")
    length = struct.unpack(">I", data[8:12])[0]
    if data[12:16] != b"IHDR" or length < 13:
        raise CropError("plate crop is not a valid PNG")
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def _jpeg_size(data):
    if not data.startswith(b"\xff\xd8"):
        raise CropError("plate crop is not a valid JPEG")
    i, n = 2, len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker == 0xDA:  # SOS; size should have appeared already
            break
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if i + 3 >= n:
            break
        seglen = struct.unpack(">H", data[i + 2:i + 4])[0]
        # SOF0 / SOF1 / SOF2 (baseline, extended, progressive)
        if marker in (0xC0, 0xC1, 0xC2) and seglen >= 7:
            height, width = struct.unpack(">HH", data[i + 5:i + 9])
            return width, height
        i += 2 + seglen
    raise CropError("JPEG plate crop has no readable size")


def _png(width, height, rows):
    def chunk(tag, payload):
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    raw = b"".join(b"\x00" + row for row in rows)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


# 5x7 glyphs, bit 4 is the leftmost pixel of the row.
_FONT = {
    "0": (0b01110, 0b10001, 0b10011, 0b10101, 0b11001, 0b10001, 0b01110),
    "1": (0b00100, 0b01100, 0b00100, 0b00100, 0b00100, 0b00100, 0b01110),
    "2": (0b01110, 0b10001, 0b00001, 0b00010, 0b00100, 0b01000, 0b11111),
    "3": (0b01110, 0b10001, 0b00001, 0b00110, 0b00001, 0b10001, 0b01110),
    "4": (0b00010, 0b00110, 0b01010, 0b10010, 0b11111, 0b00010, 0b00010),
    "5": (0b11111, 0b10000, 0b11110, 0b00001, 0b00001, 0b10001, 0b01110),
    "6": (0b01110, 0b10000, 0b11110, 0b10001, 0b10001, 0b10001, 0b01110),
    "7": (0b11111, 0b00001, 0b00010, 0b00100, 0b01000, 0b01000, 0b01000),
    "8": (0b01110, 0b10001, 0b10001, 0b01110, 0b10001, 0b10001, 0b01110),
    "9": (0b01110, 0b10001, 0b10001, 0b01111, 0b00001, 0b10001, 0b01110),
    "A": (0b01110, 0b10001, 0b10001, 0b11111, 0b10001, 0b10001, 0b10001),
    "B": (0b11110, 0b10001, 0b10001, 0b11110, 0b10001, 0b10001, 0b11110),
    "C": (0b01110, 0b10001, 0b10000, 0b10000, 0b10000, 0b10001, 0b01110),
    "D": (0b11110, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b11110),
    "E": (0b11111, 0b10000, 0b10000, 0b11110, 0b10000, 0b10000, 0b11111),
    "F": (0b11111, 0b10000, 0b10000, 0b11110, 0b10000, 0b10000, 0b10000),
    "G": (0b01110, 0b10001, 0b10000, 0b10111, 0b10001, 0b10001, 0b01110),
    "H": (0b10001, 0b10001, 0b10001, 0b11111, 0b10001, 0b10001, 0b10001),
    "I": (0b01110, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b01110),
    "J": (0b00111, 0b00010, 0b00010, 0b00010, 0b00010, 0b10010, 0b01100),
    "K": (0b10001, 0b10010, 0b10100, 0b11000, 0b10100, 0b10010, 0b10001),
    "L": (0b10000, 0b10000, 0b10000, 0b10000, 0b10000, 0b10000, 0b11111),
    "M": (0b10001, 0b11011, 0b10101, 0b10101, 0b10001, 0b10001, 0b10001),
    "N": (0b10001, 0b11001, 0b10101, 0b10011, 0b10001, 0b10001, 0b10001),
    "O": (0b01110, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01110),
    "P": (0b11110, 0b10001, 0b10001, 0b11110, 0b10000, 0b10000, 0b10000),
    "Q": (0b01110, 0b10001, 0b10001, 0b10001, 0b10101, 0b10010, 0b01101),
    "R": (0b11110, 0b10001, 0b10001, 0b11110, 0b10100, 0b10010, 0b10001),
    "S": (0b01110, 0b10001, 0b10000, 0b01110, 0b00001, 0b10001, 0b01110),
    "T": (0b11111, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100),
    "U": (0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01110),
    "V": (0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01010, 0b00100),
    "W": (0b10001, 0b10001, 0b10001, 0b10101, 0b10101, 0b10101, 0b01010),
    "X": (0b10001, 0b10001, 0b01010, 0b00100, 0b01010, 0b10001, 0b10001),
    "Y": (0b10001, 0b10001, 0b01010, 0b00100, 0b00100, 0b00100, 0b00100),
    "Z": (0b11111, 0b00001, 0b00010, 0b00100, 0b01000, 0b10000, 0b11111),
    "-": (0b00000, 0b00000, 0b00000, 0b11111, 0b00000, 0b00000, 0b00000),
    " ": (0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000),
}


def _glyph_bit(ch, x, y):
    rows = _FONT.get(ch)
    if rows is None or not (0 <= y < 7 and 0 <= x < 5):
        return False
    return bool(rows[y] & (1 << (4 - x)))


