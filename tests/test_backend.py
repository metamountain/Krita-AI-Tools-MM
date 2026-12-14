"""Real GPU + HTTP integration tests for the comfyui_sam2_interactive backend.

Run with the ComfyUI embedded Python (real RTX 4090, CUDA_VISIBLE_DEVICES unset):

    D:\\ComfyUI_windows_portable\\python_embeded\\python.exe krita-sam2\\tests\\test_backend.py

Covers: model load + set_image, positive/negative point prompts, box prompt,
edge cases (404/400/LRU eviction) and the full aiohttp HTTP layer incl. VRAM
release after /unload.
"""

from __future__ import annotations

import asyncio
import base64
import io
import os
import sys
import time
import traceback

import numpy as np

# Make the package importable without installation.
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import torch  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from comfyui_sam2_interactive.engine import (  # noqa: E402
    InvalidInputError,
    SAM2InteractiveEngine,
    SessionNotFoundError,
)
from comfyui_sam2_interactive.routes import register_routes  # noqa: E402

# ---------------------------------------------------------------------------
# Ground-truth scene: 1024x768 gradient background + circle + rectangle
# ---------------------------------------------------------------------------
W, H = 1024, 768
CIRCLE_CX, CIRCLE_CY, CIRCLE_R = 300, 384, 140
RECT = (620, 240, 900, 540)  # x0, y0, x1, y1


def make_scene_png() -> bytes:
    """Synthetic 1024x768 image: gradient bg, white circle, yellow rectangle."""
    grad = np.tile(np.linspace(40, 200, W, dtype=np.uint8)[None, :], (H, 1))
    img = np.stack([grad, grad, grad], axis=-1)
    pil = Image.fromarray(img, mode="RGB")
    draw = ImageDraw.Draw(pil)
    draw.ellipse(
        (CIRCLE_CX - CIRCLE_R, CIRCLE_CY - CIRCLE_R, CIRCLE_CX + CIRCLE_R, CIRCLE_CY + CIRCLE_R),
        fill=(255, 255, 255),
    )
    draw.rectangle(RECT, fill=(255, 255, 0))
    buf = io.BytesIO()
    pil.save(buf, format="PNG")
    return buf.getvalue()


def circle_gt() -> np.ndarray:
    yy, xx = np.mgrid[0:H, 0:W]
    return (xx - CIRCLE_CX) ** 2 + (yy - CIRCLE_CY) ** 2 <= CIRCLE_R**2


def rect_gt() -> np.ndarray:
    m = np.zeros((H, W), dtype=bool)
    m[RECT[1] : RECT[3], RECT[0] : RECT[2]] = True
    return m


def decode_png_b64(b64: str) -> np.ndarray:
    data = base64.b64decode(b64)
    arr = np.asarray(Image.open(io.BytesIO(data)).convert("L"))
    return arr > 127


def iou(a: np.ndarray, b: np.ndarray) -> float:
    inter = np.logical_and(a, b).sum()
    union = np.logical_or(a, b).sum()
    return float(inter) / float(union) if union else 0.0


# ---------------------------------------------------------------------------
# Tiny test harness
# ---------------------------------------------------------------------------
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


def assert_close(a, b, tol, msg):
    if abs(a - b) > tol:
        raise AssertionError(f"{msg}: {a} vs {b} (tol {tol})")


# ---------------------------------------------------------------------------
# Test phases
# ---------------------------------------------------------------------------
def main() -> int:
    print("=" * 72)
    print("SAM2 interactive backend - GPU + HTTP integration tests")
    print("=" * 72)
    assert "CUDA_VISIBLE_DEVICES" not in os.environ or os.environ["CUDA_VISIBLE_DEVICES"] == "", (
        "CUDA_VISIBLE_DEVICES must be unset/empty for the real-GPU run"
    )
    assert torch.cuda.is_available(), "CUDA not available - aborting (real GPU required)"
    free_b, total_b = torch.cuda.mem_get_info()
    print(f"GPU: {torch.cuda.get_device_name(0)}  free VRAM: {free_b / 2**20:.0f} MiB / {total_b / 2**20:.0f} MiB")
    if free_b < 1.5 * 2**30:
        print("WARNING: less than 1.5 GiB free VRAM; large fp16 model may OOM (CPU fallback kicks in)")

    png = make_scene_png()
    gt_circle = circle_gt()
    gt_rect = rect_gt()

    engine = SAM2InteractiveEngine(idle_timeout=600.0)  # keep model alive across phases

    # -- 1. status / discovery ---------------------------------------------
    def t_status():
        st = engine.status()
        assert st["ok"] is True
        assert st["loaded"] is False
        assert "sam2.1_hiera_large-fp16.safetensors" in st["available_models"], st["available_models"]
        assert st["sessions"] == 0
        return f"models={len(st['available_models'])}"

    check("status() before load", t_status)

    # -- 2. set_image --------------------------------------------------------
    session = {}

    def t_set_image():
        res = engine.set_image(png)
        session.update(res)
        assert isinstance(res["session_id"], str) and len(res["session_id"]) == 32
        assert res["width"] == W and res["height"] == H, res
        assert res["model"] == "sam2.1_hiera_large-fp16.safetensors"
        assert res["device"].startswith("cuda"), f"expected cuda, got {res['device']}"
        assert res["encode_ms"] > 0
        st = engine.status()
        assert st["loaded"] is True and st["sessions"] == 1
        return f"encode_ms={res['encode_ms']}, device={res['device']}"

    check("set_image (1024x768, cuda)", t_set_image)

    sid = session["session_id"]

    # -- 3. positive point click inside circle ------------------------------
    pred_pos = {}

    def t_positive_click():
        res = engine.predict(sid, points=[[CIRCLE_CX, CIRCLE_CY]], labels=[1], multimask_output=True)
        pred_pos.update(res)
        assert len(res["masks_png_b64"]) == 3, res["masks_png_b64"].__len__()
        assert len(res["scores"]) == 3
        assert all(isinstance(s, float) for s in res["scores"])
        assert 0 <= res["best_index"] < 3
        best = decode_png_b64(res["masks_png_b64"][res["best_index"]])
        iou_c = iou(best, gt_circle)
        # background exclusion: mask must not cover the rectangle region
        rect_overlap = float(best[gt_rect].mean())
        assert iou_c > 0.8, f"best mask IoU with circle = {iou_c:.3f} (need > 0.8)"
        assert rect_overlap < 0.05, f"best mask covers rectangle region: {rect_overlap:.3f}"
        pred_pos["_iou"] = iou_c
        return f"best_index={res['best_index']}, IoU(circle)={iou_c:.3f}, predict_ms={res['predict_ms']}"

    check("positive point click -> circle mask", t_positive_click)

    # -- 4. negative point + box prompt -------------------------------------
    def t_negative_and_box():
        # Negative point inside the rectangle while clicking the circle:
        res_neg = engine.predict(
            sid,
            points=[[CIRCLE_CX, CIRCLE_CY], [760, 390]],
            labels=[1, 0],
            multimask_output=True,
        )
        best_neg = decode_png_b64(res_neg["masks_png_b64"][res_neg["best_index"]])
        iou_neg = iou(best_neg, gt_circle)
        rect_leak = float(best_neg[gt_rect].mean())
        assert iou_neg > 0.6, f"negative-point mask lost the circle: IoU={iou_neg:.3f}"
        assert rect_leak < 0.05, f"negative point did not carve out rectangle: leak={rect_leak:.3f}"

        # Box prompt alone must isolate the rectangle:
        res_box = engine.predict(sid, points=[], labels=[], box=list(RECT), multimask_output=True)
        best_box = decode_png_b64(res_box["masks_png_b64"][res_box["best_index"]])
        iou_box = iou(best_box, gt_rect)
        assert iou_box > 0.8, f"box mask IoU with rectangle = {iou_box:.3f}"
        return f"neg-point IoU(circle)={iou_neg:.3f} leak={rect_leak:.3f}; box IoU(rect)={iou_box:.3f}"

    check("negative point + box prompt", t_negative_and_box)

    # -- 5. edge cases -------------------------------------------------------
    def t_edge_cases():
        # Unknown session -> SessionNotFoundError (mapped to 404 over HTTP)
        try:
            engine.predict("deadbeef" * 8, points=[[1, 1]], labels=[1])
            raise AssertionError("unknown session did not raise")
        except SessionNotFoundError:
            pass

        # Empty points and no box -> InvalidInputError (400)
        try:
            engine.predict(sid, points=[], labels=[])
            raise AssertionError("empty prompt did not raise")
        except InvalidInputError:
            pass

        # points/labels length mismatch -> 400
        try:
            engine.predict(sid, points=[[1, 1]], labels=[1, 0])
            raise AssertionError("mismatched labels did not raise")
        except InvalidInputError:
            pass

        # Malformed image -> 400
        try:
            engine.set_image(b"this-is-not-an-image")
            raise AssertionError("malformed image did not raise")
        except InvalidInputError:
            pass

        # Empty payload -> 400
        try:
            engine.set_image(b"")
            raise AssertionError("empty payload did not raise")
        except InvalidInputError:
            pass
        return "404/400 paths ok"

    check("edge cases (404/400 classes)", t_edge_cases)

    # -- 6. LRU eviction (>2 sessions drops oldest) --------------------------
    def t_lru():
        first = engine.set_image(png)["session_id"]
        second = engine.set_image(png)["session_id"]
        third = engine.set_image(png)["session_id"]
        st = engine.status()
        assert st["sessions"] == 2, f"expected 2 cached sessions, got {st['sessions']}"
        try:
            engine.predict(first, points=[[CIRCLE_CX, CIRCLE_CY]], labels=[1])
            raise AssertionError("evicted session still resolvable")
        except SessionNotFoundError:
            pass
        # The two newest sessions still work.
        engine.predict(third, points=[[CIRCLE_CX, CIRCLE_CY]], labels=[1], multimask_output=False)
        engine.predict(second, points=[[CIRCLE_CX, CIRCLE_CY]], labels=[1], multimask_output=False)
        return "oldest evicted, newest 2 intact"

    check("LRU eviction (max 2 sessions)", t_lru)

    # -- 7. HTTP layer --------------------------------------------------------
    def t_http():
        return asyncio.run(_http_phase(engine))

    check("HTTP layer (health/set_image/predict/unload + VRAM)", t_http)

    # -- summary ---------------------------------------------------------------
    print("=" * 72)
    passed = sum(1 for _, ok, _, _ in RESULTS if ok)
    failed = len(RESULTS) - passed
    for name, ok, info, dt in RESULTS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  ({dt:.1f}s)  {info}")
    print(f"RESULT: {passed} passed, {failed} failed, {len(RESULTS)} total")
    return 1 if failed else 0


async def _http_phase(engine) -> str:
    """Spin up a real aiohttp server on loopback and exercise every endpoint."""
    from aiohttp import ClientSession, web

    app = web.Application()
    register_routes(app, engine)

    # Fresh session for the HTTP phase.
    png = make_scene_png()

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    notes = []
    try:
        async with ClientSession() as sess:
            # health
            async with sess.get(f"{base}/sam2_interactive/health") as r:
                assert r.status == 200, r.status
                health = await r.json()
                assert health["ok"] is True
            # set_image (raw body)
            async with sess.post(f"{base}/sam2_interactive/set_image", data=png) as r:
                assert r.status == 200, (r.status, await r.text())
                si = await r.json()
                assert si["width"] == W and si["height"] == H
            # set_image (JSON base64 + ?model=)
            async with sess.post(
                f"{base}/sam2_interactive/set_image?model=sam2.1_hiera_large-fp16.safetensors",
                json={"image_base64": base64.b64encode(png).decode()},
            ) as r:
                assert r.status == 200, (r.status, await r.text())
                si2 = await r.json()
            # predict
            async with sess.post(
                f"{base}/sam2_interactive/predict",
                json={"session_id": si["session_id"], "points": [[CIRCLE_CX, CIRCLE_CY]], "labels": [1]},
            ) as r:
                assert r.status == 200, (r.status, await r.text())
                pr = await r.json()
                assert len(pr["masks_png_b64"]) == 3
            # 404 unknown session
            async with sess.post(
                f"{base}/sam2_interactive/predict",
                json={"session_id": "ffffffff" * 8, "points": [[1, 1]], "labels": [1]},
            ) as r:
                assert r.status == 404, r.status
                err = await r.json()
                assert "error" in err
            # 400 empty prompt
            async with sess.post(
                f"{base}/sam2_interactive/predict",
                json={"session_id": si["session_id"], "points": [], "labels": []},
            ) as r:
                assert r.status == 400, r.status
            # 400 malformed image
            async with sess.post(f"{base}/sam2_interactive/set_image", data=b"nope") as r:
                assert r.status == 400, r.status
            notes.append(f"encode_ms={si['encode_ms']}")

            # VRAM before unload
            torch.cuda.synchronize()
            before = torch.cuda.memory_allocated() / 2**20
            # unload
            async with sess.post(f"{base}/sam2_interactive/unload") as r:
                assert r.status == 200, r.status
                body = await r.json()
                assert body == {"unloaded": True}, body
            torch.cuda.synchronize()
            after = torch.cuda.memory_allocated() / 2**20
            assert after < before, f"VRAM did not drop after unload: {before:.1f} -> {after:.1f} MiB"
            # health reflects unload
            async with sess.get(f"{base}/sam2_interactive/health") as r:
                health2 = await r.json()
                assert health2["loaded"] is False and health2["sessions"] == 0
            notes.append(f"VRAM {before:.0f}->{after:.0f} MiB after unload")
    finally:
        await runner.cleanup()
    return "; ".join(notes)


if __name__ == "__main__":
    sys.exit(main())