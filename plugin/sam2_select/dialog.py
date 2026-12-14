"""Interactive SAM 2.1 selection dialog (PyQt6 only, Krita-independent).

The dialog receives an ``image_provider(source_mode) -> QImage`` callback and
an ``apply_callback(mask_qimage, options) -> None`` callback, which keeps all
Krita integration out of this module and makes it fully unit-testable.

Qt 6.11-clean: no removed Qt5/6.0 APIs (``position()``/``globalPosition()``,
``exec()``, scoped enums, ``QAction`` from QtGui where needed).
"""

from __future__ import annotations

import base64
import threading
import time
from typing import Callable, Optional

from PyQt6.QtCore import (
    QBuffer,
    QIODevice,
    QPointF,
    QRectF,
    Qt,
    QSettings,
    QThread,
    pyqtSignal,
)
from PyQt6.QtGui import QKeySequence, QShortcut, QColor, QImage, QPainter, QPen
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from . import client as sam2_client
from . import maskutil

MASK_TINT = QColor(0x2B, 0x8C, 0xFF)  # translucent blue mask overlay
BOX_COLOR = QColor(0x22, 0xD3, 0xEE)  # cyan box
POS_COLOR = QColor(0x22, 0xC5, 0x5E)  # green "+" point
NEG_COLOR = QColor(0xEF, 0x44, 0x44)  # red "-" point
DEFAULT_MODEL = "sam2.1_hiera_large-fp16.safetensors"

_APPLY_MODES = {
    "Replace": "replace",
    "Add": "add",
    "Subtract": "subtract",
    "Intersect": "intersect",
}


def _make_settings() -> QSettings:
    """Central QSettings factory (monkeypatchable in tests)."""
    return QSettings("krita-sam2", "sam2_select")


def qimage_to_png_bytes(img: QImage) -> bytes:
    """Serialize a QImage to PNG bytes via QBuffer (no external codecs)."""
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    data = bytes(buf.data())
    buf.close()
    return data


# ---------------------------------------------------------------------------
# Background worker
# ---------------------------------------------------------------------------


class _Worker(QThread):
    """QThread running all HTTP work on the worker thread, with coalescing.

    ``run()`` owns a condition variable. ``submit()`` (called from the GUI
    thread) only stores the latest job and wakes the loop, so ``_execute``
    (all network I/O) always runs on the worker thread and never blocks the UI.
    Only the most recent job is kept, so superseded intermediate prompts are
    dropped cleanly. ``predict`` jobs automatically re-encode the image once
    when the server reports the session as expired.
    """

    result_ready = pyqtSignal(object)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pending: Optional[dict] = None
        self._stop = False
        self._clients: dict[str, sam2_client.Sam2Client] = {}

    def run(self) -> None:
        while True:
            with self._cond:
                while self._pending is None and not self._stop:
                    self._cond.wait()
                if self._stop:
                    return
                job = self._pending
                self._pending = None
            # Process outside the lock, on the worker thread.
            t0 = time.perf_counter()
            try:
                data = self._execute(job)
                self.result_ready.emit(
                    {
                        "ok": True,
                        "job": job.get("op"),
                        "data": data,
                        "ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    }
                )
            except Exception as exc:  # noqa: BLE001 - forwarded to the UI
                self.result_ready.emit(
                    {
                        "ok": False,
                        "job": job.get("op"),
                        "message": str(exc),
                        "error_type": type(exc).__name__,
                        "ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    }
                )

    def stop(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        self.wait(3000)

    def submit(self, job: dict) -> None:
        """Store ``job`` as the latest pending request (coalescing) and wake."""
        with self._cond:
            self._pending = job
            self._cond.notify_all()

    def _client(self, base_url: str) -> sam2_client.Sam2Client:
        client = self._clients.get(base_url)
        if client is None:
            client = sam2_client.Sam2Client(base_url)
            self._clients[base_url] = client
        return client

    def _execute(self, job: dict):
        client = self._client(job["base_url"])
        op = job["op"]
        if op == "health":
            return client.health()
        if op == "set_image":
            return client.set_image(job["png"], job.get("model"))
        if op == "predict":
            session_id = job.get("session_id")
            png = job.get("png")
            model = job.get("model")
            points = job.get("points", [])
            labels = job.get("labels", [])
            box = job.get("box")
            multimask = job.get("multimask_output", True)
            if not session_id:
                if not png:
                    raise sam2_client.Sam2ApiError(-1, "No image captured yet")
                session_id = client.set_image(png, model)["session_id"]
            try:
                return client.predict(session_id, points, labels, box, multimask)
            except sam2_client.Sam2SessionExpiredError:
                if not png:
                    raise
                session_id = client.set_image(png, model)["session_id"]
                return client.predict(session_id, points, labels, box, multimask)
        if op == "unload":
            return client.unload()
        raise ValueError(f"Unknown job op: {op!r}")


# ---------------------------------------------------------------------------
# Interactive canvas
# ---------------------------------------------------------------------------


class _InteractiveCanvas(QWidget):
    """Zoom/pan canvas with point and box prompt editing."""

    prompts_changed = pyqtSignal()
    candidate_selected = pyqtSignal(int)
    box_mode_changed = pyqtSignal(bool)
    invert_changed = pyqtSignal(bool)

    MIN_ZOOM = 0.02
    MAX_ZOOM = 64.0

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._image: Optional[QImage] = None
        self._scale = 1.0
        self._offset = QPointF(0.0, 0.0)
        # prompt state (image coordinates)
        self._points: list[tuple[float, float]] = []
        self._labels: list[int] = []
        self._box: Optional[tuple[float, float, float, float]] = None
        self._history: list[tuple[list, list, Optional[tuple]]] = []
        # mask display state
        self._candidate_masks: list[QImage] = []
        self._candidate_index = 0
        self._mask: Optional[QImage] = None
        self._invert = False
        self._overlay_opacity = 60
        self._contours = True
        self._overlay_cache: Optional[QImage] = None
        self._halo_cache: Optional[QImage] = None
        # interaction state
        self._space_pressed = False
        self._box_mode = False
        self._box_via_ctrl = True
        self._drag_kind: Optional[str] = None  # "pan" | "box"
        self._drag_start = QPointF()
        self._pan_start_offset = QPointF()
        self._rubber: Optional[QRectF] = None

    # -- public API ----------------------------------------------------------

    def set_source_image(self, img: Optional[QImage]) -> None:
        self._image = img if (img is not None and not img.isNull()) else None
        self.clear_prompts(push_history=False)
        self._candidate_masks = []
        self._candidate_index = 0
        self.set_mask(None)
        self._invert = False
        self.invert_changed.emit(False)
        self.fit_to_window()

    def source_image(self) -> Optional[QImage]:
        return self._image

    def fit_to_window(self) -> None:
        if self._image is None:
            self._scale = 1.0
            self._offset = QPointF(24.0, 24.0)
            self.update()
            return
        iw, ih = self._image.width(), self._image.height()
        if iw <= 0 or ih <= 0 or self.width() <= 0 or self.height() <= 0:
            return
        self._scale = min(self.width() / iw, self.height() / ih)
        self._scale = max(self.MIN_ZOOM, min(self.MAX_ZOOM, self._scale))
        self._offset = QPointF(
            (self.width() - iw * self._scale) / 2.0,
            (self.height() - ih * self._scale) / 2.0,
        )
        self.update()

    def set_mask(self, mask: Optional[QImage]) -> None:
        self._mask = mask
        self._invalidate_overlays()
        self.update()

    def final_mask(self) -> Optional[QImage]:
        """Current mask with the invert flag applied (for Krita apply)."""
        if self._mask is None:
            return None
        if self._invert:
            return maskutil.invert_grayscale_qimage(self._mask)
        return self._mask

    def prompts_snapshot(self):
        return list(self._points), list(self._labels), self._box

    def set_candidates(self, masks: list) -> None:
        """Install the multimask candidates and show the current index."""
        self._candidate_masks = list(masks)
        self._apply_candidate_index()

    def select_candidate(self, index: int) -> None:
        """Show candidate ``index`` (clamped to the available masks)."""
        if not self._candidate_masks:
            return
        self._candidate_index = max(0, min(index, len(self._candidate_masks) - 1))
        self._apply_candidate_index()

    def _apply_candidate_index(self) -> None:
        if self._candidate_masks:
            idx = max(0, min(self._candidate_index, len(self._candidate_masks) - 1))
            self._candidate_index = idx
            self.set_mask(self._candidate_masks[idx])
        else:
            self.set_mask(None)

    def undo(self) -> None:
        if not self._history:
            return
        points, labels, box = self._history.pop()
        self._points = points
        self._labels = labels
        self._box = box
        self.prompts_changed.emit()
        self.update()

    def clear_prompts(self, push_history: bool = True) -> None:
        if push_history and (self._points or self._box is not None):
            self._push_history()
            self._points = []
            self._labels = []
            self._box = None
            self.prompts_changed.emit()
        elif not push_history:
            self._points = []
            self._labels = []
            self._box = None
        self.update()

    def toggle_invert(self) -> None:
        self.set_invert(not self._invert)

    def set_invert(self, invert: bool) -> None:
        if self._invert != invert:
            self._invert = invert
            self._invalidate_overlays()
            self.update()
        self.invert_changed.emit(invert)

    def is_inverted(self) -> bool:
        return self._invert

    def set_box_mode(self, enabled: bool) -> None:
        if self._box_mode != enabled:
            self._box_mode = enabled
            self.box_mode_changed.emit(enabled)

    def is_box_mode(self) -> bool:
        return self._box_mode

    def set_overlay_opacity(self, percent: int) -> None:
        self._overlay_opacity = max(0, min(100, int(percent)))
        self._invalidate_overlays()
        self.update()

    def set_contours(self, enabled: bool) -> None:
        self._contours = enabled
        self.update()

    # -- coordinate helpers ----------------------------------------------------

    def _widget_to_image(self, pos: QPointF) -> QPointF:
        return QPointF(
            (pos.x() - self._offset.x()) / self._scale,
            (pos.y() - self._offset.y()) / self._scale,
        )

    def _image_to_widget(self, pos: QPointF) -> QPointF:
        return QPointF(
            pos.x() * self._scale + self._offset.x(),
            pos.y() * self._scale + self._offset.y(),
        )

    def _clamp_to_image(self, pos: QPointF) -> QPointF:
        if self._image is None:
            return pos
        x = max(0.0, min(float(self._image.width()), pos.x()))
        y = max(0.0, min(float(self._image.height()), pos.y()))
        return QPointF(x, y)

    # -- prompt mutation -------------------------------------------------------

    def _push_history(self) -> None:
        self._history.append((list(self._points), list(self._labels), self._box))
        if len(self._history) > 200:
            self._history = self._history[-200:]

    def add_positive_point(self, widget_pos: QPointF) -> None:
        self._add_point(widget_pos, 1)

    def add_negative_point(self, widget_pos: QPointF) -> None:
        self._add_point(widget_pos, 0)

    def _add_point(self, widget_pos: QPointF, label: int) -> None:
        if self._image is None:
            return
        img_pos = self._clamp_to_image(self._widget_to_image(widget_pos))
        self._push_history()
        self._points.append((img_pos.x(), img_pos.y()))
        self._labels.append(label)
        self.prompts_changed.emit()
        self.update()

    def _set_box(self, widget_rect: QRectF) -> None:
        if self._image is None:
            return
        p0 = self._clamp_to_image(self._widget_to_image(widget_rect.topLeft()))
        p1 = self._clamp_to_image(self._widget_to_image(widget_rect.bottomRight()))
        self._push_history()
        self._box = (p0.x(), p0.y(), p1.x(), p1.y())
        self.prompts_changed.emit()
        self.update()

    # -- overlays ---------------------------------------------------------------

    def _invalidate_overlays(self) -> None:
        self._overlay_cache = None
        self._halo_cache = None

    def _ensure_overlays(self) -> None:
        mask = self.final_mask()
        if mask is None:
            self._overlay_cache = None
            self._halo_cache = None
            return
        if self._overlay_cache is None:
            self._overlay_cache = maskutil.tinted_mask_overlay(
                mask, MASK_TINT, self._overlay_opacity
            )
            self._halo_cache = maskutil.tinted_mask_overlay(mask, QColor(255, 255, 255), 85)

    # -- painting ---------------------------------------------------------------

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        try:
            painter.fillRect(self.rect(), QColor(24, 24, 28))
            if self._image is None:
                painter.setPen(QColor(150, 150, 158))
                painter.drawText(
                    self.rect(),
                    Qt.AlignmentFlag.AlignCenter,
                    "No image yet - open a document and capture a source",
                )
                return
            iw = self._image.width() * self._scale
            ih = self._image.height() * self._scale
            img_rect = QRectF(self._offset.x(), self._offset.y(), iw, ih)
            self._paint_checkerboard(painter, img_rect)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.drawImage(img_rect, self._image)
            self._ensure_overlays()
            if self._overlay_cache is not None:
                if self._contours and self._halo_cache is not None:
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        painter.drawImage(img_rect.translated(dx, dy), self._halo_cache)
                painter.drawImage(img_rect, self._overlay_cache)
            self._paint_box(painter)
            self._paint_points(painter)
        finally:
            painter.end()

    def _paint_checkerboard(self, painter: QPainter, rect: QRectF) -> None:
        tile = 16
        left = max(0.0, rect.left())
        top = max(0.0, rect.top())
        right = min(float(self.width()), rect.right())
        bottom = min(float(self.height()), rect.bottom())
        if right <= left or bottom <= top:
            return
        x0 = int(left // tile) * tile
        y0 = int(top // tile) * tile
        col_a = QColor(58, 58, 62)
        col_b = QColor(44, 44, 48)
        row = 0
        y = y0
        while y < bottom:
            col = 0
            x = x0
            while x < right:
                cell = QRectF(x, y, tile, tile).intersected(rect)
                if cell.isValid() and not cell.isEmpty():
                    painter.fillRect(cell, col_a if (row + col) % 2 == 0 else col_b)
                x += tile
                col += 1
            y += tile
            row += 1

    def _paint_box(self, painter: QPainter) -> None:
        painter.setPen(QPen(BOX_COLOR, 2, Qt.PenStyle.DashLine))
        if self._box is not None:
            x0, y0, x1, y1 = self._box
            w0 = self._image_to_widget(QPointF(x0, y0))
            w1 = self._image_to_widget(QPointF(x1, y1))
            painter.setBrush(QColor(BOX_COLOR.red(), BOX_COLOR.green(), BOX_COLOR.blue(), 36))
            painter.drawRect(QRectF(w0, w1).normalized())
        else:
            painter.setBrush(Qt.BrushStyle.NoBrush)
        if self._rubber is not None:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(self._rubber)

    def _paint_points(self, painter: QPainter) -> None:
        radius = 7.0
        for (ix, iy), label in zip(self._points, self._labels):
            center = self._image_to_widget(QPointF(ix, iy))
            color = POS_COLOR if label == 1 else NEG_COLOR
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawEllipse(center, radius, radius)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(255, 255, 255), 2.0))
            painter.drawEllipse(center, radius, radius)
            if label == 1:
                painter.drawLine(center.x() - 4, center.y(), center.x() + 4, center.y())
                painter.drawLine(center.x(), center.y() - 4, center.x(), center.y() + 4)
            else:
                painter.drawLine(center.x() - 4, center.y(), center.x() + 4, center.y())

    # -- mouse ------------------------------------------------------------------

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self.setFocus()
        pos = event.position()
        button = event.button()
        mods = event.modifiers()
        if button == Qt.MouseButton.MiddleButton:
            self._start_pan(pos)
            return
        if button == Qt.MouseButton.LeftButton:
            if mods & Qt.KeyboardModifier.ControlModifier:
                self._start_box(pos, via_ctrl=True)
            elif self._space_pressed:
                self._start_pan(pos)
            elif self._box_mode:
                self._start_box(pos, via_ctrl=False)
            elif mods & Qt.KeyboardModifier.AltModifier:
                self.add_negative_point(pos)
            else:
                self.add_positive_point(pos)
            return
        if button == Qt.MouseButton.RightButton:
            self.add_negative_point(pos)
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        pos = event.position()
        if self._drag_kind == "pan":
            self._offset = QPointF(
                self._pan_start_offset.x() + (pos.x() - self._drag_start.x()),
                self._pan_start_offset.y() + (pos.y() - self._drag_start.y()),
            )
            self.update()
        elif self._drag_kind == "box":
            self._rubber = QRectF(self._drag_start, pos).normalized()
            self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        pos = event.position()
        if self._drag_kind == "box":
            rect = QRectF(self._drag_start, pos).normalized()
            self._rubber = None
            if rect.width() >= 3.0 and rect.height() >= 3.0:
                self._set_box(rect)
            elif not self._box_via_ctrl:
                # A plain click while in box mode still adds a positive point.
                self._add_point(self._drag_start, 1)
        self._drag_kind = None
        self.update()
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event) -> None:  # noqa: N802
        delta = event.angleDelta().y()
        if delta == 0:
            event.ignore()
            return
        factor = 1.25 if delta > 0 else 0.8
        new_scale = max(self.MIN_ZOOM, min(self.MAX_ZOOM, self._scale * factor))
        if new_scale == self._scale:
            event.ignore()
            return
        anchor = event.position()
        img_pos = self._widget_to_image(anchor)
        self._scale = new_scale
        self._offset = QPointF(
            anchor.x() - img_pos.x() * new_scale,
            anchor.y() - img_pos.y() * new_scale,
        )
        self.update()
        event.accept()

    def _start_pan(self, pos: QPointF) -> None:
        self._drag_kind = "pan"
        self._drag_start = pos
        self._pan_start_offset = QPointF(self._offset)

    def _start_box(self, pos: QPointF, via_ctrl: bool = True) -> None:
        self._drag_kind = "box"
        self._box_via_ctrl = via_ctrl
        self._drag_start = pos
        self._rubber = QRectF(pos, pos)

    # -- keyboard -----------------------------------------------------------------

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        mods = event.modifiers()
        if key == Qt.Key.Key_Space:
            self._space_pressed = True
            event.accept()
            return
        if key == Qt.Key.Key_Z and mods & Qt.KeyboardModifier.ControlModifier:
            self.undo()
            event.accept()
            return
        if key == Qt.Key.Key_C:
            self.clear_prompts()
            event.accept()
            return
        if key == Qt.Key.Key_I:
            self.toggle_invert()
            event.accept()
            return
        if key == Qt.Key.Key_B:
            self.set_box_mode(not self._box_mode)
            event.accept()
            return
        if key == Qt.Key.Key_F:
            self.fit_to_window()
            event.accept()
            return
        if key in (Qt.Key.Key_1, Qt.Key.Key_2, Qt.Key.Key_3):
            self.candidate_selected.emit(int(key) - int(Qt.Key.Key_1))
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Space:
            self._space_pressed = False
            event.accept()
            return
        super().keyReleaseEvent(event)


# ---------------------------------------------------------------------------
# Dialog
# ---------------------------------------------------------------------------


class Sam2SelectDialog(QDialog):
    """Live SAM 2.1 selection dialog driven by callbacks (Krita-agnostic)."""

    def __init__(
        self,
        image_provider: Callable[[str], Optional[QImage]],
        apply_callback: Callable[[QImage, dict], None],
        parent: Optional[QWidget] = None,
        settings: Optional[QSettings] = None,
        initial_source: Optional[str] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("SAM 2.1 Large Select")
        self.resize(1180, 720)
        self._image_provider = image_provider
        self._apply_callback = apply_callback
        self._settings = settings if settings is not None else _make_settings()
        self._initial_source = initial_source
        self._session_id: Optional[str] = None
        self._png_cache: Optional[bytes] = None
        self._masks: list[QImage] = []
        self._scores: list[float] = []
        self._selected = 0
        self._best_index = 0
        self._user_picked = False
        self._build_ui()
        self._load_settings()
        self._connect_signals()
        self._worker = _Worker(self)
        self._worker.result_ready.connect(self._on_worker_result)
        self._worker.start()
        self._recapture()
        self._submit_health()

    # -- UI construction ---------------------------------------------------------

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        self._canvas = _InteractiveCanvas(self)
        root.addWidget(self._canvas, 1)

        panel = QVBoxLayout()
        panel.setSpacing(6)

        # -- server row
        server_row = QHBoxLayout()
        self._url_edit = QLineEdit()
        self._url_edit.setPlaceholderText("http://host:8188")
        self._test_btn = QPushButton("Test")
        self._status_dot = QLabel("\u25cf")
        self._status_dot.setFixedWidth(16)
        self._status_label = QLabel("idle")
        self._status_label.setWordWrap(True)
        self._status_label.setStyleSheet("color: #b0b0b8; font-size: 11px;")
        server_row.addWidget(self._url_edit, 1)
        server_row.addWidget(self._test_btn)
        server_row.addWidget(self._status_dot)
        panel.addLayout(server_row)
        panel.addWidget(self._status_label)

        self._free_btn = QPushButton("Free VRAM")
        panel.addWidget(self._free_btn)

        # -- source + model
        src_row = QHBoxLayout()
        src_row.addWidget(QLabel("Source:"))
        self._source_combo = QComboBox()
        self._source_combo.addItem("Merged Canvas", "merged")
        self._source_combo.addItem("Active Layer", "active")
        self._refresh_btn = QPushButton("Refresh")
        src_row.addWidget(self._source_combo, 1)
        src_row.addWidget(self._refresh_btn)
        panel.addLayout(src_row)

        model_row = QHBoxLayout()
        model_row.addWidget(QLabel("Model:"))
        self._model_combo = QComboBox()
        self._model_combo.setEditable(True)
        self._model_combo.addItem(DEFAULT_MODEL)
        model_row.addWidget(self._model_combo, 1)
        panel.addLayout(model_row)

        # -- mode buttons
        mode_row = QHBoxLayout()
        self._point_btn = QPushButton("Point")
        self._point_btn.setCheckable(True)
        self._point_btn.setChecked(True)
        self._box_btn = QPushButton("Box (B)")
        self._box_btn.setCheckable(True)
        self._undo_btn = QPushButton("Undo (Ctrl+Z)")
        self._clear_btn = QPushButton("Clear (C)")
        mode_row.addWidget(self._point_btn)
        mode_row.addWidget(self._box_btn)
        mode_row.addWidget(self._undo_btn)
        mode_row.addWidget(self._clear_btn)
        panel.addLayout(mode_row)

        hint = QLabel("Click/Shift: +  |  Alt/Right: -  |  Ctrl+Drag: Box")
        hint.setStyleSheet("color: #9a9aa2; font-size: 11px;")
        hint.setWordWrap(True)
        panel.addWidget(hint)

        # -- multimask candidates
        cand_row = QHBoxLayout()
        self._candidate_btns = []
        for i in range(3):
            btn = QPushButton(f"{i + 1}: -")
            btn.clicked.connect(lambda _=False, idx=i: self._select_candidate(idx, user=True))
            self._candidate_btns.append(btn)
            cand_row.addWidget(btn)
        panel.addLayout(cand_row)

        # -- mask polish controls
        polish_row = QHBoxLayout()
        self._invert_btn = QPushButton("Invert (I)")
        self._invert_btn.setCheckable(True)
        self._contours_btn = QPushButton("Contours")
        self._contours_btn.setCheckable(True)
        self._contours_btn.setChecked(True)
        polish_row.addWidget(self._invert_btn)
        polish_row.addWidget(self._contours_btn)
        panel.addLayout(polish_row)

        grow_row = QHBoxLayout()
        grow_row.addWidget(QLabel("Grow / Shrink:"))
        self._grow_spin = QSpinBox()
        self._grow_spin.setRange(-20, 20)
        self._grow_spin.setValue(0)
        grow_row.addWidget(self._grow_spin, 1)
        panel.addLayout(grow_row)

        feather_row = QHBoxLayout()
        feather_row.addWidget(QLabel("Feather:"))
        self._feather_spin = QSpinBox()
        self._feather_spin.setRange(0, 30)
        self._feather_spin.setValue(0)
        feather_row.addWidget(self._feather_spin, 1)
        panel.addLayout(feather_row)

        opacity_row = QHBoxLayout()
        opacity_row.addWidget(QLabel("Overlay:"))
        self._opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self._opacity_slider.setRange(0, 100)
        self._opacity_slider.setValue(60)
        self._opacity_label = QLabel("60%")
        self._opacity_label.setFixedWidth(38)
        opacity_row.addWidget(self._opacity_slider, 1)
        opacity_row.addWidget(self._opacity_label)
        panel.addLayout(opacity_row)

        # -- apply section
        apply_row = QHBoxLayout()
        apply_row.addWidget(QLabel("Mode:"))
        self._apply_mode_combo = QComboBox()
        for name in _APPLY_MODES:
            self._apply_mode_combo.addItem(name)
        apply_row.addWidget(self._apply_mode_combo, 1)
        panel.addLayout(apply_row)

        self._apply_btn = QPushButton("Apply Selection (Enter)")
        self._apply_btn.setDefault(True)
        self._tm_btn = QPushButton("Transparency Mask")
        self._cutout_btn = QPushButton("Cutout New Layer")
        panel.addWidget(self._apply_btn)
        panel.addWidget(self._tm_btn)
        panel.addWidget(self._cutout_btn)
        panel.addStretch(1)

        root.addLayout(panel)

        # Return/Enter always applies, even when the canvas has focus.
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(self._apply_selection)

    def _connect_signals(self) -> None:
        self._test_btn.clicked.connect(self._submit_health)
        self._free_btn.clicked.connect(self._submit_unload)
        self._refresh_btn.clicked.connect(self._recapture)
        self._source_combo.currentIndexChanged.connect(self._recapture)
        self._model_combo.currentTextChanged.connect(self._on_model_changed)
        self._point_btn.clicked.connect(lambda: self._canvas.set_box_mode(False))
        self._box_btn.clicked.connect(lambda: self._canvas.set_box_mode(True))
        self._canvas.box_mode_changed.connect(self._sync_mode_buttons)
        self._undo_btn.clicked.connect(self._canvas.undo)
        self._clear_btn.clicked.connect(self._canvas.clear_prompts)
        self._invert_btn.toggled.connect(self._canvas.set_invert)
        self._canvas.invert_changed.connect(self._invert_btn.setChecked)
        self._contours_btn.toggled.connect(self._canvas.set_contours)
        self._opacity_slider.valueChanged.connect(self._on_opacity_changed)
        self._canvas.prompts_changed.connect(self._on_prompts_changed)
        self._canvas.candidate_selected.connect(lambda i: self._select_candidate(i, user=True))
        self._apply_btn.clicked.connect(self._apply_selection)
        self._tm_btn.clicked.connect(lambda: self._apply_mode("transparency"))
        self._cutout_btn.clicked.connect(lambda: self._apply_mode("cutout"))

    def _sync_mode_buttons(self, box_mode: bool) -> None:
        self._point_btn.setChecked(not box_mode)
        self._box_btn.setChecked(box_mode)

    def _on_opacity_changed(self, value: int) -> None:
        self._opacity_label.setText(f"{value}%")
        self._canvas.set_overlay_opacity(value)

    # -- settings ----------------------------------------------------------------

    def _load_settings(self) -> None:
        s = self._settings
        url = s.value("server_url", None)
        if not url:
            url = sam2_client.default_server_url()
        self._url_edit.setText(str(url))
        source = self._initial_source or s.value("source_mode", "merged")
        idx = self._source_combo.findData(source)
        if idx >= 0:
            self._source_combo.setCurrentIndex(idx)
        model = s.value("model", DEFAULT_MODEL)
        if model:
            self._model_combo.setCurrentText(str(model))
        self._opacity_slider.setValue(int(s.value("overlay_opacity", 60)))
        self._grow_spin.setValue(max(-20, min(20, int(s.value("grow_shrink", 0)))))
        self._feather_spin.setValue(max(0, min(30, int(s.value("feather", 0)))))

    def _save_settings(self) -> None:
        s = self._settings
        s.setValue("server_url", self._url_edit.text().strip())
        s.setValue("source_mode", self._source_combo.currentData())
        s.setValue("model", self._model_combo.currentText())
        s.setValue("overlay_opacity", self._opacity_slider.value())
        s.setValue("grow_shrink", self._grow_spin.value())
        s.setValue("feather", self._feather_spin.value())

    # -- server interaction -------------------------------------------------------

    def _base_url(self) -> str:
        url = self._url_edit.text().strip().rstrip("/")
        return url or sam2_client.default_server_url()

    def _submit_health(self) -> None:
        self._set_status("busy", "checking...")
        self._worker.submit({"op": "health", "base_url": self._base_url()})

    def _submit_unload(self) -> None:
        self._set_status("busy", "freeing VRAM...")
        self._worker.submit({"op": "unload", "base_url": self._base_url()})

    def _recapture(self) -> None:
        img = self._image_provider(self._source_combo.currentData())
        if img is None or img.isNull():
            self._set_status("err", "no image from document")
            return
        self._png_cache = qimage_to_png_bytes(img)
        self._session_id = None
        self._canvas.set_source_image(img)
        self._set_status("idle", "image captured")

    def _on_model_changed(self, _text: str) -> None:
        self._session_id = None

    def _on_prompts_changed(self) -> None:
        points, labels, box = self._canvas.prompts_snapshot()
        if not points and box is None:
            self._masks = []
            self._scores = []
            self._canvas.set_candidates([])
            self._refresh_candidate_buttons()
            self._set_status("idle", "prompts cleared")
            return
        self._set_status("busy", "predicting...")
        self._worker.submit(
            {
                "op": "predict",
                "base_url": self._base_url(),
                "session_id": self._session_id,
                "png": self._png_cache,
                "model": self._model_combo.currentText(),
                "points": points,
                "labels": labels,
                "box": box,
                "multimask_output": True,
            }
        )

    # -- worker results -----------------------------------------------------------

    def _on_worker_result(self, msg: dict) -> None:
        job = msg.get("job")
        if not msg.get("ok"):
            kind = msg.get("error_type", "")
            text = msg.get("message", "unknown error")
            if kind == "Sam2RouteMissingError":
                self._set_status("err", "routes missing - restart ComfyUI")
            elif kind == "Sam2ConnectionError":
                self._set_status("err", f"server unreachable: {text[:80]}")
            else:
                self._set_status("err", text[:120])
            return
        data = msg.get("data") or {}
        if job == "health":
            self._populate_models(data.get("available_models") or [])
            if data.get("loaded", False):
                self._set_status("ok", f"online - model loaded ({msg['ms']:.0f} ms)")
            else:
                self._set_status("ok", f"online - model idle ({msg['ms']:.0f} ms)")
        elif job == "set_image":
            self._session_id = data.get("session_id")
            self._set_status("ok", f"image encoded ({msg['ms']:.0f} ms)")
        elif job == "predict":
            self._session_id = data.get("session_id") or self._session_id
            self._on_predict_result(data)
        elif job == "unload":
            self._set_status("ok", "VRAM freed")

    def _populate_models(self, models: list) -> None:
        if not models:
            return
        current = self._model_combo.currentText()
        self._model_combo.blockSignals(True)
        self._model_combo.clear()
        self._model_combo.addItems(models)
        if current in models:
            self._model_combo.setCurrentText(current)
        self._model_combo.blockSignals(False)

    def _on_predict_result(self, data: dict) -> None:
        masks: list[QImage] = []
        scores: list[float] = []
        raw_scores = data.get("scores") or []
        for i, b64 in enumerate(data.get("masks_png_b64") or []):
            try:
                img = maskutil.decode_mask_png(base64.b64decode(b64))
            except (ValueError, TypeError):
                img = None
            if img is not None:
                masks.append(img)
                if i < len(raw_scores):
                    scores.append(float(raw_scores[i]))
        self._masks = masks
        self._scores = scores
        self._best_index = int(data.get("best_index", 0))
        self._refresh_candidate_buttons()
        if not masks:
            self._set_status("err", "prediction returned no usable masks")
            return
        if self._user_picked:
            sel = min(self._selected, len(masks) - 1)
        else:
            sel = min(self._best_index, len(masks) - 1)
        self._user_picked = False
        self._select_candidate(sel, user=False)
        self._set_status("ok", f"mask ready ({len(masks)} candidates)")

    def _refresh_candidate_buttons(self) -> None:
        for i, btn in enumerate(self._candidate_btns):
            if i < len(self._scores):
                btn.setText(f"{i + 1}: {self._scores[i]:.2f}")
            else:
                btn.setText(f"{i + 1}: -")
            style = ""
            if self._masks and i == self._best_index:
                style += "border: 2px solid #4DA3FF;"
            if self._masks and i == self._selected:
                style += "font-weight: bold;"
            btn.setStyleSheet(style)

    def _select_candidate(self, index: int, user: bool) -> None:
        if not self._masks:
            return
        index = max(0, min(index, len(self._masks) - 1))
        self._selected = index
        if user:
            self._user_picked = True
        self._canvas.set_candidates(self._masks)
        self._canvas.select_candidate(index)
        self._refresh_candidate_buttons()

    # -- apply ----------------------------------------------------------------------

    def _apply_options(self, mode: str) -> dict:
        grow_value = self._grow_spin.value()
        return {
            "mode": mode,
            "grow": max(0, grow_value),
            "shrink": max(0, -grow_value),
            "feather": self._feather_spin.value(),
            "source": self._source_combo.currentData(),
        }

    def _apply_selection(self) -> None:
        self._apply_mode(_APPLY_MODES[self._apply_mode_combo.currentText()])

    def _apply_mode(self, mode: str) -> None:
        mask = self._canvas.final_mask()
        if mask is None:
            self._set_status("err", "no mask yet - add points or a box first")
            return
        self._apply_callback(mask, self._apply_options(mode))
        self._set_status("ok", f"applied: {mode}")

    # -- status -----------------------------------------------------------------------

    def _set_status(self, kind: str, text: str) -> None:
        colors = {"ok": "#2ecc40", "warn": "#f1c40f", "err": "#ff4136", "busy": "#7fdbff"}
        self._status_dot.setStyleSheet(f"color: {colors.get(kind, '#7f8c8d')};")
        self._status_label.setText(text)

    # -- lifecycle ----------------------------------------------------------------------

    def closeEvent(self, event) -> None:  # noqa: N802
        self._save_settings()
        self._worker.stop()
        super().closeEvent(event)