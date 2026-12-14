"""Self-contained SAM 2.1 interactive segmentation engine.

Works both inside ComfyUI (custom node) and standalone (tests) without
requiring PromptServer or folder_paths. GPU calls are serialized with a
threading lock; image sessions are cached in an LRU (max 2) and an idle
timer unloads the model from VRAM after a configurable timeout.
"""

from __future__ import annotations

import base64
import contextlib
import gc
import io
import os
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import numpy as np
import torch
from PIL import Image, UnidentifiedImageError

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class Sam2Error(Exception):
    """Base error for engine failures."""


class InvalidInputError(Sam2Error):
    """Bad user input (malformed image, missing prompts, ...). HTTP 400."""


class SessionNotFoundError(Sam2Error):
    """Unknown or evicted session id. HTTP 404."""


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

DEFAULT_MODELS_DIR = r"D:\ComfyUI_windows_portable\ComfyUI\models\sam2"
DEFAULT_MODEL = "sam2.1_hiera_large-fp16.safetensors"
MAX_SESSIONS = 2
IDLE_UNLOAD_SECONDS = 180.0


@contextlib.contextmanager
def _tolerant_jit_script():
    """Allow ``torch.jit.script`` failures to fall back to the eager module.

    The installed sam2 package scripts its transforms unconditionally, but on
    this embedded Python the stdlib ``enum`` lives inside python313.zip, so
    torch.jit's annotation resolution raises OSError("could not get source
    code"). comfyui-grounding's vendored sam2 copy works around exactly this
    with a try/except fallback; we mirror that behaviour here.
    """
    original = torch.jit.script

    def safe_script(obj, *args, **kwargs):
        try:
            return original(obj, *args, **kwargs)
        except Exception:
            return obj

    torch.jit.script = safe_script
    try:
        yield
    finally:
        torch.jit.script = original


def _models_dir() -> str:
    """Resolve the SAM2 model directory (ComfyUI folder_paths when available)."""
    try:
        import folder_paths  # type: ignore

        return os.path.join(folder_paths.models_dir, "sam2")
    except Exception:
        return DEFAULT_MODELS_DIR


def _config_for_model(filename: str) -> str:
    """Map a checkpoint filename to the sam2 hydra config file name."""
    name = filename.lower()
    version = "sam2.1" if "2.1" in name else "sam2"
    if "base_plus" in name or "b+" in name:
        size = "b+"
    elif "large" in name:
        size = "l"
    elif "small" in name:
        size = "s"
    elif "tiny" in name:
        size = "t"
    else:
        raise InvalidInputError(f"Cannot infer SAM2 size from model name: {filename}")
    # Canonical names: configs/sam2.1/sam2.1_hiera_l.yaml, configs/sam2/sam2_hiera_l.yaml
    if version == "sam2.1":
        return "configs/sam2.1/sam2.1_hiera_" + size + ".yaml"
    return "configs/sam2/sam2_hiera_" + size + ".yaml"


@dataclass
class _Session:
    session_id: str
    model_name: str
    width: int
    height: int
    features: Dict[str, Any]
    orig_hw: List[Any]
    created: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)


def _to_uint8_array(masks) -> np.ndarray:
    """Normalize SAM2 mask output (torch tensor or numpy) to a uint8 array."""
    if torch.is_tensor(masks):
        masks = masks.detach().cpu().numpy()
    return np.ascontiguousarray(np.asarray(masks).astype(np.uint8))


class SAM2InteractiveEngine:
    """Lazy-loading, thread-safe SAM2 interactive segmentation engine."""

    def __init__(
        self,
        models_dir: Optional[str] = None,
        default_model: Optional[str] = None,
        max_sessions: int = MAX_SESSIONS,
        idle_timeout: float = IDLE_UNLOAD_SECONDS,
        autocast_dtype: torch.dtype = torch.bfloat16,
        device: Optional[str] = None,
    ) -> None:
        self._models_dir = models_dir or _models_dir()
        self._default_model = default_model or DEFAULT_MODEL
        self._max_sessions = max(1, int(max_sessions))
        self._idle_timeout = float(idle_timeout)
        self._autocast_dtype = autocast_dtype
        self._forced_device = device  # None = auto (cuda if available)

        self._lock = threading.RLock()
        self._predictor = None  # sam2.sam2_image_predictor.SAM2ImagePredictor
        self._model_name: Optional[str] = None
        self._model_path: Optional[str] = None
        self._device: Optional[torch.device] = None
        self._dtype: Optional[torch.dtype] = None
        self._sessions: "OrderedDict[str, _Session]" = OrderedDict()
        self._idle_timer: Optional[threading.Timer] = None
        self._unloaded_event = threading.Event()
        self._unloaded_event.set()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def available_models(self) -> List[str]:
        """List candidate SAM2 checkpoints in the model directory."""
        try:
            entries = sorted(os.listdir(self._models_dir))
        except OSError:
            return []
        out = []
        for name in entries:
            low = name.lower()
            if low.startswith("sam2") and (low.endswith(".safetensors") or low.endswith(".pt")):
                out.append(name)
        return out

    def set_image(self, image_bytes: bytes, model_name: Optional[str] = None) -> Dict[str, Any]:
        """Decode an image, encode it with SAM2 and open an interactive session."""
        if not image_bytes:
            raise InvalidInputError("Empty image payload")
        try:
            img = Image.open(io.BytesIO(image_bytes))
            img = img.convert("RGB")
        except Exception as exc:  # UnidentifiedImageError, OSError, ...
            raise InvalidInputError(f"Could not decode image: {exc}") from exc
        rgb = np.asarray(img, dtype=np.uint8)
        height, width = rgb.shape[:2]

        with self._lock:
            name = model_name or self._default_model
            self._ensure_model(name)
            predictor = self._predictor
            assert predictor is not None
            t0 = time.perf_counter()
            with torch.inference_mode():
                if self._device is not None and self._device.type == "cuda":
                    with torch.autocast("cuda", dtype=self._autocast_dtype):
                        predictor.set_image(rgb)
                else:
                    predictor.set_image(rgb)
            encode_ms = (time.perf_counter() - t0) * 1000.0

            session_id = uuid.uuid4().hex
            session = _Session(
                session_id=session_id,
                model_name=name,
                width=width,
                height=height,
                features=predictor._features,
                orig_hw=predictor._orig_hw,
            )
            self._sessions[session_id] = session
            self._evict_lru()
            self._reset_idle_timer()
            self._unloaded_event.clear()
            device_str = str(self._device)

        return {
            "session_id": session_id,
            "width": width,
            "height": height,
            "model": name,
            "device": device_str,
            "encode_ms": round(encode_ms, 2),
        }

    def predict(
        self,
        session_id: str,
        points: Optional[List[List[float]]] = None,
        labels: Optional[List[int]] = None,
        box: Optional[List[float]] = None,
        multimask_output: bool = True,
    ) -> Dict[str, Any]:
        """Run a prompt (points and/or box) against a cached image session."""
        points = points or []
        labels = labels or []

        # --- validation -------------------------------------------------
        if not isinstance(points, (list, tuple)) or not isinstance(labels, (list, tuple)):
            raise InvalidInputError("points and labels must be lists")
        if len(points) != len(labels):
            raise InvalidInputError(
                f"points/labels length mismatch: {len(points)} points vs {len(labels)} labels"
            )
        norm_points: List[List[float]] = []
        for i, p in enumerate(points):
            if not isinstance(p, (list, tuple)) or len(p) != 2:
                raise InvalidInputError(f"point {i} must be [x, y]")
            try:
                x, y = float(p[0]), float(p[1])
            except (TypeError, ValueError):
                raise InvalidInputError(f"point {i} must contain finite numbers") from None
            if not (np.isfinite(x) and np.isfinite(y)):
                raise InvalidInputError(f"point {i} must contain finite numbers")
            norm_points.append([x, y])
        norm_labels: List[int] = []
        for i, lab in enumerate(labels):
            try:
                li = int(lab)
            except (TypeError, ValueError):
                raise InvalidInputError(f"label {i} must be an integer (0 or 1)") from None
            if li not in (0, 1):
                raise InvalidInputError(f"label {i} must be 0 (negative) or 1 (positive), got {li}")
            norm_labels.append(li)

        norm_box: Optional[List[float]] = None
        if box is not None:
            if not isinstance(box, (list, tuple)) or len(box) != 4:
                raise InvalidInputError("box must be a list of 4 floats [x0, y0, x1, y1]")
            try:
                norm_box = [float(v) for v in box]
            except (TypeError, ValueError):
                raise InvalidInputError("box must contain finite numbers") from None
            if not all(np.isfinite(v) for v in norm_box):
                raise InvalidInputError("box must contain finite numbers")

        if not norm_points and norm_box is None:
            raise InvalidInputError("Provide at least one point or a valid 4-float box")

        if not isinstance(multimask_output, bool):
            raise InvalidInputError("multimask_output must be a boolean")

        # --- session lookup + inference --------------------------------
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise SessionNotFoundError(f"Unknown or expired session_id: {session_id}")
            if self._predictor is None or self._model_name != session.model_name:
                # Model was unloaded/reloaded underneath; features are stale.
                raise SessionNotFoundError(
                    "Session predates the currently loaded model; call set_image again"
                )
            predictor = self._predictor
            predictor._features = session.features
            predictor._orig_hw = session.orig_hw
            predictor._is_image_set = True

            t0 = time.perf_counter()
            point_coords = np.array(norm_points, dtype=np.float32) if norm_points else None
            point_labels = np.array(norm_labels, dtype=np.int32) if norm_labels else None
            box_arr = np.array(norm_box, dtype=np.float32) if norm_box is not None else None
            with torch.inference_mode():
                if self._device is not None and self._device.type == "cuda":
                    with torch.autocast("cuda", dtype=self._autocast_dtype):
                        masks, scores, _ = predictor.predict(
                            point_coords=point_coords,
                            point_labels=point_labels,
                            box=box_arr,
                            multimask_output=multimask_output,
                        )
                else:
                    masks, scores, _ = predictor.predict(
                        point_coords=point_coords,
                        point_labels=point_labels,
                        box=box_arr,
                        multimask_output=multimask_output,
                    )
            predict_ms = (time.perf_counter() - t0) * 1000.0

            session.last_used = time.time()
            self._sessions.move_to_end(session_id)
            self._reset_idle_timer()

        masks_np = _to_uint8_array(masks)
        scores_list = [float(s) for s in np.asarray(scores).reshape(-1).tolist()]
        masks_png = [self._mask_to_png_b64(masks_np[i]) for i in range(masks_np.shape[0])]
        best_index = int(np.argmax(scores_list)) if scores_list else 0

        return {
            "session_id": session_id,
            "width": session.width,
            "height": session.height,
            "best_index": best_index,
            "scores": scores_list,
            "masks_png_b64": masks_png,
            "predict_ms": round(predict_ms, 2),
        }

    def unload(self) -> Dict[str, Any]:
        """Free all sessions, the model and VRAM."""
        with self._lock:
            self._cancel_idle_timer()
            self._sessions.clear()
            self._predictor = None
            self._model_name = None
            self._model_path = None
            self._device = None
            self._dtype = None
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        try:
            import comfy.model_management as mm  # type: ignore

            mm.soft_empty_cache()
        except Exception:
            pass
        self._unloaded_event.set()
        return {"unloaded": True}

    def status(self) -> Dict[str, Any]:
        with self._lock:
            loaded = self._predictor is not None
            device = str(self._device) if self._device is not None else None
            sessions = len(self._sessions)
            model = self._model_name
        vram_mb = 0.0
        if torch.cuda.is_available():
            vram_mb = round(torch.cuda.memory_allocated() / (1024 * 1024), 2)
        return {
            "ok": True,
            "loaded": loaded,
            "model": model,
            "available_models": self.available_models(),
            "sessions": sessions,
            "device": device,
            "vram_allocated_mb": vram_mb,
        }

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _ensure_model(self, model_name: str) -> None:
        """Lazily load the requested checkpoint (must be called under lock)."""
        if self._predictor is not None and self._model_name == model_name:
            return
        # Release a previously loaded model of a different name first.
        if self._predictor is not None:
            self._release_model_locked()

        if not model_name or os.path.basename(model_name) != model_name:
            raise InvalidInputError(f"Invalid model name: {model_name}")
        path = os.path.join(self._models_dir, model_name)
        if not os.path.isfile(path):
            raise InvalidInputError(f"Model not found: {model_name}")

        from sam2.build_sam import build_sam2
        from sam2.sam2_image_predictor import SAM2ImagePredictor

        config_file = _config_for_model(model_name)
        want_cuda = self._forced_device is None or self._forced_device == "cuda"
        device = torch.device("cuda") if (want_cuda and torch.cuda.is_available()) else torch.device("cpu")
        dtype = torch.float16 if model_name.lower().endswith("-fp16.safetensors") else torch.float32

        try:
            # Build the architecture on CPU first (ckpt_path=None skips torch.load,
            # which cannot read safetensors), then inject weights ourselves.
            model = build_sam2(config_file, ckpt_path=None, device="cpu")
            model = model.to(dtype)
            sd = self._load_state_dict(path)
            model.load_state_dict(sd)
            del sd
            model = model.to(device)
            model.eval()
            with _tolerant_jit_script():
                predictor = SAM2ImagePredictor(model)
        except torch.cuda.OutOfMemoryError:
            # VRAM pressure: fall back to CPU in fp32.
            gc.collect()
            torch.cuda.empty_cache()
            model = build_sam2(config_file, ckpt_path=None, device="cpu")
            sd = self._load_state_dict(path)
            model.load_state_dict(sd)
            del sd
            model = model.to("cpu").eval()
            with _tolerant_jit_script():
                predictor = SAM2ImagePredictor(model)
            device = torch.device("cpu")
            dtype = torch.float32

        self._predictor = predictor
        self._model_name = model_name
        self._model_path = path
        self._device = device
        self._dtype = dtype
        self._sessions.clear()

    @staticmethod
    def _load_state_dict(path: str) -> Dict[str, torch.Tensor]:
        low = path.lower()
        if low.endswith(".safetensors"):
            from safetensors.torch import load_file

            return load_file(path, device="cpu")
        obj = torch.load(path, map_location="cpu", weights_only=True)
        if isinstance(obj, dict) and "model" in obj:
            return obj["model"]
        return obj

    def _release_model_locked(self) -> None:
        self._predictor = None
        self._model_name = None
        self._model_path = None
        self._device = None
        self._dtype = None
        self._sessions.clear()
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    def _evict_lru(self) -> None:
        while len(self._sessions) > self._max_sessions:
            self._sessions.popitem(last=False)

    def _reset_idle_timer(self) -> None:
        self._cancel_idle_timer()
        if self._idle_timeout <= 0:
            return
        timer = threading.Timer(self._idle_timeout, self._idle_unload)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _cancel_idle_timer(self) -> None:
        timer = self._idle_timer
        self._idle_timer = None
        if timer is not None:
            timer.cancel()

    def _idle_unload(self) -> None:
        with self._lock:
            if self._predictor is not None:
                self._release_model_locked()
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                try:
                    import comfy.model_management as mm  # type: ignore

                    mm.soft_empty_cache()
                except Exception:
                    pass
        self._unloaded_event.set()

    @staticmethod
    def _mask_to_png_b64(mask: np.ndarray) -> str:
        """Encode a binary HxW mask as base64 PNG (0/255 uint8, lossless)."""
        arr = (np.asarray(mask) > 0).astype(np.uint8) * 255
        buf = io.BytesIO()
        Image.fromarray(arr, mode="L").save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode("ascii")