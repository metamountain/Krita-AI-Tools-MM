# Krita SamSelect MM

Interactive **SAM 2.1 Large** object selection plugin for **Krita 6** (PyQt6), powered by your existing **ComfyUI** server as the inference backend.

- **Zero ML dependencies inside Krita:** the Krita plugin uses only the Python standard library + Krita's built-in PyQt6 (no `torch`, `numpy`, `PIL`, or C++ rebuilds across Krita 6.x updates).
- **Fast cached inference inside ComfyUI:** a tiny ComfyUI custom-node extension (`comfyui_sam2_interactive`) exposes `/sam2_interactive/*` routes using ComfyUI's own PyTorch/CUDA stack, caching the SAM 2.1 Large image embedding once per canvas so interactive point and box prompts update in milliseconds, with automatic idle VRAM unloading (180 s) and manual **Free VRAM**.

## Features

- **Interactive Live-Overlay Canvas:**
  - **Left-click / `Shift+Click`:** add positive (`+`, green) foreground point
  - **`Alt+Click` / Right-click:** add negative (`−`, red) background point
  - **`Ctrl+Drag` / Box Mode (`B`):** draw bounding-box prompt (cyan)
  - **Mouse wheel:** zoom at cursor · **Middle-drag / `Space+Drag`:** pan · **`F`:** fit to window
  - **`1` / `2` / `3`:** switch between the 3 SAM 2.1 multimask candidates (with live IoU scores)
  - **`Ctrl+Z`:** undo last prompt · **`C`:** clear prompts · **`I`:** invert mask
- **Mask Polish:** Grow / Shrink (`-20` to `+20 px`), Feather (`0` to `30 px`), adjustable overlay opacity & contour halo.
- **Apply Targets in Krita:**
  - **Apply Selection (`Enter`):** Replace / Add / Subtract / Intersect global selection
  - **Transparency Mask:** attach directly to the active layer
  - **Cutout New Layer:** create a masked `SAM2 Cutout` paint layer (supports 8-bit, 16-bit, and 32-bit float documents)
- **Launch Anywhere:** `Tools › Scripts › SAM 2.1 Large Select` (with custom vector SVG icon, pinnable to any Krita toolbar + shortcut-bindable) and compact right-side **SAM 2.1 Select** docker.

## Repository Layout

| Path | Contents |
| --- | --- |
| `comfyui_sam2_interactive/` | ComfyUI custom-node HTTP backend (`/sam2_interactive/health`, `/set_image`, `/predict`, `/unload`) |
| `plugin/sam2_select/` | Krita 6 PyQt6 plugin (`__init__.py`, `dialog.py`, `client.py`, `maskutil.py`, `sam2_select.svg`) |
| `plugin/sam2_select.desktop` | Krita PythonPlugin descriptor |
| `tests/` | GPU/HTTP backend tests (`test_backend.py`) and headless PyQt6 plugin tests (`test_plugin.py`) |

## Setup

### 1. ComfyUI Backend
1. Ensure `sam2` is installed in ComfyUI's Python environment and a SAM 2.1 checkpoint (e.g. `sam2.1_hiera_large-fp16.safetensors`) is present in `ComfyUI/models/sam2/`.
2. Copy or link `comfyui_sam2_interactive/` into `ComfyUI/custom_nodes/comfyui_sam2_interactive/`.
3. Restart ComfyUI. Confirm `GET http://<host>:8188/sam2_interactive/health` returns `200 OK`.

### 2. Krita 6 Plugin
1. Copy or link `plugin/sam2_select/` and `plugin/sam2_select.desktop` into `%APPDATA%\krita\pykrita\`.
2. Enable **SAM 2.1 Large Select** in **Settings › Configure Krita › Python Plugin Manager** and restart Krita.
3. The plugin automatically reads your ComfyUI server URL from `ai_diffusion` settings if present (otherwise editable directly in the dialog).

## License

GPL-3.0-or-later (SAM 2.1 model weights remain under their upstream Apache-2.0 license).
