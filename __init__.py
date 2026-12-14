"""Root ComfyUI custom-node entry point for Krita AI Tools MM.

Allows installing this repository directly via ComfyUI-Manager ("Install via
Git URL") or ``git clone`` into ``ComfyUI/custom_nodes/``. Delegates cleanly to
``comfyui_sam2_interactive``, which registers the ``/sam2_interactive/*`` and
``/rmbg/*`` HTTP routes once.
"""

from .comfyui_sam2_interactive import (
    NODE_CLASS_MAPPINGS,
    NODE_DISPLAY_NAME_MAPPINGS,
)

__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS"]
