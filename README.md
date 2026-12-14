# Krita SamSelect MM

Interactive **SAM 2.1 Large** object selection for **Krita 6**, powered by your existing **ComfyUI** server as the inference backend.

- **Native C++ tool, directly on the canvas:** a real `KisTool` (`KisToolSamSelect`) registered in the toolbox **Selections** section. Clicking the canvas places `+`/`−` markers or draws a bounding box, and Krita's real marching-ants selection updates immediately — no popup dialogs, no Python UI.
- **Zero ML dependencies inside Krita:** the Krita side is one small native DLL plus a ~100-line Python loader that only registers it (no `torch`, `numpy`, `PIL`, no PyQt widgets).
- **Fast cached inference inside ComfyUI:** a tiny ComfyUI custom-node extension (`comfyui_sam2_interactive`) exposes `/sam2_interactive/*` routes using ComfyUI's own PyTorch/CUDA stack, caching the SAM 2.1 Large image embedding once per canvas so interactive point and box prompts update in milliseconds, with automatic idle VRAM unloading (180 s) and manual **Free VRAM**.

## Canvas interaction

| Input | Action |
| --- | --- |
| **Left-click** | select immediately at that point (new selection) |
| **Left-hold & drag** | select immediately inside the drawn box (new selection) |
| **Shift+Left-click** / **Shift+drag** | expand selection (`+` point or additive box) |
| **Alt+Left-click** / **Right-click** | shrink/subtract from selection (`−` point) |
| **`1` / `2` / `3`** | switch between the 3 cached SAM 2.1 multimask candidates instantaneously (no server round-trip) |
| **`Backspace`** | remove the last prompt point/box and re-predict |
| **`Enter` / `Return`** | commit the current object (clears canvas markers, keeps the Krita selection) |
| **`Escape`** | clear canvas markers and reset |

## Tool Options docker

- Candidate buttons `1` `2` `3` with live IoU scores (best candidate auto-applied and highlighted).
- Selection mode: `Replace` / `Add` / `Subtract` / `Intersect`.
- Image source: `Merged` / `Layer`.
- Polish: `Invert` checkbox, `Feather` spinbox (0–30 px).
- `Clear`, `Free VRAM` buttons and a one-line status label (`Ready` / `Encoding…` / `SAM 2.1 · 98 ms` / error).

The ComfyUI URL is read automatically from `%APPDATA%\krita\ai_diffusion\settings.json` (`server_url`, the same file the AI Diffusion docker writes), falling back to `http://192.168.188.114:8188`.

## Repository Layout

| Path | Contents |
| --- | --- |
| `comfyui_sam2_interactive/` | ComfyUI custom-node HTTP backend (`/sam2_interactive/health`, `/set_image`, `/predict`, `/unload`) |
| `Tool-plugin/` | Native Krita tool sources: `KisToolSamSelect.h/.cpp`, `SamSelectToolPlugin.h/.cpp`, icons, `CMakeLists.txt` (builds `kritatoolsamselect.dll`) |
| `plugin/sam2_select/` | Tiny Python loader (`__init__.py`) + `lib/kritatoolsamselect.dll` + icon |
| `plugin/sam2_select.desktop` | Krita PythonPlugin descriptor |
| `tests/` | GPU/HTTP backend tests (`test_backend.py`) |

## Setup

### 1. ComfyUI Backend
1. Ensure `sam2` is installed in ComfyUI's Python environment and a SAM 2.1 checkpoint (e.g. `sam2.1_hiera_large-fp16.safetensors`) is present in `ComfyUI/models/sam2/`.
2. Copy or link `comfyui_sam2_interactive/` into `ComfyUI/custom_nodes/comfyui_sam2_interactive/`.
3. Restart ComfyUI. Confirm `GET http://<host>:8188/sam2_interactive/health` returns `200 OK`.

### 2. Krita Plugin (Windows, Krita 6.0.5)
1. Copy or link `plugin/sam2_select/` and `plugin/sam2_select.desktop` into `%APPDATA%\krita\pykrita\`.
2. Enable **SAM 2.1 Large Select** in **Settings > Configure Krita > Python Plugin Manager** and restart Krita.
3. Pick the tool at the end of the toolbox **Selections** section (target/crosshair icon) and click directly on the canvas.

The loader shadow-copies `lib/kritatoolsamselect.dll` to `%LOCALAPPDATA%\sam2_select\` and calls `load_samselect_plugin()` — no admin rights, nothing written into the Krita install folder, no Python callbacks.

## License

GPL-3.0-or-later (SAM 2.1 model weights remain under their upstream Apache-2.0 license).