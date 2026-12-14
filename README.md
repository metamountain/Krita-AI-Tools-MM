# Krita SamSelect MM

Interactive **SAM 2.1 Large** object selection for **Krita 6.0.5**, powered by your existing **ComfyUI** server as the inference backend.

## Overview

One native tool, zero fuss: pick an object with clicks and drag-boxes directly on the canvas, and Krita's real marching-ants selection updates instantly.

**Key features**

- **One native tool** at the end of the toolbox **Selections** section — a real C++ `KisTool`, not a dialog or a script.
- **Direct on-canvas input**: plain click selects a point, hold-and-drag selects a box; results apply as a normal Krita selection (undoable).
- **Instant candidate switching**: every prediction returns 3 SAM 2.1 mask candidates — press `1`/`2`/`3` to switch between them with no server round-trip.
- **Zero ML bloat inside Krita**: the Krita side is one small native DLL plus a ~100-line loader; no torch, no numpy, no PIL in Krita.
- **Reuses your existing ComfyUI GPU**: inference runs inside ComfyUI (SAM 2.1 Large, fp16); the image is encoded once per canvas, so prompts answer in ~100 ms, and VRAM is freed automatically after 180 s of idleness.

## Controls

| Input | Action |
| --- | --- |
| **Left-click** | New selection at that point (immediate) |
| **Left-click, hold & drag** (≥ ~6 px) | New selection inside the drawn box (immediate) |
| **Shift+Left-click** / **Shift+drag** | Expand selection (`+` point) or boolean **Add** box (green) |
| **Alt+Left-click** / **Alt+drag** / **Right-click** | Shrink/subtract (`−` point) or boolean **Subtract** box (red) |
| **`1` / `2` / `3`** | Switch between the 3 cached mask candidates instantly (no server round-trip) |
| **`Backspace`** | Remove the last prompt point/box and re-predict |
| **`Enter` / `Return`** | Commit: clears the canvas markers, keeps the Krita selection |
| **`Escape`** | Clear markers and reset the tool |

*Ctrl+click / Ctrl+drag also works as an additive (expand) prompt.*

## Tool Options

All controls live in the tool-options docker while the tool is active:

| Control | What it does |
| --- | --- |
| **`1` `2` `3`** buttons | The 3 mask candidates with live IoU scores (e.g. `2 · 0.98`); the best candidate is applied and highlighted automatically |
| **Replace / Add / Subtract / Intersect** | How the predicted mask is combined with the existing selection |
| **Merged / Layer** | What gets sent to the server: the full merged image, or the active layer only |
| **Invert** | Invert the mask before applying it |
| **Feather** (0–30 px) | Feather the selection edge |
| **Clear** | Remove all prompts, markers and cached candidates |
| **Free VRAM** | Unload the SAM 2 model from GPU memory immediately |
| **Status line & progress bar** | Live busy cursor, progress bar, on-canvas toast notifications, and `SAM 2.1 · N ms` / error status |

## Installation

### 1. ComfyUI backend

**Prerequisites**

- A running [ComfyUI](https://github.com/comfyanonymous/ComfyUI) installation.
- The `sam2` package installed in ComfyUI's Python environment.
- A SAM 2.1 checkpoint, e.g. `sam2.1_hiera_large-fp16.safetensors`, in `ComfyUI/models/sam2/`.

**Steps**

1. Copy (or symlink/junction) the `comfyui_sam2_interactive/` folder into `ComfyUI/custom_nodes/comfyui_sam2_interactive/`.
2. Restart ComfyUI.
3. Verify: `GET http://<host>:8188/sam2_interactive/health` returns `200` with JSON like `{"ok": true, "loaded": false, ...}`.

### 2. Krita plugin (Windows x64, Krita 6.0.5)

1. Copy (or symlink) `plugin/sam2_select/` **and** `plugin/sam2_select.desktop` into `%APPDATA%\krita\pykrita\`.
2. Start Krita → **Settings → Configure Krita → Python Plugin Manager** and enable **SAM 2.1 Large Select**.
3. Restart Krita.
4. Pick the tool at the **end of the toolbox Selections section** (crosshair/target icon) and click directly on the canvas.

The loader copies the DLL to `%LOCALAPPDATA%\sam2_select\` and loads it — no admin rights, nothing written into the Krita install folder.

> **Note:** the shipped DLL is built for Krita **6.0.5** only; the loader refuses any other version. Rebuilding for other Krita versions is described in [GEMINI.md](GEMINI.md).

## Server URL & VRAM behavior

- The ComfyUI URL is read automatically from `%APPDATA%\krita\ai_diffusion\settings.json` (`server_url` — the same file the AI Diffusion docker writes), falling back to `http://192.168.188.114:8188`.
- The SAM 2 model is loaded on the first prompt and **auto-unloaded from VRAM after 180 s of idleness**.
- Press **Free VRAM** in the tool options to unload it manually at any time.

## Troubleshooting

| Problem | Likely cause | Fix |
| --- | --- | --- |
| `/sam2_interactive/*` returns 404 / routes missing | ComfyUI was not restarted after installing the custom node | Restart ComfyUI, then re-check `/sam2_interactive/health` |
| Tool shows "Cannot reach ComfyUI" | Server unreachable | Check the URL in `%APPDATA%\krita\ai_diffusion\settings.json`, that ComfyUI is running, and that the firewall allows port 8188 |
| Tool icon missing from Selections | Wrong Krita version or plugin not enabled | Use Krita 6.0.5 Windows x64, enable the plugin in the Python Plugin Manager and restart Krita; check the log (Settings → Tool Views → Enable Log Capture) for `[sam2_select]` messages |
| Need a build for a newer Krita | The DLL is binary-locked to 6.0.5 | See [GEMINI.md](GEMINI.md) for the build recipe |

## Repository layout

| Path | Contents |
| --- | --- |
| `Tool-plugin/` | Native Krita tool sources (`KisToolSamSelect`, factory, icons, `CMakeLists.txt` → builds `kritatoolsamselect.dll`) |
| `plugin/sam2_select/` | Tiny Python loader (`__init__.py`) + `lib/kritatoolsamselect.dll` + icon |
| `plugin/sam2_select.desktop` | Krita Python plugin descriptor |
| `comfyui_sam2_interactive/` | ComfyUI HTTP backend (`/sam2_interactive/health`, `/set_image`, `/predict`, `/unload`) |
| `tests/` | GPU/HTTP backend tests (`test_backend.py`) |
| `docs/PITFALLS.md` | Verified build/test pitfalls |
| `GEMINI.md` | Developer guide: machine layout, build & verification commands, architecture |

## License

GPL-3.0-or-later. The SAM 2.1 model weights remain under their upstream Apache-2.0 license.