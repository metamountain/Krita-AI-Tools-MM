"""Pure-stdlib HTTP client for the comfyui_sam2_interactive backend.

Uses only the Python standard library (urllib), so it is safe to import
inside Krita's embedded Python where numpy/PIL/requests are not available.
"""

from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request

FALLBACK_BASE_URL = "http://192.168.188.114:8188"

SETTINGS_PATH = os.path.join(
    os.environ.get("APPDATA", os.path.expanduser("~")),
    "krita",
    "ai_diffusion",
    "settings.json",
)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class Sam2Error(Exception):
    """Base class for all SAM2 client errors."""


class Sam2ConnectionError(Sam2Error):
    """The ComfyUI server is unreachable, refused the connection or timed out."""


class Sam2RouteMissingError(Sam2Error):
    """The /sam2_interactive/* routes are not registered (404 on health/set_image).

    ComfyUI must be restarted so that the comfyui_sam2_interactive custom node
    registers its routes.
    """


class Sam2SessionExpiredError(Sam2Error):
    """The server rejected the session id (404 on predict): re-encode the image."""


class Sam2ApiError(Sam2Error):
    """The server answered with 4xx/5xx and an error payload."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message


# ---------------------------------------------------------------------------
# Settings helper
# ---------------------------------------------------------------------------


def read_ai_diffusion_server_url(settings_path: str | None = None) -> str | None:
    """Read ``server_url`` from the AI Diffusion Plugin settings, if present."""
    path = settings_path if settings_path is not None else SETTINGS_PATH
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    url = data.get("server_url")
    if isinstance(url, str) and url.strip():
        return url.strip()
    return None


def default_server_url() -> str:
    """ComfyUI URL from the AI Diffusion settings, else the known fallback."""
    url = read_ai_diffusion_server_url() or FALLBACK_BASE_URL
    return url.rstrip("/")


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class Sam2Client:
    """Thin synchronous client for the /sam2_interactive/* endpoints."""

    def __init__(self, base_url: str, timeout: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)

    # -- public API ---------------------------------------------------------

    def health(self) -> dict:
        return self._call("GET", "/sam2_interactive/health", not_found=Sam2RouteMissingError)

    def set_image(self, png_bytes: bytes, model: str | None = None) -> dict:
        path = "/sam2_interactive/set_image"
        if model:
            path += "?" + urllib.parse.urlencode({"model": model})
        return self._call(
            "POST",
            path,
            data=png_bytes,
            content_type="image/png",
            not_found=Sam2RouteMissingError,
        )

    def predict(
        self,
        session_id: str,
        points: list,
        labels: list,
        box: list | None = None,
        multimask_output: bool = True,
    ) -> dict:
        body = {
            "session_id": session_id,
            "points": points,
            "labels": labels,
            "multimask_output": multimask_output,
        }
        if box is not None:
            body["box"] = box
        return self._call(
            "POST",
            "/sam2_interactive/predict",
            data=json.dumps(body).encode("utf-8"),
            content_type="application/json",
            not_found=Sam2SessionExpiredError,
        )

    def unload(self) -> dict:
        return self._call("POST", "/sam2_interactive/unload")

    # -- internals ----------------------------------------------------------

    def _call(
        self,
        method: str,
        path: str,
        data: bytes | None = None,
        content_type: str | None = None,
        not_found: type[Sam2Error] | None = None,
    ) -> dict:
        url = self.base_url + path
        request = urllib.request.Request(url, data=data, method=method)
        if content_type:
            request.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise self._http_error(exc, not_found) from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise Sam2ConnectionError(f"Cannot reach {url}: {reason}") from None
        try:
            result = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, ValueError) as exc:
            raise Sam2ApiError(-1, f"Invalid JSON response: {exc}") from None
        if not isinstance(result, dict):
            raise Sam2ApiError(-1, "Response is not a JSON object")
        return result

    @staticmethod
    def _http_error(exc: urllib.error.HTTPError, not_found: type[Sam2Error] | None) -> Sam2Error:
        try:
            payload = json.loads(exc.read().decode("utf-8", errors="replace"))
            message = payload.get("error", str(payload)) if isinstance(payload, dict) else str(payload)
        except (ValueError, UnicodeDecodeError):
            message = exc.reason or f"HTTP {exc.code}"
        message = str(message)
        if exc.code == 404 and not_found is not None:
            if not_found is Sam2SessionExpiredError:
                return Sam2SessionExpiredError(f"Session expired or unknown: {message}")
            return not_found(
                "The /sam2_interactive routes are missing on the server. "
                "Restart ComfyUI so that comfyui_sam2_interactive is loaded."
            )
        return Sam2ApiError(exc.code, message)