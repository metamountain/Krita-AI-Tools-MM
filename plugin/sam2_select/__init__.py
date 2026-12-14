"""SAM 2.1 Large Select - Krita plugin entry point.

Registers:
  * ``Sam2SelectExtension`` - menu action "SAM 2.1 Large Select" under
    Tools > Scripts (pin-able to any toolbar, keyboard-shortcut capable).
  * ``Sam2SelectDocker`` - compact right-side docker with a big launch button,
    a source selector and a "Free VRAM" button.

All Krita bridge helpers (``_capture_image``, ``_apply_result``) live here;
the dialog itself is Krita-independent (see ``dialog.py``).
"""

from __future__ import annotations

import os
import struct
import threading

try:
    from krita import (
        DockWidget,
        DockWidgetFactory,
        DockWidgetFactoryBase,
        Extension,
        Krita,
        Selection,
    )

    _KRITA_AVAILABLE = True
except ImportError:  # outside Krita (unit tests, docs tooling)
    _KRITA_AVAILABLE = False
    DockWidget = object  # type: ignore[assignment,misc]

from PyQt6.QtCore import QByteArray, Qt
from PyQt6.QtGui import QImage, QIcon, QPainter
from PyQt6.QtWidgets import QComboBox, QPushButton, QVBoxLayout, QWidget

from . import maskutil
from .dialog import Sam2SelectDialog

HERE = os.path.dirname(os.path.abspath(__file__))
SVG_PATH = os.path.join(HERE, "sam2_select.svg")

# Keep strong references to open dialogs so Python does not GC them.
_OPEN_DIALOGS: set = set()


# ---------------------------------------------------------------------------
# Krita capture / apply helpers
# ---------------------------------------------------------------------------


def _capture_image(doc, source_mode: str):
    """Capture the document as a QImage for the given source mode.

    ``merged`` -> ``doc.projection(0, 0, w, h)`` (valid for 8/16/32-bit docs).
    ``active`` -> the active node's own pixels via
    ``node.projectionPixelData`` (8-bit BGRA -> QImage ARGB32). Higher bit
    depths have no direct QImage representation in libkis, so they fall back
    to the merged projection (documented limitation).
    """
    w, h = doc.width(), doc.height()
    if w <= 0 or h <= 0:
        return None
    if source_mode == "active" and doc.colorDepth() in ("U8", "8bit"):
        node = doc.activeNode()
        if node is not None:
            raw = node.projectionPixelData(0, 0, w, h)
            if len(raw) >= w * h * 4:
                # Krita 8-bit pixels are stored B-G-R-A, identical to the
                # little-endian memory layout of QImage.Format_ARGB32.
                data = bytes(raw)
                img = QImage(data, w, h, w * 4, QImage.Format.Format_ARGB32)
                return img.copy()
    proj = doc.projection(0, 0, w, h)
    if proj is None or proj.isNull():
        return None
    return proj


def _build_selection(doc, mask_qimage, options: dict):
    """Turn a mask QImage into a Krita Selection with grow/shrink/feather."""
    w, h = doc.width(), doc.height()
    mask = mask_qimage
    if mask.width() != w or mask.height() != h:
        mask = mask.scaled(
            w,
            h,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    raw = maskutil.grayscale_tight_bytes(mask)
    sel = Selection()
    sel.setPixelData(QByteArray(raw), 0, 0, w, h)
    grow = int(options.get("grow", 0) or 0)
    shrink = int(options.get("shrink", 0) or 0)
    feather = int(options.get("feather", 0) or 0)
    if grow > 0:
        sel.grow(grow, grow)
    if shrink > 0:
        sel.shrink(shrink, shrink, False)
    if feather > 0:
        sel.feather(feather)
    return sel


def _attach_new_layer(doc, node) -> None:
    """Insert a freshly created node into the root layer stack (top)."""
    parent = doc.activeNode()
    if parent is None:
        return
    while parent.parentNode() is not None:
        parent = parent.parentNode()
    parent.addChildNode(node, None)


def _cutout_bytes_8bit(doc, sel, options: dict):
    """Fast 8-bit cutout route: QImage compositing, returns ARGB32 bytes.

    Returns ``None`` when no usable source image exists.
    """
    w, h = doc.width(), doc.height()
    content = None
    if options.get("source") == "active":
        node = doc.activeNode()
        if node is not None:
            raw = node.projectionPixelData(0, 0, w, h)
            if len(raw) >= w * h * 4:
                data = bytes(raw)
                content = QImage(data, w, h, w * 4, QImage.Format.Format_ARGB32).copy()
    if content is None:
        content = doc.projection(0, 0, w, h)
    if content is None or content.isNull():
        return None
    content = content.convertToFormat(QImage.Format.Format_ARGB32)
    sel_bytes = bytes(sel.pixelData(0, 0, w, h))  # tightly packed w*h
    mask_img = maskutil.bytes_to_grayscale_qimage(sel_bytes, w, h)
    alpha_src = maskutil.mask_to_alpha_argb_qimage(mask_img)
    masked = content.copy()
    painter = QPainter(masked)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
    painter.drawImage(0, 0, alpha_src)
    painter.end()
    argb = masked.convertToFormat(QImage.Format.Format_ARGB32)
    raw = maskutil.image_raw_bytes(argb)
    stride = argb.bytesPerLine()
    return maskutil.extract_tight_rows(raw, w * 4, h, stride)


def _cutout_bytes_native(doc, sel, options: dict) -> bytes:
    """Bit-depth-safe cutout route via native ``pixelData`` bytes.

    Multiplies each pixel's alpha channel by the (possibly feathered)
    selection value. Slower than the 8-bit QImage route but correct for
    16-bit and 32-bit float documents.
    """
    w, h = doc.width(), doc.height()
    depth = doc.colorDepth()
    sel_bytes = bytes(sel.pixelData(0, 0, w, h))
    if options.get("source") == "active":
        node = doc.activeNode()
        raw_bytes = node.pixelData(0, 0, w, h) if node is not None else doc.pixelData(0, 0, w, h)
    else:
        raw_bytes = doc.pixelData(0, 0, w, h)
    buf = bytearray(bytes(raw_bytes))
    if depth in ("U16", "16bit"):
        px, alpha_off, alpha_len = 8, 6, 2
    elif depth in ("F32", "32bit"):
        px, alpha_off, alpha_len = 16, 12, 4
    elif depth == "F16":
        px, alpha_off, alpha_len = 8, 6, 2
    else:
        px, alpha_off, alpha_len = 4, 3, 1
    for i in range(w * h):
        s = sel_bytes[i]
        if s == 255:
            continue
        base = i * px
        if s == 0:
            buf[base + alpha_off : base + alpha_off + alpha_len] = b"\x00" * alpha_len
        elif depth == "F16":
            v = struct.unpack_from("<e", buf, base + alpha_off)[0] * s / 255.0
            struct.pack_into("<e", buf, base + alpha_off, v)
        elif alpha_len == 1:
            buf[base + alpha_off] = buf[base + alpha_off] * s // 255
        elif alpha_len == 2:
            v = int.from_bytes(bytes(buf[base + alpha_off : base + alpha_off + 2]), "little")
            buf[base + alpha_off : base + alpha_off + 2] = (v * s // 255).to_bytes(2, "little")
        else:
            v = struct.unpack_from("<f", buf, base + alpha_off)[0] * s / 255.0
            struct.pack_into("<f", buf, base + alpha_off, v)
    return bytes(buf)


def _cutout_layer(doc, sel, options: dict) -> None:
    """Create a "SAM2 Cutout" paint layer holding the masked region."""
    bgra = None
    if doc.colorDepth() in ("U8", "8bit"):
        bgra = _cutout_bytes_8bit(doc, sel, options)
    if bgra is None:
        bgra = _cutout_bytes_native(doc, sel, options)
    new_node = doc.createNode("SAM2 Cutout", "paintlayer")
    new_node.setPixelData(QByteArray(bgra), 0, 0, doc.width(), doc.height())
    _attach_new_layer(doc, new_node)
    doc.refreshProjection()


def _apply_result(doc, mask_qimage, options: dict) -> None:
    """Apply a SAM mask to the document according to ``options``.

    Supported modes: ``replace`` / ``add`` / ``subtract`` / ``intersect``
    (global selection), ``transparency`` (transparency mask attached to the
    active node) and ``cutout`` (new masked paint layer).
    """
    sel = _build_selection(doc, mask_qimage, options)
    mode = options.get("mode", "replace")

    if mode == "transparency":
        tm = doc.createTransparencyMask("SAM2 Mask")
        tm.setSelection(sel)
        node = doc.activeNode()
        if node is not None:
            node.addChildNode(tm, None)
        doc.refreshProjection()
        return

    if mode == "cutout":
        _cutout_layer(doc, sel, options)
        return

    existing = doc.selection()
    if mode == "add":
        if existing is None:
            doc.setSelection(sel)
        else:
            existing.add(sel)
            doc.setSelection(existing)
    elif mode == "subtract":
        if existing is not None:
            existing.subtract(sel)
            doc.setSelection(existing)
    elif mode == "intersect":
        if existing is not None:
            existing.intersect(sel)
            doc.setSelection(existing)
    else:  # replace
        doc.setSelection(sel)
    doc.refreshProjection()


# ---------------------------------------------------------------------------
# Dialog factory shared by extension action and docker
# ---------------------------------------------------------------------------


def _open_dialog(parent=None):
    if not _KRITA_AVAILABLE:
        return None

    def image_provider(source_mode: str):
        doc = Krita.instance().activeDocument()
        if doc is None:
            return None
        return _capture_image(doc, source_mode)

    def apply_callback(mask_qimage, options: dict):
        doc = Krita.instance().activeDocument()
        if doc is None:
            return
        _apply_result(doc, mask_qimage, options)

    dlg = Sam2SelectDialog(image_provider, apply_callback, parent)
    _OPEN_DIALOGS.add(dlg)
    dlg.destroyed.connect(lambda *_a: _OPEN_DIALOGS.discard(dlg))
    dlg.show()
    return dlg


# ---------------------------------------------------------------------------
# Extension + Docker
# ---------------------------------------------------------------------------

if _KRITA_AVAILABLE:

    class Sam2SelectExtension(Extension):
        """Adds the "SAM 2.1 Large Select" action (Tools > Scripts)."""

        def __init__(self, parent):
            super().__init__(parent)

        def setup(self):
            pass

        def createActions(self, window):
            action = window.createAction(
                "sam2_select_launch", "SAM 2.1 Large Select", "tools/scripts"
            )
            action.setIcon(QIcon(SVG_PATH))
            action.setToolTip("Interactive SAM 2.1 object selection via ComfyUI")
            action.triggered.connect(lambda: _open_dialog(window.qwindow()))

    class Sam2SelectDocker(DockWidget):
        """Compact right-side docker: launch button + source + Free VRAM."""

        def __init__(self):
            super().__init__()
            self.setWindowTitle("SAM 2.1 Select")
            body = QWidget()
            layout = QVBoxLayout(body)
            self._source = QComboBox()
            self._source.addItem("Merged Canvas", "merged")
            self._source.addItem("Active Layer", "active")
            self._launch = QPushButton("SAM 2.1 Select...")
            self._launch.setIcon(QIcon(SVG_PATH))
            self._launch.setMinimumHeight(40)
            self._free = QPushButton("Free VRAM")
            layout.addWidget(self._launch)
            layout.addWidget(self._source)
            layout.addWidget(self._free)
            layout.addStretch(1)
            self.setWidget(body)
            self._launch.clicked.connect(self._on_launch)
            self._free.clicked.connect(self._on_free)

        def _on_launch(self):
            def image_provider(source_mode: str):
                doc = Krita.instance().activeDocument()
                if doc is None:
                    return None
                return _capture_image(doc, source_mode)

            def apply_callback(mask_qimage, options: dict):
                doc = Krita.instance().activeDocument()
                if doc is None:
                    return
                options = dict(options)
                options.setdefault("source", self._source.currentData())
                _apply_result(doc, mask_qimage, options)

            dlg = Sam2SelectDialog(
                image_provider,
                apply_callback,
                self,
                initial_source=self._source.currentData(),
            )
            _OPEN_DIALOGS.add(dlg)
            dlg.destroyed.connect(lambda *_a: _OPEN_DIALOGS.discard(dlg))
            dlg.show()

        def _on_free(self):
            from . import client as sam2_client
            from .dialog import _make_settings

            saved_url = _make_settings().value("server_url", None)
            url = str(saved_url).strip() if saved_url else sam2_client.default_server_url()

            def _bg():
                try:
                    sam2_client.Sam2Client(url, timeout=5.0).unload()
                except Exception:  # noqa: BLE001 - docker must never crash Krita
                    pass

            threading.Thread(target=_bg, daemon=True).start()

        def canvasChanged(self, canvas):
            """Required DockWidget override (canvas change notification)."""

    def register():
        """Register the extension and the docker factory (import time)."""
        app = Krita.instance()
        app.addExtension(Sam2SelectExtension(app))
        app.addDockWidgetFactory(
            DockWidgetFactory(
                "sam2_select_docker",
                DockWidgetFactoryBase.DockPosition.DockRight,
                Sam2SelectDocker,
            )
        )

    register()