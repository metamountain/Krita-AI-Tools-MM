"""Tests for the sam2_select Krita plugin (client, mask utils, dialog).

Runs on the system Python outside Krita (requires PyQt6 + aiohttp):

    python krita-sam2\\tests\\test_plugin.py

Covers:
  1. Sam2Client against a real temporary loopback aiohttp mock server
     (health, set_image, predict, unload, 404 route-missing, 404 session
     expired, 400 error, connection refused).
  2. Scanline stride-stripping helpers (width NOT divisible by 4, e.g. 13x7).
  3. Headless PyQt6 dialog/canvas interaction: plain/Shift/Alt clicks,
     right-click, Ctrl+drag box, candidate keys 1/2/3, Ctrl+Z undo, C clear,
     I invert, apply callbacks and settings persistence.
"""

from __future__ import annotations

import asyncio
import base64
import os
import struct
import sys
import threading
import time
import traceback
import zlib

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PLUGIN_DIR = os.path.join(ROOT, "plugin")
sys.path.insert(0, PLUGIN_DIR)

from aiohttp import web  # noqa: E402

from sam2_select import client as sam2_client  # noqa: E402
from sam2_select import maskutil  # noqa: E402

RESULTS = []


def check(name: str, fn):
    t0 = time.perf_counter()
    try:
        info = fn() or ""
        RESULTS.append((name, True, info, time.perf_counter() - t0))
        print(f"  PASS  {name}  ({info})")
    except Exception as exc:  # noqa: BLE001
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}", time.perf_counter() - t0))
        print(f"  FAIL  {name}: {type(exc).__name__}: {exc}")
        traceback.print_exc()


# ---------------------------------------------------------------------------
# Minimal pure-stdlib PNG writer (grayscale 8-bit) for mock masks
# ---------------------------------------------------------------------------


def png_bytes(width: int, height: int, value: int) -> bytes:
    raw = b"".join(b"\x00" + bytes([value]) * width for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


# ---------------------------------------------------------------------------
# Mock aiohttp server (mirrors the real comfyui_sam2_interactive routes)
# ---------------------------------------------------------------------------


def make_mock_app(record: dict) -> web.Application:
    async def health(request):
        return web.json_response(
            {
                "ok": True,
                "loaded": True,
                "model": "sam2.1_hiera_large-fp16.safetensors",
                "available_models": ["sam2.1_hiera_large-fp16.safetensors"],
                "sessions": 1,
                "device": "cuda:0",
                "vram_allocated_mb": 123.0,
            }
        )

    async def set_image(request):
        data = await request.read()
        record["set_image_bytes"] = len(data)
        if data == b"BAD":
            return web.json_response({"error": "Could not decode image"}, status=400)
        return web.json_response(
            {
                "session_id": "a" * 32,
                "width": 64,
                "height": 48,
                "model": request.query.get("model") or "default",
                "device": "cuda:0",
                "encode_ms": 12.5,
            }
        )

    async def predict(request):
        body = await request.json()
        sid = body.get("session_id")
        if sid == "f" * 32:
            return web.json_response({"error": "Unknown or expired session_id"}, status=404)
        if not body.get("points") and not body.get("box"):
            return web.json_response({"error": "Provide at least one point or a box"}, status=400)
        masks = [
            base64.b64encode(png_bytes(64, 48, 255 if i != 1 else 128)).decode()
            for i in range(3)
        ]
        return web.json_response(
            {
                "session_id": sid,
                "width": 64,
                "height": 48,
                "best_index": 1,
                "scores": [0.71, 0.93, 0.42],
                "masks_png_b64": masks,
                "predict_ms": 8.0,
            }
        )

    async def unload(request):
        return web.json_response({"unloaded": True})

    app = web.Application()
    app.router.add_get("/sam2_interactive/health", health)
    app.router.add_post("/sam2_interactive/set_image", set_image)
    app.router.add_post("/sam2_interactive/predict", predict)
    app.router.add_post("/sam2_interactive/unload", unload)
    return app


def make_empty_app() -> web.Application:
    """Server WITHOUT the sam2 routes -> everything 404s (route missing)."""
    return web.Application()


def start_mock(app: web.Application):
    loop = asyncio.new_event_loop()
    info: dict = {}
    ready = threading.Event()

    def _run():
        asyncio.set_event_loop(loop)

        async def _setup():
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            info["port"] = site._server.sockets[0].getsockname()[1]
            info["runner"] = runner
            ready.set()

        loop.run_until_complete(_setup())
        loop.run_forever()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    if not ready.wait(10):
        raise RuntimeError("mock server did not start")
    return loop, info["port"], thread, info


def stop_mock(loop, info, thread):
    async def _cleanup():
        await info["runner"].cleanup()

    try:
        asyncio.run_coroutine_threadsafe(_cleanup(), loop).result(5)
    except Exception:  # noqa: BLE001
        pass
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)


# ---------------------------------------------------------------------------
# 1. Client tests against the loopback mock
# ---------------------------------------------------------------------------


def run_client_tests():
    record: dict = {}
    app = make_mock_app(record)
    loop, port, thread, info = start_mock(app)
    empty_loop, empty_port, empty_thread, empty_info = start_mock(make_empty_app())
    base = f"http://127.0.0.1:{port}"
    try:
        client = sam2_client.Sam2Client(base, timeout=10)

        def t_health():
            res = client.health()
            assert res["ok"] is True, res
            assert "sam2.1_hiera_large-fp16.safetensors" in res["available_models"]
            return "ok"

        check("client: health", t_health)

        png = png_bytes(8, 6, 200)

        def t_set_image():
            res = client.set_image(png)
            assert res["session_id"] == "a" * 32, res
            assert res["width"] == 64 and res["height"] == 48
            assert record.get("set_image_bytes") == len(png)
            return f"bytes={record.get('set_image_bytes')}"

        check("client: set_image (raw body)", t_set_image)

        def t_set_image_model():
            res = client.set_image(png, model="sam2.1_hiera_small.pt")
            assert res["model"] == "sam2.1_hiera_small.pt", res
            return "model query forwarded"

        check("client: set_image with ?model=", t_set_image_model)

        def t_predict():
            res = client.predict("a" * 32, [[4, 3]], [1], multimask_output=True)
            assert len(res["masks_png_b64"]) == 3
            assert res["best_index"] == 1
            assert res["scores"] == [0.71, 0.93, 0.42]
            img = maskutil.decode_mask_png(base64.b64decode(res["masks_png_b64"][0]))
            assert img is not None and img.width() == 64 and img.height() == 48
            return "3 masks decoded"

        check("client: predict", t_predict)

        def t_predict_box():
            res = client.predict("a" * 32, [], [], box=[1, 2, 30, 40])
            assert len(res["masks_png_b64"]) == 3
            return "box prompt ok"

        check("client: predict with box", t_predict_box)

        def t_unload():
            res = client.unload()
            assert res == {"unloaded": True}, res
            return "unloaded"

        check("client: unload", t_unload)

        def t_session_expired():
            try:
                client.predict("f" * 32, [[1, 1]], [1])
            except sam2_client.Sam2SessionExpiredError:
                return "404 -> Sam2SessionExpiredError"
            raise AssertionError("expected Sam2SessionExpiredError")

        check("client: 404 predict -> session expired", t_session_expired)

        def t_api_error_400():
            try:
                client.predict("a" * 32, [], [])
            except sam2_client.Sam2ApiError as exc:
                assert exc.status == 400, exc.status
                assert "point" in exc.message.lower()
                return f"400 -> {exc.message[:40]!r}"
            raise AssertionError("expected Sam2ApiError")

        check("client: 400 predict -> Sam2ApiError", t_api_error_400)

        def t_api_error_set_image():
            try:
                client.set_image(b"BAD")
            except sam2_client.Sam2ApiError as exc:
                assert exc.status == 400
                return "set_image 400 ok"
            raise AssertionError("expected Sam2ApiError")

        check("client: 400 set_image -> Sam2ApiError", t_api_error_set_image)

        empty_client = sam2_client.Sam2Client(f"http://127.0.0.1:{empty_port}", timeout=10)

        def t_route_missing_health():
            try:
                empty_client.health()
            except sam2_client.Sam2RouteMissingError as exc:
                assert "restart" in str(exc).lower() or "ComfyUI" in str(exc)
                return "health 404 -> route missing"
            raise AssertionError("expected Sam2RouteMissingError")

        check("client: 404 health -> Sam2RouteMissingError", t_route_missing_health)

        def t_route_missing_set_image():
            try:
                empty_client.set_image(png)
            except sam2_client.Sam2RouteMissingError:
                return "set_image 404 -> route missing"
            raise AssertionError("expected Sam2RouteMissingError")

        check("client: 404 set_image -> Sam2RouteMissingError", t_route_missing_set_image)

        def t_connection_refused():
            dead = sam2_client.Sam2Client("http://127.0.0.1:9", timeout=5)
            try:
                dead.health()
            except sam2_client.Sam2ConnectionError:
                return "refused -> Sam2ConnectionError"
            raise AssertionError("expected Sam2ConnectionError")

        check("client: connection refused -> Sam2ConnectionError", t_connection_refused)

        def t_default_url(tmp_path):
            cfg = os.path.join(tmp_path, "settings.json")
            with open(cfg, "w", encoding="utf-8") as fh:
                fh.write('{"server_url": "http://example.test:8188/"}')
            url = sam2_client.read_ai_diffusion_server_url(cfg)
            assert url == "http://example.test:8188/", url
            missing = sam2_client.read_ai_diffusion_server_url(
                os.path.join(tmp_path, "nope.json")
            )
            assert missing is None
            return "settings read + fallback None"

        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            check("client: ai_diffusion settings URL", lambda: t_default_url(tmp))
    finally:
        stop_mock(loop, info, thread)
        stop_mock(empty_loop, empty_info, empty_thread)


# ---------------------------------------------------------------------------
# 2. Scanline / mask utility tests
# ---------------------------------------------------------------------------


def run_maskutil_tests():
    def t_extract_tight_padded():
        # w=13, h=7 -> Qt pads each scanline to 16 bytes
        w, h, stride = 13, 7, 16
        padded = bytearray()
        for y in range(h):
            row = bytes([(y * w + x) % 251 for x in range(w)])
            padded += row
            padded += b"\xEE" * (stride - w)  # padding must be stripped
        tight = maskutil.extract_tight_rows(bytes(padded), w, h, stride)
        assert len(tight) == w * h == 91, len(tight)
        for y in range(h):
            for x in range(w):
                assert tight[y * w + x] == (y * w + x) % 251
        return "13x7 padded->tight ok"

    check("maskutil: extract_tight_rows strips padding (13x7)", t_extract_tight_padded)

    def t_grayscale_roundtrip():
        from PyQt6.QtGui import QImage

        w, h = 13, 7
        data = bytes([(x * 7 + y * 13) % 256 for y in range(h) for x in range(w)])
        img = QImage(data, w, h, w, QImage.Format.Format_Grayscale8).copy()
        tight = maskutil.grayscale_tight_bytes(img)
        assert len(tight) == 91, len(tight)
        assert tight == data
        back = maskutil.bytes_to_grayscale_qimage(tight, w, h)
        assert back.width() == w and back.height() == h
        assert maskutil.grayscale_tight_bytes(back) == data
        return "QImage <-> tight bytes roundtrip"

    check("maskutil: grayscale tight roundtrip (13x7)", t_grayscale_roundtrip)

    def t_invert():
        from PyQt6.QtGui import QImage

        data = bytes([0, 255, 128, 1, 254] * 5 + [0] * 60)  # 85 bytes = 5x17? use 13x7=91
        data = (data + bytes(91))[:91]
        img = maskutil.bytes_to_grayscale_qimage(data, 13, 7)
        inv = maskutil.invert_grayscale_qimage(img)
        inv_bytes = maskutil.grayscale_tight_bytes(inv)
        assert inv_bytes == bytes(255 - b for b in data)
        return "invert 0<->255 exact"

    check("maskutil: invert grayscale", t_invert)

    def t_tinted_overlay():
        from PyQt6.QtGui import QColor, QImage

        # 8x4 mask: left column 255, rest 0
        data = bytearray()
        for y in range(4):
            for x in range(8):
                data.append(255 if x == 0 else 0)
        mask = maskutil.bytes_to_grayscale_qimage(bytes(data), 8, 4)
        overlay = maskutil.tinted_mask_overlay(
            mask, QColor(0x2B, 0x8C, 0xFF), 50
        )
        assert overlay is not None
        px = overlay.pixelColor(0, 0)
        assert (px.red(), px.green(), px.blue()) == (0x2B, 0x8C, 0xFF)
        assert px.alpha() == 127, px.alpha()  # 255 * 50%
        assert overlay.pixelColor(3, 2).alpha() == 0
        return "tint + alpha scaling ok"

    check("maskutil: tinted overlay alpha", t_tinted_overlay)

    def t_png_roundtrip():
        raw = png_bytes(13, 7, 200)
        img = maskutil.decode_mask_png(raw)
        assert img is not None and img.width() == 13 and img.height() == 7
        assert maskutil.grayscale_tight_bytes(img)[0] == 200
        assert maskutil.decode_mask_png(b"not a png") is None
        return "PNG decode ok"

    check("maskutil: PNG mask decode", t_png_roundtrip)

    def t_alpha_argb():
        from PyQt6.QtGui import QImage

        data = bytes([255, 0, 64] + [0] * 88)  # 91 bytes
        mask = maskutil.bytes_to_grayscale_qimage(data, 13, 7)
        argb = maskutil.mask_to_alpha_argb_qimage(mask)
        assert argb.format() == QImage.Format.Format_ARGB32
        assert argb.pixelColor(0, 0).alpha() == 255
        assert argb.pixelColor(1, 0).alpha() == 0
        assert argb.pixelColor(2, 0).alpha() == 64
        return "alpha ARGB build ok"

    check("maskutil: mask_to_alpha_argb", t_alpha_argb)


# ---------------------------------------------------------------------------
# 3. Headless dialog / canvas tests
# ---------------------------------------------------------------------------


def run_dialog_tests():
    from PyQt6.QtCore import QPoint, QPointF, QSettings, Qt
    from PyQt6.QtGui import QColor, QImage
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QApplication

    import sam2_select.dialog as dialog_mod

    app = QApplication.instance() or QApplication([])

    record: dict = {}
    loop, port, thread, info = start_mock(make_mock_app(record))
    base = f"http://127.0.0.1:{port}"

    import tempfile

    tmpdir = tempfile.mkdtemp(prefix="sam2_plugin_test_")
    ini_path = os.path.join(tmpdir, "settings.ini")

    def make_settings():
        # Pre-seed the server URL so no real network call is ever attempted.
        with open(ini_path, "w", encoding="utf-8") as fh:
            fh.write("[General]\nserver_url=%s/\n" % base)
        return QSettings(ini_path, QSettings.Format.IniFormat)

    def make_image():
        img = QImage(64, 48, QImage.Format.Format_ARGB32)
        img.fill(QColor(90, 130, 200))
        return img

    applied: list = []

    def image_provider(source_mode):
        record["last_source"] = source_mode
        return make_image()

    def apply_callback(mask, options):
        applied.append((mask, dict(options)))

    dlg = dialog_mod.Sam2SelectDialog(
        image_provider, apply_callback, settings=make_settings()
    )
    canvas = dlg._canvas

    def wait_for(predicate, timeout=8.0, what="condition"):
        deadline = time.time() + timeout
        while time.time() < deadline:
            app.processEvents()
            if predicate():
                return True
            time.sleep(0.02)
        raise AssertionError(f"timeout waiting for {what}")

    def reset_view():
        # Deterministic 1:1 mapping for click coordinate assertions.
        canvas._scale = 1.0
        canvas._offset = QPointF(0.0, 0.0)

    try:
        # -- dialog bootstraps against the mock server -------------------------
        def t_boot():
            wait_for(lambda: "online" in dlg._status_label.text(), what="health online")
            models = [dlg._model_combo.itemText(i) for i in range(dlg._model_combo.count())]
            assert "sam2.1_hiera_large-fp16.safetensors" in models, models
            assert record.get("last_source") == "merged"
            return "health + model list ok"

        check("dialog: boot health + models", t_boot)

        reset_view()

        # -- plain left click adds a positive point ----------------------------
        def t_plain_click():
            n_before = len(canvas.prompts_snapshot()[0])
            QTest.mouseClick(
                canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(20, 15)
            )
            pts, labels, _box = canvas.prompts_snapshot()
            assert len(pts) == n_before + 1
            assert pts[-1] == (20.0, 15.0), pts[-1]
            assert labels[-1] == 1
            return f"point at {pts[-1]}"

        check("dialog: plain click -> + point", t_plain_click)

        # -- Shift+click also adds positive -------------------------------------
        def t_shift_click():
            QTest.mouseClick(
                canvas,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.ShiftModifier,
                QPoint(30, 20),
            )
            pts, labels, _box = canvas.prompts_snapshot()
            assert pts[-1] == (30.0, 20.0) and labels[-1] == 1
            return "shift + point"

        check("dialog: Shift+click -> + point", t_shift_click)

        # -- Alt+click adds negative --------------------------------------------
        def t_alt_click():
            QTest.mouseClick(
                canvas,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.AltModifier,
                QPoint(25, 25),
            )
            pts, labels, _box = canvas.prompts_snapshot()
            assert pts[-1] == (25.0, 25.0) and labels[-1] == 0
            return "alt - point"

        check("dialog: Alt+click -> - point", t_alt_click)

        # -- right click adds negative ------------------------------------------
        def t_right_click():
            QTest.mouseClick(
                canvas, Qt.MouseButton.RightButton, Qt.KeyboardModifier.NoModifier, QPoint(10, 40)
            )
            pts, labels, _box = canvas.prompts_snapshot()
            assert pts[-1] == (10.0, 40.0) and labels[-1] == 0
            return "right - point"

        check("dialog: right-click -> - point", t_right_click)

        # -- prediction round trip populates candidates --------------------------
        def t_prediction():
            wait_for(
                lambda: len(dlg._masks) == 3,
                what="3 candidate masks",
            )
            wait_for(lambda: dlg._status_label.text().startswith("mask ready"))
            assert dlg._selected == 1, dlg._selected  # best_index auto-selected
            assert "0.93" in dlg._candidate_btns[1].text()
            assert canvas.final_mask() is not None
            return "best_index=1 auto-selected, scores shown"

        check("dialog: predict -> candidates + auto best", t_prediction)

        # -- Ctrl+drag draws a box ------------------------------------------------
        def t_ctrl_drag_box():
            QTest.mousePress(
                canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, QPoint(5, 5)
            )
            QTest.mouseMove(canvas, QPoint(40, 35))
            QTest.mouseRelease(
                canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, QPoint(40, 35)
            )
            _pts, _labels, box = canvas.prompts_snapshot()
            assert box == (5.0, 5.0, 40.0, 35.0), box
            return f"box={box}"

        check("dialog: Ctrl+drag -> box", t_ctrl_drag_box)

        # -- tiny (<3px) ctrl drag is ignored -------------------------------------
        def t_tiny_drag_ignored():
            before = canvas.prompts_snapshot()[2]
            QTest.mousePress(
                canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, QPoint(50, 5)
            )
            QTest.mouseMove(canvas, QPoint(52, 6))
            QTest.mouseRelease(
                canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ControlModifier, QPoint(52, 6)
            )
            after = canvas.prompts_snapshot()[2]
            assert after == before, (before, after)
            return "2px drag ignored"

        check("dialog: tiny ctrl drag ignored", t_tiny_drag_ignored)

        # -- candidate keys 1/2/3 ---------------------------------------------------
        def t_candidate_keys():
            QTest.keyClick(canvas, Qt.Key.Key_3)
            assert dlg._selected == 2, dlg._selected
            QTest.keyClick(canvas, Qt.Key.Key_1)
            assert dlg._selected == 0, dlg._selected
            QTest.keyClick(canvas, Qt.Key.Key_2)
            assert dlg._selected == 1, dlg._selected
            return "keys 1/2/3 switch candidates"

        check("dialog: candidate keys", t_candidate_keys)

        # -- Ctrl+Z undoes the last point ------------------------------------------
        def t_undo():
            pts_before, labels_before, _ = canvas.prompts_snapshot()
            QTest.mouseClick(
                canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(15, 12)
            )
            assert len(canvas.prompts_snapshot()[0]) == len(pts_before) + 1
            QTest.keyClick(canvas, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
            pts_after = canvas.prompts_snapshot()[0]
            assert pts_after == pts_before, "undo did not restore previous points"
            return "ctrl+Z removed last point"

        check("dialog: Ctrl+Z undo", t_undo)

        # -- C clears everything ----------------------------------------------------
        def t_clear():
            QTest.keyClick(canvas, Qt.Key.Key_C)
            pts, labels, box = canvas.prompts_snapshot()
            assert pts == [] and labels == [] and box is None
            return "clear ok"

        check("dialog: C clear", t_clear)

        # -- I inverts ----------------------------------------------------------------
        def t_invert():
            assert not canvas.is_inverted()
            QTest.keyClick(canvas, Qt.Key.Key_I)
            assert canvas.is_inverted()
            assert dlg._invert_btn.isChecked()  # button syncs with canvas
            QTest.keyClick(canvas, Qt.Key.Key_I)
            assert not canvas.is_inverted()
            return "invert toggles + syncs"

        check("dialog: I invert", t_invert)

        # -- B toggles box mode ---------------------------------------------------------
        def t_box_mode():
            QTest.keyClick(canvas, Qt.Key.Key_B)
            assert canvas.is_box_mode() and dlg._box_btn.isChecked()
            # in box mode a plain left drag draws a box without Ctrl
            QTest.mousePress(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(8, 8))
            QTest.mouseMove(canvas, QPoint(30, 28))
            QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(30, 28))
            _pts, _labels, box = canvas.prompts_snapshot()
            assert box == (8.0, 8.0, 30.0, 28.0), box
            QTest.keyClick(canvas, Qt.Key.Key_B)
            assert not canvas.is_box_mode()
            return "box-mode drag ok"

        check("dialog: B box mode + drag", t_box_mode)

        # -- apply callbacks -------------------------------------------------------------
        def t_apply():
            applied.clear()
            # Reset cached masks so we can wait for a genuinely fresh result.
            dlg._masks = []
            QTest.mouseClick(
                canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(20, 20)
            )
            wait_for(lambda: len(dlg._masks) == 3, what="fresh masks")
            dlg._apply_mode_combo.setCurrentText("Add")
            dlg._grow_spin.setValue(5)
            dlg._feather_spin.setValue(3)
            dlg._apply_btn.click()
            assert len(applied) == 1
            mask, options = applied[0]
            assert mask is not None and not mask.isNull()
            assert options["mode"] == "add"
            assert options["grow"] == 5 and options["shrink"] == 0
            assert options["feather"] == 3
            assert options["source"] == "merged"
            return "apply(add) callback ok"

        check("dialog: apply selection callback", t_apply)

        def t_transparency_cutout():
            applied.clear()
            dlg._tm_btn.click()
            dlg._cutout_btn.click()
            modes = [opts["mode"] for _m, opts in applied]
            assert modes == ["transparency", "cutout"], modes
            return "transparency + cutout modes"

        check("dialog: transparency/cutout buttons", t_transparency_cutout)

        # -- settings persistence --------------------------------------------------------
        def t_settings():
            dlg._url_edit.setText("http://persist.test:1234")
            dlg._grow_spin.setValue(7)
            dlg.close()  # triggers closeEvent -> _save_settings
            settings2 = QSettings(ini_path, QSettings.Format.IniFormat)
            assert settings2.value("server_url") == "http://persist.test:1234"
            assert int(settings2.value("grow_shrink")) == 7
            return "settings saved + restored"

        check("dialog: settings persistence", t_settings)

        # -- worker runs jobs on a separate thread (not the GUI thread) --------
        def t_worker_thread():
            worker = dialog_mod._Worker()
            done = threading.Event()
            recorded: dict = {}

            def fake_execute(job):
                recorded["tid"] = threading.get_ident()
                done.set()
                return {"ok": True}

            worker._execute = fake_execute  # instance attr shadows the method
            worker.start()
            worker.submit({"op": "health", "base_url": "http://unused"})
            assert done.wait(5.0), "worker never ran the job"
            worker.stop()
            main_tid = threading.get_ident()
            assert recorded["tid"] != main_tid, "job ran on the GUI/main thread!"
            return "job executed off the GUI thread"

        check("dialog: worker thread isolation", t_worker_thread)
    finally:
        try:
            dlg.close()
        except Exception:  # noqa: BLE001
            pass
        stop_mock(loop, info, thread)


def main() -> int:
    print("=" * 72)
    print("sam2_select plugin tests (client / maskutil / headless dialog)")
    print("=" * 72)
    run_client_tests()
    run_maskutil_tests()
    run_dialog_tests()
    print("=" * 72)
    passed = sum(1 for _, ok, _, _ in RESULTS if ok)
    failed = len(RESULTS) - passed
    for name, ok, info, dt in RESULTS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  ({dt:.1f}s)  {info}")
    print(f"RESULT: {passed} passed, {failed} failed, {len(RESULTS)} total")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())