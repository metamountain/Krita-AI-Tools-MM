"""QImage <-> byte helpers with explicit scanline (stride) handling.

Krita's ``Selection.setPixelData`` expects *tightly packed* ``w * h`` bytes,
while Qt scanlines are commonly padded to a 4-byte boundary. Every conversion
here therefore strips or re-adds the padding row by row - never by passing
``constBits()`` straight through.

Only PyQt6 + stdlib are used (no numpy/PIL), matching the plugin constraints.
All heavy per-pixel work uses C-speed primitives (``bytes.translate`` and
extended slice assignment), never Python-level per-pixel loops.
"""

from __future__ import annotations

from PyQt6.QtCore import QByteArray
from PyQt6.QtGui import QColor, QImage


def extract_tight_rows(buf: bytes, width: int, height: int, stride: int) -> bytes:
    """Strip Qt scanline padding from ``buf`` row by row (pure stdlib).

    ``buf`` must contain at least ``stride * height`` bytes; the result is
    ``width * height`` bytes with each row truncated to ``width``.
    """
    if stride <= 0:
        raise ValueError("stride must be positive")
    if stride == width:
        return bytes(buf[: width * height])
    out = bytearray()
    for y in range(height):
        start = y * stride
        out += buf[start : start + width]
    return bytes(out)


def image_raw_bytes(img: QImage) -> bytes:
    """Raw pixel bytes of ``img`` (stride * height), via constBits/setsize."""
    size = img.sizeInBytes()
    ptr = img.constBits()
    ptr.setsize(size)
    return bytes(ptr)


def grayscale_tight_bytes(img: QImage) -> bytes:
    """Convert ``img`` to 8-bit grayscale and return tightly packed bytes.

    The returned buffer has exactly ``width * height`` bytes (no Qt padding),
    which is what ``Selection.setPixelData`` requires.
    """
    gray = img.convertToFormat(QImage.Format.Format_Grayscale8)
    width, height = gray.width(), gray.height()
    return extract_tight_rows(image_raw_bytes(gray), width, height, gray.bytesPerLine())


def bytes_to_grayscale_qimage(data: bytes, width: int, height: int) -> QImage:
    """Build a deep-copied Grayscale8 QImage from tightly packed bytes."""
    expected = width * height
    if len(data) < expected:
        raise ValueError(f"need {expected} bytes for {width}x{height}, got {len(data)}")
    img = QImage(bytes(data[:expected]), width, height, width, QImage.Format.Format_Grayscale8)
    return img.copy()


def qbytearray_from_bytes(data: bytes) -> QByteArray:
    return QByteArray(data)


def decode_mask_png(png_bytes: bytes) -> QImage | None:
    """Decode a server-provided PNG mask into a Grayscale8 QImage."""
    img = QImage()
    if not img.loadFromData(png_bytes, "PNG"):
        return None
    return img.convertToFormat(QImage.Format.Format_Grayscale8)


def invert_grayscale_qimage(img: QImage) -> QImage:
    """Return a copy of a Grayscale8 image with 0 <-> 255 swapped."""
    gray = img.convertToFormat(QImage.Format.Format_Grayscale8)
    data = grayscale_tight_bytes(gray)
    table = bytes(range(256))[::-1]
    inverted = data.translate(table)
    return bytes_to_grayscale_qimage(inverted, gray.width(), gray.height())


def tinted_mask_overlay(mask: QImage, tint: QColor, opacity_percent: int) -> QImage | None:
    """Tint a grayscale mask with ``tint``; per-pixel alpha = mask * opacity/100.

    Built entirely with C-speed operations: the mask plane is scaled through a
    256-entry ``bytes.translate`` table, then interleaved into ARGB32 layout
    via extended slice assignment (bytes: B, G, R, A per pixel).
    """
    if mask.isNull() or opacity_percent <= 0:
        return None
    gray = mask.convertToFormat(QImage.Format.Format_Grayscale8)
    width, height = gray.width(), gray.height()
    plane = extract_tight_rows(image_raw_bytes(gray), width, height, gray.bytesPerLine())
    n = width * height
    if opacity_percent < 100:
        table = bytes((i * opacity_percent) // 100 for i in range(256))
        plane = plane.translate(table)
    argb = bytearray(n * 4)
    argb[0::4] = bytes((tint.blue(),)) * n
    argb[1::4] = bytes((tint.green(),)) * n
    argb[2::4] = bytes((tint.red(),)) * n
    argb[3::4] = plane
    img = QImage(bytes(argb), width, height, width * 4, QImage.Format.Format_ARGB32)
    return img.copy()


def mask_edge_hint_qimage(mask: QImage) -> QImage | None:
    """Return a white-tinted copy of the mask shape for contour halos.

    The dialog paints this at +/-1 px offsets around the mask to fake a crisp
    contour edge without any per-pixel edge detection.
    """
    return tinted_mask_overlay(mask, QColor(255, 255, 255), 85)


def mask_to_alpha_argb_qimage(mask: QImage) -> QImage:
    """White ARGB32 image whose per-pixel alpha equals the mask value.

    Used as a ``DestinationIn`` source to multiply another image's alpha by
    the mask (e.g. cutout layers). Format_Alpha8 sources are NOT reliable in
    QPainter composition, so the mask is expanded to real ARGB32 here with
    C-speed extended slice assignment.
    """
    gray = mask.convertToFormat(QImage.Format.Format_Grayscale8)
    width, height = gray.width(), gray.height()
    plane = extract_tight_rows(image_raw_bytes(gray), width, height, gray.bytesPerLine())
    n = width * height
    argb = bytearray(n * 4)
    argb[0::4] = b"\x00" * n  # B
    argb[1::4] = b"\x00" * n  # G
    argb[2::4] = b"\xff" * n  # R
    argb[3::4] = plane  # A
    img = QImage(bytes(argb), width, height, width * 4, QImage.Format.Format_ARGB32)
    return img.copy()


def qimage_from_argb_bytes(data: bytes, width: int, height: int) -> QImage:
    """Wrap tightly packed ARGB32 bytes (little endian, B-G-R-A) as QImage."""
    img = QImage(data, width, height, width * 4, QImage.Format.Format_ARGB32)
    return img.copy()