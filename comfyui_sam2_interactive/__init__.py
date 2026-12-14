"""ComfyUI custom node entry point for the SAM2 interactive HTTP backend.

Registers the /sam2_interactive/* aiohttp routes at import time. No workflow
nodes are exposed (NODE_CLASS_MAPPINGS stays empty); the functionality is
reached over HTTP by the Krita plugin (Package 3).
"""

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}


def _register_routes() -> None:
    import sys

    # Only register inside a live ComfyUI process: the `server` module is
    # imported by ComfyUI's main.py before custom nodes load. Importing it
    # eagerly outside ComfyUI would pull the whole server stack (and fails on
    # standalone test runs), so skip registration when it is not present.
    if "server" not in sys.modules:
        return
    try:
        from server import PromptServer

        from .engine import SAM2InteractiveEngine
        from .routes import register_routes

        engine = SAM2InteractiveEngine()
        register_routes(PromptServer.instance.routes, engine)
        print("[comfyui_sam2_interactive] Registered /sam2_interactive/* routes")
    except Exception as exc:  # never break ComfyUI startup because of this pack
        print(f"[comfyui_sam2_interactive] Route registration skipped: {exc!r}")


_register_routes()