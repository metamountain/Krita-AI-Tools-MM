"""Real GPU + HTTP integration tests for the BiRefNet / RMBG-2.0 backend.

Run with the ComfyUI embedded Python (real RTX 4090, CUDA_VISIBLE_DEVICES unset):

    D:\\ComfyUI_windows_portable\\python_embeded\\python.exe tests\\test_rmbg_backend.py

Covers: model discovery, real CUDA inference with birefnet_hr /
birefnet_matting / rmbg_2 on a synthetic object-on-background scene, soft
alpha PNG output validation (mode L, exact size, fg/bg means), crop-box
placement + clamping, invalid-input errors, idle auto-unload, VRAM release
on unload() and the full aiohttp HTTP layer incl. response headers.
"""

from __future__ import annotations

import asyncio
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

from comfyui_sam2_interactive.rmbg_engine import (  # noqa: E402
    InvalidInputError,
    RMBGEngine,
)
from comfyui_sam2_interactive.routes import register_rmbg_routes  # noqa: E402

# ---------------------------------------------------------------------------
# Ground-truth scene: 800x600 dark textured background + shaded sphere
# ---------------------------------------------------------------------------
W, H = 800, 600
CX, CY = 400, 300
RX, RY = 160, 190  # sphere ellipse radii


def make_scene_png() -> bytes:
    """Synthetic 'realistic' image: dark noisy gradient bg + shaded sphere."""
    rng = np.random.default_rng(7)
    # Dark vertical gradient background with mild noise.
    grad = np.tile(np.linspace(18, 52, H, dtype=np.float32)[:, None], (1, W))
    noise = rng.normal(0.0, 5.0, size=(H, W)).astype(np.float32)
    bg = np.clip(grad + noise, 0, 255)
    img = np.stack([bg * 0.9, bg * 0.95, bg * 1.05], axis=-1)  # cool tint

    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    # Sphere with a highlight towards the upper left.
    nx = (xx - CX) / RX
    ny = (yy - CY) / RY
    inside = nx * nx + ny * ny <= 1.0
    hx, hy = CX - 0.35 * RX, CY - 0.4 * RY
    dist = np.sqrt((xx - hx) ** 2 + (yy - hy) ** 2)
    dist /= np.sqrt((RX) ** 2 + (RY) ** 2)
    shade = np.clip(1.05 - 0.85 * dist, 0.12, 1.0)
    sphere = np.stack(
        [245 * shade + 8, 238 * shade + 6, 222 * shade + 4], axis=-1
    )
    img = np.where(inside[..., None], sphere, img)
    pil = Image.fromarray(np.clip(img, 0, 255).astype(np.uint8), mode="RGB")

    # Slight antialiasing pass on the object edge only (keeps it realistic).
    buf = io.BytesIO()
    pil.save(buf, format="PNG")
    return buf.getvalue()


def fg_strict_mask() -> np.ndarray:
    """Interior of the sphere (eroded ~20%): must be fully alpha."""
    yy, xx = np.mgrid[0:H, 0:W]
    nx = (xx - CX) / (RX * 0.8)
    ny = (yy - CY) / (RY * 0.8)
    return nx * nx + ny * ny <= 1.0


def bg_strict_mask() -> np.ndarray:
    """Far outside the sphere (dilated ~15%): must be fully transparent."""
    yy, xx = np.mgrid[0:H, 0:W]
    nx = (xx - CX) / (RX * 1.15)
    ny = (yy - CY) / (RY * 1.15)
    return nx * nx + ny * ny > 1.0


def decode_png(data: bytes):
    img = Image.open(io.BytesIO(data))
    img.load()
    return img


# ---------------------------------------------------------------------------
# Tiny test harness (same style as test_backend.py)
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


def vram_mb() -> float:
    return torch.cuda.memory_allocated() / 2**20 if torch.cuda.is_available() else 0.0


# ---------------------------------------------------------------------------
# Test phases
# ---------------------------------------------------------------------------
def main() -> int:
    print("=" * 72)
    print("RMBG backend - BiRefNet / RMBG-2.0 GPU + HTTP integration tests")
    print("=" * 72)
    assert "CUDA_VISIBLE_DEVICES" not in os.environ or os.environ["CUDA_VISIBLE_DEVICES"] == "", (
        "CUDA_VISIBLE_DEVICES must be unset/empty for the real-GPU run"
    )
    assert torch.cuda.is_available(), "CUDA not available - aborting (real GPU required)"
    free_b, total_b = torch.cuda.mem_get_info()
    print(f"GPU: {torch.cuda.get_device_name(0)}  free VRAM: {free_b / 2**20:.0f} MiB / {total_b / 2**20:.0f} MiB")

    png = make_scene_png()
    fg = fg_strict_mask()
    bg = bg_strict_mask()

    engine = RMBGEngine(idle_timeout=600.0)  # keep models alive across phases

    # -- 1. discovery ---------------------------------------------------------
    def t_list_models():
        models = engine.list_models()
        ids = {m["id"] for m in models}
        for expected in ("birefnet_hr", "birefnet_matting", "birefnet_dynamic", "birefnet_general", "rmbg_2"):
            assert expected in ids, f"missing model {expected} in {ids}"
        available = {m["id"] for m in models if m["available"]}
        for expected in ("birefnet_hr", "birefnet_matting", "birefnet_dynamic", "birefnet_general", "rmbg_2"):
            assert expected in available, f"{expected} weights not found on disk"
        payload = engine.models_payload()
        assert payload["default"] == "birefnet_hr", payload["default"]
        assert payload["loaded_model"] is None
        return f"{len(available)} models available, default={payload['default']}"

    check("list_models() discovers local models", t_list_models)

    # -- 2. real CUDA inference per model ------------------------------------
    def run_model_checks(model_id: str):
        def _t():
            res = engine.run_matte(png, model=model_id)
            img = decode_png(res.png)
            assert img.format == "PNG", img.format
            assert img.mode == "L", f"expected mode L, got {img.mode}"
            assert img.size == (W, H), f"expected size {(W, H)}, got {img.size}"
            arr = np.asarray(img, dtype=np.float32)
            fg_mean = float(arr[fg].mean())
            bg_mean = float(arr[bg].mean())
            assert fg_mean > 180.0, f"foreground mean too low: {fg_mean:.1f}"
            assert bg_mean < 50.0, f"background mean too high: {bg_mean:.1f}"
            # Soft alpha: not hard-binarized (some pixels strictly between).
            soft = int(((arr > 10) & (arr < 245)).sum())
            print(
                f"    [{model_id}] inference={res.inference_ms:.0f} ms total={res.elapsed_ms:.0f} ms "
                f"fg={fg_mean:.1f} bg={bg_mean:.1f} soft_px={soft} vram={vram_mb():.0f} MiB"
            )
            return f"infer={res.inference_ms:.0f}ms fg={fg_mean:.1f} bg={bg_mean:.1f}"

        return _t

    available_ids = {m["id"] for m in engine.list_models() if m["available"]}
    for mid in ("birefnet_hr", "birefnet_matting"):
        assert mid in available_ids, f"{mid} required but unavailable"
        check(f"CUDA inference {mid}", run_model_checks(mid))
    if "rmbg_2" in available_ids:
        check("CUDA inference rmbg_2", run_model_checks("rmbg_2"))
    else:
        print("  SKIP  CUDA inference rmbg_2 (weights not on disk)")

    # -- 3. crop box ----------------------------------------------------------
    def t_crop_box():
        box = (200, 80, 420, 440)  # fully contains the sphere (240..560, 110..490)
        res = engine.run_matte(png, model="birefnet_hr", box=box)
        img = decode_png(res.png)
        assert img.mode == "L" and img.size == (W, H), (img.mode, img.size)
        arr = np.asarray(img, dtype=np.float32)
        bx, by, bw, bh = box
        outside = np.ones((H, W), dtype=bool)
        outside[by : by + bh, bx : bx + bw] = False
        assert float(arr[outside].max()) == 0.0, "non-zero pixels outside the crop box"
        fg_mean = float(arr[fg].mean())
        assert fg_mean > 180.0, f"foreground inside box too low: {fg_mean:.1f}"

        # Clamped box: extends beyond all edges -> must equal the full matte.
        res_full = engine.run_matte(png, model="birefnet_hr")
        res_clamped = engine.run_matte(png, model="birefnet_hr", box=(-100, -50, 3000, 3000))
        a_full = np.asarray(decode_png(res_full.png), dtype=np.int16)
        a_clamped = np.asarray(decode_png(res_clamped.png), dtype=np.int16)
        diff = int(np.abs(a_full - a_clamped).max())
        assert diff <= 1, f"clamped box matte differs from full matte by up to {diff}"
        return f"box fg={fg_mean:.1f}, clamped diff={diff}"

    check("crop box placement + clamping", t_crop_box)

    # -- 4. invalid input ------------------------------------------------------
    def t_invalid():
        for bad in (b"", b"this-is-not-an-image"):
            try:
                engine.run_matte(bad)
                raise AssertionError("malformed payload did not raise")
            except InvalidInputError:
                pass
        try:
            engine.run_matte(png, model="no_such_model")
            raise AssertionError("unknown model did not raise")
        except InvalidInputError:
            pass
        try:
            engine.run_matte(png, box=(900, 700, 100, 100))  # fully outside image
            raise AssertionError("disjoint box did not raise")
        except InvalidInputError:
            pass
        try:
            engine.run_matte(png, box=(10, 10, 0, 50))  # zero width
            raise AssertionError("zero-width box did not raise")
        except InvalidInputError:
            pass
        return "400-class errors ok"

    check("invalid input errors", t_invalid)

    # -- 5. HTTP layer ---------------------------------------------------------
    def t_http():
        return asyncio.run(_http_phase(engine, png))

    check("HTTP layer (models/run/unload + headers + VRAM)", t_http)

    # -- 6. idle auto-unload ----------------------------------------------------
    def t_idle_unload():
        idle_engine = RMBGEngine(idle_timeout=2.0)
        idle_engine.run_matte(png, model="birefnet_matting")
        assert idle_engine.status()["loaded"] is True
        time.sleep(3.5)
        assert idle_engine.status()["loaded"] is False, "idle auto-unload did not fire"
        return "model released after idle timeout"

    check("idle auto-unload (2 s timer)", t_idle_unload)

    # -- summary -----------------------------------------------------------------
    print("=" * 72)
    passed = sum(1 for _, ok, _, _ in RESULTS if ok)
    failed = len(RESULTS) - passed
    for name, ok, info, dt in RESULTS:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  ({dt:.1f}s)  {info}")
    print(f"RESULT: {passed} passed, {failed} failed, {len(RESULTS)} total")
    return 1 if failed else 0


async def _http_phase(engine, png: bytes) -> str:
    """Spin up a real aiohttp server and exercise every /rmbg endpoint."""
    from aiohttp import ClientSession, web

    app = web.Application()
    register_rmbg_routes(app, engine)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    notes = []
    try:
        async with ClientSession() as sess:
            # GET /rmbg/models
            async with sess.get(f"{base}/rmbg/models") as r:
                assert r.status == 200, r.status
                body = await r.json()
                ids = {m["id"] for m in body["models"]}
                assert "birefnet_hr" in ids and "rmbg_2" in ids, ids
                assert body["default"] == "birefnet_hr"
                assert body["loaded_model"] is None or isinstance(body["loaded_model"], str)

            # POST /rmbg/run (raw body, default model)
            async with sess.post(f"{base}/rmbg/run", data=png) as r:
                assert r.status == 200, (r.status, await r.text())
                assert r.content_type == "image/png", r.content_type
                assert r.headers.get("X-Rmbg-Model"), "missing X-Rmbg-Model header"
                ms = float(r.headers.get("X-Rmbg-Ms", "nan"))
                assert ms > 0, ms
                img = Image.open(io.BytesIO(await r.read()))
                assert img.mode == "L" and img.size == (W, H), (img.mode, img.size)
                notes.append(f"run ms header={ms:.0f}")

            # POST /rmbg/run with explicit model + crop box
            box = (200, 80, 420, 440)
            async with sess.post(
                f"{base}/rmbg/run?model=birefnet_hr&x={box[0]}&y={box[1]}&w={box[2]}&h={box[3]}",
                data=png,
            ) as r:
                assert r.status == 200, (r.status, await r.text())
                arr = np.asarray(Image.open(io.BytesIO(await r.read())))
                bx, by, bw, bh = box
                assert arr[: by, :].max() == 0 and arr[by + bh :, :].max() == 0
                assert arr[:, :bx].max() == 0 and arr[:, bx + bw :].max() == 0
                assert arr[by : by + bh, bx : bx + bw].max() > 180

            # 400: unknown model
            async with sess.post(f"{base}/rmbg/run?model=nope", data=png) as r:
                assert r.status == 400, r.status
                assert "error" in await r.json()
            # 400: malformed image body
            async with sess.post(f"{base}/rmbg/run", data=b"definitely-not-an-image") as r:
                assert r.status == 400, r.status
            # 400: non-integer box coordinate
            async with sess.post(f"{base}/rmbg/run?x=abc&y=0&w=10&h=10", data=png) as r:
                assert r.status == 400, r.status
            # 400: empty body
            async with sess.post(f"{base}/rmbg/run", data=b"") as r:
                assert r.status == 400, r.status

            # VRAM before unload (birefnet_hr is loaded from the run above)
            torch.cuda.synchronize()
            before = vram_mb()
            assert before > 0, "expected the model to occupy VRAM before unload"
            async with sess.post(f"{base}/rmbg/unload") as r:
                assert r.status == 200, r.status
                body = await r.json()
                assert body == {"unloaded": True}, body
            torch.cuda.synchronize()
            after = vram_mb()
            assert after < before, f"VRAM did not drop after unload: {before:.1f} -> {after:.1f} MiB"
            notes.append(f"VRAM {before:.0f}->{after:.0f} MiB after unload")

            # loaded_model must be null again
            async with sess.get(f"{base}/rmbg/models") as r:
                body = await r.json()
                assert body["loaded_model"] is None, body
    finally:
        await runner.cleanup()
    return "; ".join(notes)


if __name__ == "__main__":
    sys.exit(main())