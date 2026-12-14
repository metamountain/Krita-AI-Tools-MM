"""aiohttp routes for the SAM2 interactive segmentation backend.

``register_routes(app_or_routes, engine)`` works with both an
``aiohttp.web.Application`` and ComfyUI's ``PromptServer.instance.routes``
(a ``web.RouteTableDef``), so the exact same endpoints can be unit-tested
with ``aiohttp.test_utils``.

All engine (GPU) calls are offloaded to the default thread pool executor and
serialized behind an ``asyncio.Lock`` so the event loop never blocks.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
from typing import Any, Optional

from aiohttp import web

from .engine import InvalidInputError, Sam2Error, SessionNotFoundError


def _json_error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


def _add_route(target: Any, method: str, path: str, handler) -> None:
    """Register one route on an Application, RouteTableDef or UrlDispatcher."""
    if isinstance(target, web.RouteTableDef):
        # PromptServer.instance.routes is a RouteTableDef.
        target.route(method, path)(handler)
    elif hasattr(target, "router") and hasattr(target.router, "add_route"):
        # aiohttp.web.Application
        target.router.add_route(method, path, handler)
    elif hasattr(target, "add_route"):
        target.add_route(method, path, handler)
    else:
        raise TypeError(f"Cannot register routes on {type(target).__name__}")


def register_routes(app_or_routes: Any, engine: Any) -> None:
    """Register /sam2_interactive/* routes on an Application or RouteTableDef."""
    lock: Optional[asyncio.Lock] = None  # created lazily on the running loop

    async def _run_gpu(fn, *args):
        nonlocal lock
        if lock is None:
            lock = asyncio.Lock()
        async with lock:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, fn, *args)

    async def health(request: web.Request) -> web.Response:
        try:
            return web.json_response(engine.status())
        except Exception as exc:
            return _json_error(str(exc), 500)

    async def set_image(request: web.Request) -> web.Response:
        model_name = request.query.get("model")
        content_type = (request.content_type or "").lower()
        try:
            if content_type.startswith("multipart/"):
                reader = await request.multipart()
                data = None
                while data is None:
                    field = await reader.next()
                    if field is None:
                        break
                    if field.name == "image":
                        data = await field.read(decompress=False)
                if data is None:
                    raise InvalidInputError("Multipart body must contain an 'image' field")
            elif content_type.startswith("application/json"):
                try:
                    body = await request.json()
                except (json.JSONDecodeError, ValueError) as exc:
                    raise InvalidInputError(f"Invalid JSON body: {exc}") from exc
                if not isinstance(body, dict):
                    raise InvalidInputError("JSON body must be an object")
                b64 = body.get("image_base64", body.get("image"))
                if not isinstance(b64, str) or not b64:
                    raise InvalidInputError("JSON body must contain 'image_base64' (str)")
                try:
                    data = base64.b64decode(b64, validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise InvalidInputError(f"Invalid base64 image payload: {exc}") from exc
                if not data:
                    raise InvalidInputError("Decoded image payload is empty")
            else:
                data = await request.read()
                if not data:
                    raise InvalidInputError("Empty request body")
        except InvalidInputError as exc:
            return _json_error(str(exc), 400)

        try:
            result = await _run_gpu(engine.set_image, data, model_name)
        except InvalidInputError as exc:
            return _json_error(str(exc), 400)
        except Exception as exc:
            return _json_error(str(exc), 500)
        return web.json_response(result)

    async def predict(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError) as exc:
            return _json_error(f"Invalid JSON body: {exc}", 400)
        if not isinstance(body, dict):
            return _json_error("JSON body must be an object", 400)

        session_id = body.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return _json_error("'session_id' (non-empty string) is required", 400)
        points = body.get("points", [])
        labels = body.get("labels", [])
        box = body.get("box", None)
        multimask_output = body.get("multimask_output", True)
        if not isinstance(multimask_output, bool):
            return _json_error("'multimask_output' must be a boolean", 400)

        try:
            result = await _run_gpu(
                engine.predict,
                session_id,
                points,
                labels,
                box,
                multimask_output,
            )
        except SessionNotFoundError as exc:
            return _json_error(str(exc), 404)
        except InvalidInputError as exc:
            return _json_error(str(exc), 400)
        except Exception as exc:
            return _json_error(str(exc), 500)
        return web.json_response(result)

    async def unload(request: web.Request) -> web.Response:
        try:
            result = await _run_gpu(engine.unload)
        except Exception as exc:
            return _json_error(str(exc), 500)
        return web.json_response(result)

    _add_route(app_or_routes, "GET", "/sam2_interactive/health", health)
    _add_route(app_or_routes, "POST", "/sam2_interactive/set_image", set_image)
    _add_route(app_or_routes, "POST", "/sam2_interactive/predict", predict)
    _add_route(app_or_routes, "POST", "/sam2_interactive/unload", unload)