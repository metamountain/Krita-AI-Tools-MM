"""Self-contained BiRefNet / RMBG-2.0 background-removal alpha-matte engine.

Loads ONLY the weights and model code that already exist on disk under the
ComfyUI ``models/RMBG`` directory (zero downloads, zero installs). The model
architecture code is executed in memory from those files (with two small
source patches applied in memory only — the files on disk are never
modified), mirroring how ``comfyui-rmbg``'s ``AILab_BiRefNet`` /
``AILab_RMBG`` nodes load the same checkpoints.

Guarantees:

* At most ONE BiRefNet/RMBG model is on the GPU at a time; switching models
  releases the previous one first.
* Inference runs in FP16 under ``torch.inference_mode()`` on CUDA (FP32 on
  CPU fallback), returning true 8-bit soft-alpha mattes (PIL mode ``L``,
  values 0..255, never hard-binarized).
* An idle timer unloads the model after ``IDLE_UNLOAD_SECONDS`` (same pattern
  as ``engine.py``); ``unload()`` frees the model and runs ``gc.collect()``
  plus ``torch.cuda.empty_cache()``.
"""

from __future__ import annotations

import gc
import importlib.util
import io
import os
import sys
import threading
import time
import types
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import torch
from PIL import Image

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class RmbgError(Exception):
    """Base error for RMBG engine failures."""


class InvalidInputError(RmbgError):
    """Bad user input (malformed image, unknown model, bad crop box). HTTP 400."""


# ---------------------------------------------------------------------------
# Defaults and model registry
# ---------------------------------------------------------------------------

DEFAULT_MODELS_DIR = r"D:\ComfyUI_windows_portable\ComfyUI\models\RMBG"
CONFIG_FILENAME = "BiRefNet_config.py"
IDLE_UNLOAD_SECONDS = 180.0

# ImageNet normalization used by every BiRefNet / RMBG-2.0 checkpoint.
_NORM_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(1, 1, 3)
_NORM_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(1, 1, 3)


@dataclass(frozen=True)
class ModelSpec:
    """One locally available BiRefNet / RMBG checkpoint."""

    id: str
    label: str
    subdir: str  # directory under models/RMBG holding code + weights
    weights: str  # safetensors filename inside subdir
    code: str  # model architecture .py filename inside subdir
    process_res: int  # square resolution the model is fed at


# Order defines the default preference (birefnet_hr first).
MODEL_REGISTRY: Tuple[ModelSpec, ...] = (
    ModelSpec("birefnet_hr", "BiRefNet HR (2K)", "BiRefNet", "BiRefNet-HR.safetensors", "birefnet.py", 2048),
    ModelSpec("birefnet_matting", "BiRefNet Matting (Hair/Alpha)", "BiRefNet", "BiRefNet_lite-matting.safetensors", "birefnet_lite.py", 1024),
    ModelSpec("birefnet_dynamic", "BiRefNet Dynamic", "BiRefNet", "BiRefNet_dynamic.safetensors", "birefnet.py", 1024),
    ModelSpec("birefnet_general", "BiRefNet General", "BiRefNet", "BiRefNet-general.safetensors", "birefnet.py", 1024),
    ModelSpec("rmbg_2", "RMBG 2.0", "RMBG-2.0", "model.safetensors", "birefnet.py", 1024),
)


def _models_dir() -> str:
    """Resolve the RMBG model directory (ComfyUI folder_paths when available)."""
    try:
        import folder_paths  # type: ignore

        return os.path.join(folder_paths.models_dir, "RMBG")
    except Exception:
        return DEFAULT_MODELS_DIR


@dataclass
class MatteResult:
    """Outcome of one alpha-matte run."""

    png: bytes  # 8-bit grayscale (mode L) PNG, exact input (width, height)
    model_id: str
    elapsed_ms: float  # full run: decode + inference + encode
    inference_ms: float  # model forward only


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class RMBGEngine:
    """Lazy-loading, thread-safe BiRefNet / RMBG-2.0 alpha-matte engine."""

    def __init__(
        self,
        models_dir: Optional[str] = None,
        idle_timeout: float = IDLE_UNLOAD_SECONDS,
        device: Optional[str] = None,
    ) -> None:
        self._models_dir = models_dir or _models_dir()
        self._idle_timeout = float(idle_timeout)
        self._forced_device = device  # None = auto (cuda if available)

        self._lock = threading.RLock()
        self._model: Optional[torch.nn.Module] = None
        self._spec: Optional[ModelSpec] = None
        self._device: Optional[torch.device] = None
        self._sys_module_names: List[str] = []  # sys.modules entries to clean up
        self._idle_timer: Optional[threading.Timer] = None

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------

    def list_models(self) -> List[Dict[str, Any]]:
        """All registry entries with an ``available`` flag (files on disk)."""
        out: List[Dict[str, Any]] = []
        for spec in MODEL_REGISTRY:
            out.append(
                {
                    "id": spec.id,
                    "label": spec.label,
                    "available": self._spec_available(spec),
                }
            )
        return out

    def models_payload(self) -> Dict[str, Any]:
        """JSON payload for GET /rmbg/models.

        Only models whose weight (and code) files exist on disk are included;
        ``default`` is the first available model in registry order.
        """
        models = [m for m in self.list_models() if m["available"]]
        with self._lock:
            loaded = self._spec.id if self._spec is not None else None
        return {
            "models": models,
            "default": models[0]["id"] if models else None,
            "loaded_model": loaded,
        }

    def _spec_available(self, spec: ModelSpec) -> bool:
        base = os.path.join(self._models_dir, spec.subdir)
        return all(
            os.path.isfile(os.path.join(base, name))
            for name in (spec.weights, spec.code, CONFIG_FILENAME)
        )

    def _resolve_spec(self, model_id: Optional[str]) -> ModelSpec:
        """Map a model id (or None -> default) to an available ModelSpec."""
        available = [s for s in MODEL_REGISTRY if self._spec_available(s)]
        if not available:
            raise InvalidInputError(
                f"No BiRefNet/RMBG models found under {self._models_dir}"
            )
        if model_id is None:
            return available[0]
        for spec in available:
            if spec.id == model_id:
                return spec
        known = ", ".join(s.id for s in available)
        raise InvalidInputError(
            f"Unknown or unavailable model: {model_id!r} (available: {known})"
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run_matte(
        self,
        image_bytes: bytes,
        model: Optional[str] = None,
        box: Optional[Tuple[int, int, int, int]] = None,
    ) -> MatteResult:
        """Run background removal and return a soft-alpha PNG matte.

        ``box`` is an optional ``(x, y, w, h)`` crop: the model runs on the
        (clamped) cropped region and the matte is placed into a full-size
        black canvas at ``(x, y)``.
        """
        t_start = time.perf_counter()
        if not image_bytes:
            raise InvalidInputError("Empty image payload")
        try:
            img = Image.open(io.BytesIO(image_bytes))
            img = img.convert("RGB")
        except Exception as exc:  # UnidentifiedImageError, OSError, ...
            raise InvalidInputError(f"Could not decode image: {exc}") from exc
        width, height = img.size
        if width <= 0 or height <= 0:
            raise InvalidInputError("Image has zero size")

        # --- crop handling ------------------------------------------------
        region = img
        offset_x, offset_y = 0, 0
        if box is not None:
            if len(box) != 4:
                raise InvalidInputError("box must be a 4-tuple (x, y, w, h)")
            try:
                bx, by, bw, bh = (int(v) for v in box)
            except (TypeError, ValueError):
                raise InvalidInputError("box values must be integers") from None
            x0 = max(0, min(bx, width))
            y0 = max(0, min(by, height))
            x1 = max(0, min(bx + bw, width))
            y1 = max(0, min(by + bh, height))
            if x1 <= x0 or y1 <= y0:
                raise InvalidInputError("crop box does not intersect the image")
            region = img.crop((x0, y0, x1, y1))
            offset_x, offset_y = x0, y0

        spec = self._resolve_spec(model)

        # --- inference ----------------------------------------------------
        with self._lock:
            self._ensure_model(spec)
            assert self._model is not None and self._device is not None
            dtype = torch.float16 if self._device.type == "cuda" else torch.float32
            tensor = self._preprocess(region, spec.process_res, self._device, dtype)

            t_infer = time.perf_counter()
            with torch.inference_mode():
                output = self._model(tensor)
                if self._device.type == "cuda":
                    torch.cuda.synchronize()
            inference_ms = (time.perf_counter() - t_infer) * 1000.0

            matte = self._postprocess(output, region.size)
            self._reset_idle_timer()

        # --- place into full-size canvas and encode -----------------------
        canvas = np.zeros((height, width), dtype=np.uint8)
        canvas[offset_y : offset_y + matte.shape[0], offset_x : offset_x + matte.shape[1]] = matte

        buf = io.BytesIO()
        Image.fromarray(canvas, mode="L").save(buf, format="PNG")
        return MatteResult(
            png=buf.getvalue(),
            model_id=spec.id,
            elapsed_ms=(time.perf_counter() - t_start) * 1000.0,
            inference_ms=inference_ms,
        )

    def unload(self) -> Dict[str, Any]:
        """Free the loaded model and GPU memory."""
        with self._lock:
            self._cancel_idle_timer()
            self._release_model_locked()
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        try:
            import comfy.model_management as mm  # type: ignore

            mm.soft_empty_cache()
        except Exception:
            pass
        return {"unloaded": True}

    def status(self) -> Dict[str, Any]:
        with self._lock:
            loaded = self._model is not None
            model = self._spec.id if self._spec is not None else None
            device = str(self._device) if self._device is not None else None
        return {
            "ok": True,
            "loaded": loaded,
            "model": model,
            "device": device,
            "available_models": [m for m in self.list_models() if m["available"]],
        }

    # ------------------------------------------------------------------
    # Internals: model loading / release
    # ------------------------------------------------------------------

    def _ensure_model(self, spec: ModelSpec) -> None:
        """Load ``spec`` if it is not the currently loaded model (locked)."""
        if self._model is not None and self._spec is not None and self._spec.id == spec.id:
            return
        if self._model is not None:
            # VRAM safety: never hold two BiRefNet/RMBG models at once.
            self._release_model_locked()
        self._load_model_locked(spec)

    def _load_model_locked(self, spec: ModelSpec) -> None:
        code_path = os.path.join(self._models_dir, spec.subdir, spec.code)
        config_path = os.path.join(self._models_dir, spec.subdir, CONFIG_FILENAME)
        weights_path = os.path.join(self._models_dir, spec.subdir, spec.weights)
        for path in (code_path, config_path, weights_path):
            if not os.path.isfile(path):
                raise InvalidInputError(f"Missing model file: {path}")

        module, config_mod = self._import_model_code(spec, code_path, config_path)
        model_cls = getattr(module, "BiRefNet", None)
        if model_cls is None:
            raise RmbgError(f"{spec.code} does not define a BiRefNet class")
        config = config_mod.BiRefNetConfig(bb_pretrained=False)

        from safetensors.torch import load_file

        model = model_cls(config=config)
        state = load_file(weights_path)
        try:
            model.load_state_dict(state)
        finally:
            del state
        model.eval()
        torch.set_float32_matmul_precision("high")

        want_cuda = self._forced_device is None or self._forced_device == "cuda"
        device = (
            torch.device("cuda")
            if (want_cuda and torch.cuda.is_available())
            else torch.device("cpu")
        )
        if device.type == "cuda":
            try:
                model.half()
                model.to(device)
            except torch.cuda.OutOfMemoryError:
                # VRAM pressure: fall back to CPU in fp32.
                gc.collect()
                torch.cuda.empty_cache()
                model = model.float().to(torch.device("cpu"))
                device = torch.device("cpu")
        else:
            model = model.float()
            model.to(device)

        self._model = model
        self._spec = spec
        self._device = device

    def _import_model_code(self, spec: ModelSpec, code_path: str, config_path: str):
        """Exec the on-disk BiRefNet code in memory (files are never edited).

        Two in-memory patches are applied, matching comfyui-rmbg's loader:

        1. The RMBG-2.0 copy uses a relative import
           (``from .BiRefNet_config import ...``) which cannot resolve outside
           a package; it is rewritten to the absolute form.
        2. The Swin window-attention mask is cast to the attention dtype so
           fp16 runs never promote to fp32.
        """
        config_mod_name = f"_comfyui_sam2_rmbg_cfg_{spec.id}"
        config_spec = importlib.util.spec_from_file_location(config_mod_name, config_path)
        if config_spec is None or config_spec.loader is None:
            raise RmbgError(f"Cannot load BiRefNet config from {config_path}")
        config_module = importlib.util.module_from_spec(config_spec)
        sys.modules[config_mod_name] = config_module
        try:
            config_spec.loader.exec_module(config_module)
        except Exception:
            sys.modules.pop(config_mod_name, None)
            raise

        with open(code_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        src = src.replace(
            "from .BiRefNet_config import BiRefNetConfig",
            f"from {config_mod_name} import BiRefNetConfig",
        )
        src = src.replace(
            "from BiRefNet_config import BiRefNetConfig",
            f"from {config_mod_name} import BiRefNetConfig",
        )
        src = src.replace(
            "attn = attn.view(B_ // nW, nW, self.num_heads, N, N) + mask.unsqueeze(1).unsqueeze(0)",
            "attn = attn.view(B_ // nW, nW, self.num_heads, N, N) + mask.to(attn.dtype).unsqueeze(1).unsqueeze(0)",
        )

        module_name = f"_comfyui_sam2_rmbg_{spec.id}"
        module = types.ModuleType(module_name)
        module.__file__ = code_path
        sys.modules[module_name] = module
        try:
            exec(compile(src, code_path, "exec"), module.__dict__)
        except Exception:
            sys.modules.pop(module_name, None)
            sys.modules.pop(config_mod_name, None)
            raise
        self._sys_module_names = [config_mod_name, module_name]
        return module, config_module

    def _release_model_locked(self) -> None:
        self._model = None
        self._spec = None
        self._device = None
        for name in self._sys_module_names:
            sys.modules.pop(name, None)
        self._sys_module_names = []
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    # ------------------------------------------------------------------
    # Internals: preprocessing / postprocessing
    # ------------------------------------------------------------------

    def _preprocess(
        self, img: Image.Image, res: int, device: torch.device, dtype: torch.dtype
    ) -> torch.Tensor:
        rgb = img.resize((res, res), Image.BICUBIC)
        arr = np.asarray(rgb, dtype=np.float32) / 255.0
        arr = (arr - _NORM_MEAN) / _NORM_STD
        tensor = torch.from_numpy(arr).permute(2, 0, 1).unsqueeze(0)
        return tensor.to(device=device, dtype=dtype)

    def _postprocess(self, output: Any, target_size: Tuple[int, int]) -> np.ndarray:
        """Model output -> uint8 soft-alpha array of shape (h, w)."""
        if isinstance(output, (list, tuple)):
            output = output[-1]
        if not torch.is_tensor(output):
            raise RmbgError(f"Unexpected model output type: {type(output).__name__}")
        prob = output.float().sigmoid()
        # Drop batch/channel dims: expected (1, 1, H, W) -> (H, W).
        if prob.dim() == 4 and prob.shape[0] == 1 and prob.shape[1] == 1:
            prob = prob[0, 0]
        if prob.dim() != 2:
            raise RmbgError(f"Unexpected matte shape: {tuple(prob.shape)}")
        target_w, target_h = target_size
        if tuple(prob.shape) != (target_h, target_w):
            prob = torch.nn.functional.interpolate(
                prob.unsqueeze(0).unsqueeze(0),
                size=(target_h, target_w),
                mode="bilinear",
                align_corners=False,
            )[0, 0]
        alpha = prob.clamp(0.0, 1.0).detach().cpu().numpy()
        return np.round(alpha * 255.0).astype(np.uint8)

    # ------------------------------------------------------------------
    # Internals: idle auto-unload (same pattern as engine.py)
    # ------------------------------------------------------------------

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
            if self._model is not None:
                self._release_model_locked()
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                try:
                    import comfy.model_management as mm  # type: ignore

                    mm.soft_empty_cache()
                except Exception:
                    pass