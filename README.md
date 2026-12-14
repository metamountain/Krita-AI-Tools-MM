# Krita AI Tools MM

Native C++ **SAM 2.1 Large Select** and **Remove Background (BiRefNet / RMBG-2.0)** tools for **Krita 6.0.5 (Windows)**, powered by your existing **ComfyUI** server as the GPU inference backend.

![Krita AI Tools MM — Live BiRefNet 8-Bit Soft-Alpha Hair Cutout Demo](docs/assets/demo.gif)

*Live Krita 6.0.5 demo (1.5× speed): one-click BiRefNet HR (2K) 8-bit soft-alpha cutout with close-up hair/curls zoom.*

> **Important — Who This Is For (Read Before Installing)**
>
> This plugin is built for **Krita power users who already run a [ComfyUI](https://github.com/comfyanonymous/ComfyUI) server** (locally or over LAN — e.g. alongside Acly's [`krita-ai-diffusion`](https://github.com/Acly/krita-ai-diffusion)) with SAM 2.1 and/or BiRefNet / RMBG-2.0 weights on disk.
>
> - **Not a standalone installer:** Krita itself stays 100% free of PyTorch/CUDA/ML runtimes — all GPU inference happens on your ComfyUI server over plain HTTP.
> - **Looking for a standalone, zero-ComfyUI plugin?** Use Acly's fantastic [`krita-vision-tools`](https://github.com/Acly/krita-vision-tools) instead!
> - **Want to fork a standalone backend?** Because the Krita C++ plugin only talks to a tiny plain HTTP API (`/sam2_interactive/*` and `/rmbg/*`), anyone can swap in a standalone local Python/ONNX/FastAPI microserver without changing a single line of C++.

---

## Included Native Tools

Both tools live at the end of Krita's **Selections** toolbox section (`ToolBoxSection::Select`), built directly on Krita's native `KisToolSelect` base (same native feel as Krita's built-in selection tools and Acly's `krita-vision-tools`):

### 1. SAM 2.1 Large Select
One combined click-and-box selection tool — no separate point/box tools, no floating popups, no leftover boxes or colored dots stuck on the canvas:

| Input | Action |
| --- | --- |
| **Left-click** | Immediate single-point SAM 2.1 selection (`Replace`) |
| **Left-click, hold & drag** (≥ 6 px) | Immediate box SAM 2.1 selection (`Replace`); native outline disappears immediately on release |
| **`Shift` + Click / Drag** | Native boolean **Add** (`+` cursor) |
| **`Alt` + Click / Drag** | Native boolean **Subtract** (`−` cursor) |
| **`Shift+Alt` + Click / Drag** | Native boolean **Intersect** |
| **`1` / `2` / `3`** | Instantly switch between the 3 cached SAM 2.1 mask candidates (with live IoU scores, zero server round-trip) |
| **Right-click on canvas** | Standard Krita Selection context menu |
| **Right-click on toolbox icon** | Quick settings popup (Action mode, Sample layers, Candidates, Invert, Server URL, Connection test, Free VRAM) |

- **Native Krita Tool Options (`KisSelectionOptions`):** Replace / Add / Subtract / Intersect, Anti-aliasing, Grow / Shrink, Feather, Reference Layers (All Layers / Current Layer / Color-Labeled), plus the compact **SAM 2.1** section (`1/2/3`, Invert, Free VRAM, Green/Red connection lamp, `Server...`).
- **Instant repeat clicks:** Canvas image embedding is cached on ComfyUI (and automatically invalidated via `sigImageUpdated` whenever you paint/edit), so repeat clicks answer in **~6–10 ms** on an RTX 4090.

### 2. Remove Background (BiRefNet / RMBG-2.0) — Author's Favorite

> **Author's Favorite Tool:** Remove BG is the standout workhorse of this pack — true **8-bit soft-alpha matting** (hair, fur, curls, glass, semi-transparent edges) combined with **active-selection cropping** and **`New Layer (Cutout)`** (which isolates your subject on a fresh layer above while keeping your original layer and selection active so you can immediately clean up the background with an edit/inpaint model).

One-click high-resolution cutout and true 8-bit soft alpha matting directly on the Krita canvas:

| Input | Action |
| --- | --- |
| **Left-click** | Removes background across the full canvas / active layer (or inside the active selection if one exists) |
| **Left-click, hold & drag** (≥ 6 px) | Runs background removal only inside the dragged box |
| **Active Krita selection present** | Region criterion: the run is cropped to `selectedExactRect()` (the model focuses its full resolution on the selected object) and the returned matte is multiplied by the selection's soft alpha — outside the selection stays fully transparent, feathered edges blend cleanly, and the selection stays active. Exception: **Shift+Add / Alt+Subtract** in Selection output mode select new objects anywhere and ignore the existing selection. |
| **`Shift` / `Alt` + Click or Drag** | In **Selection** output mode: native Add / Subtract |
| **Right-click on toolbox icon** | Quick settings popup (Model picker, Output mode, Sample layers, Invert, Server URL, Connection test, Free VRAM) |

- **Supported local ComfyUI models** (auto-discovered from `ComfyUI/models/RMBG/`, zero downloads):
  - **BiRefNet HR (2K)** (`BiRefNet-HR.safetensors`) — sharp high-resolution cutouts
  - **BiRefNet Matting (Hair/Alpha)** (`BiRefNet_lite-matting.safetensors`) — true 8-bit soft alpha for hair, glass, smoke, and semi-transparent edges
  - **BiRefNet Dynamic** (`BiRefNet_dynamic.safetensors`)
  - **BiRefNet General** (`BiRefNet-general.safetensors`)
  - **RMBG 2.0** (`RMBG-2.0/model.safetensors`)
- **Four output modes** (all preserve full 8-bit soft alpha and Krita undo, and all share the same invert / grow / feather / anti-alias pipeline):
  - **Transparency Mask** *(default, non-destructive)* — attaches a `KisTransparencyMask` to the active layer so you can refine edges anytime with a brush
  - **New Layer (Cutout)** — copies the cutout (with its soft alpha applied) to a brand-new `KisPaintLayer` named *Cutout (model)*, inserted directly above the current layer while keeping your original layer active
  - **Selection** — applies directly as Krita's live selection (with native Grow/Shrink, Feather, Anti-Alias)
  - **Erase Background** — multiplies the active layer's alpha channel directly (falls back to Transparency Mask on non-erasable/group layers)
- **Active-selection workflow:** select the object with **SAM 2.1 Large Select**, set **Feather ≈ 20 px** in the Tool Options (Selections section), then run **Remove Background** with the *New Layer (Cutout)* mode. The run is cropped to the selection, the matte is blended with the feathered selection edges, and the result lands on a new layer — the original layer stays untouched and the selection stays active, so you can immediately switch back and clean up the old object with the same feathered selection.

---

## Server Configuration & Connection Status Lamp

- **Standalone config:** Saved in `%APPDATA%\krita\ai_tools_mm\settings.json` (`{"server_url": "http://..."}`).
- **Automatic first-run import:** If `ai_tools_mm\settings.json` does not exist yet, the plugin automatically imports `server_url` from Acly's `%APPDATA%\krita\ai_diffusion\settings.json` if present; otherwise it defaults to `http://127.0.0.1:8188`.
- **Change URL anytime inside Krita:** Click **`Server...`** in Tool Options or **`ComfyUI Server URL...`** in the toolbox icon's right-click menu.
- **Connection status lamp:** Both tools display a live status indicator (**Green** = ComfyUI + routes reachable, **Red** = unreachable / route 404, **Gray** = checking).

---

## Hardware & VRAM Requirements (Measured FP16)

Only one RMBG model is held on GPU at a time; both SAM 2.1 and RMBG auto-unload after **180 seconds of idleness** (or immediately via **Free VRAM**), releasing GPU memory back to ~16 MiB. On CUDA out-of-memory, RMBG automatically falls back to CPU (FP32).

| Model | Measured Model VRAM | Peak During Run | Inference (RTX 4090) | 4 GB GPU? |
| --- | ---: | ---: | ---: | :---: |
| **BiRefNet Matting** (1024 px) | ~93 MiB | < 1 GB | ~68 ms | Yes |
| **BiRefNet General / Dynamic / RMBG 2.0** (1024 px) | ~440 MiB | ~1.2–1.8 GB | ~142 ms | Yes |
| **SAM 2.1 Large** (FP16) | ~605 MiB | ~1.5–2.0 GB | ~6 ms / click | Yes |
| **BiRefNet HR** (2048 px / 2K) | ~444 MiB | ~3–4+ GB | ~1.3 s | Tight (6–8 GB+ recommended) |

---

## Installation

Super simple 2-step setup — no manual `%APPDATA%` copying needed:

### 1. ComfyUI Backend (1-Click via ComfyUI-Manager)

**Prerequisites**
- A running [ComfyUI](https://github.com/comfyanonymous/ComfyUI) installation.
- For **SAM 2.1 Select**: `sam2` installed in ComfyUI's Python environment + `sam2.1_hiera_large-fp16.safetensors` in `ComfyUI/models/sam2/`.
- For **Remove BG**: local BiRefNet / RMBG-2.0 checkpoints and model scripts under `ComfyUI/models/RMBG/BiRefNet/` and/or `ComfyUI/models/RMBG/RMBG-2.0/` (the standard layout used by `comfyui-rmbg`).

**Install**
1. Open **ComfyUI-Manager → Install via Git URL**, paste `https://github.com/metamountain/Krita-AI-Tools-MM`, and restart ComfyUI *(or run `git clone https://github.com/metamountain/Krita-AI-Tools-MM` inside `ComfyUI/custom_nodes/`)*.
2. On startup, the ComfyUI log prints: `[comfyui_sam2_interactive] Registered /sam2_interactive/* and /rmbg/* routes`.

### 2. Krita 6.0.5 Plugin (1-Click ZIP Import, Windows x64)

1. Download **`Krita-AI-Tools-MM-v1.0.0-krita6.0.5-win64.zip`** from the **[Latest Release](https://github.com/metamountain/Krita-AI-Tools-MM/releases/latest)**.
2. In Krita, open **Tools → Scripts → Import Python Plugin from File…**, select the downloaded `.zip`, confirm enabling **AI Tools MM (SAM 2.1 Select & Remove BG)**, and restart Krita.
3. Both tools appear at the bottom of the **Selections** section in the toolbox.

*Note: The bundled `kritatoolsamselect.dll` is compiled specifically for **Krita 6.0.5 (Windows x64, Qt 6.11.3)** and verifies Krita's version before loading.*

---

## Credits & Acknowledgements

Huge, heartfelt thanks to the developers and open-source communities whose work made this project possible:

- **[Acly](https://github.com/Acly)** — our hero developer! Creator of [`krita-ai-diffusion`](https://github.com/Acly/krita-ai-diffusion) and [`krita-vision-tools`](https://github.com/Acly/krita-vision-tools). His clean native C++ Krita tool architecture (`KisToolSelectBase`, `KisSelectionOptions`, `KisProcessingApplicator`, toolbox action injection) and Krita–ComfyUI workflow directly inspired this plugin.
- **The [Krita](https://krita.org/) Development Team** — for building an extraordinary open-source painting application and keeping its C++ plugin architecture accessible.
- **Meta AI** — for [Segment Anything Model 2 (SAM 2.1)](https://github.com/facebookresearch/sam2) (Apache-2.0).
- **ZhengPeng7 & contributors** — for [BiRefNet](https://github.com/ZhengPeng7/BiRefNet) (HR, Dynamic, General, and Matting checkpoints).
- **BRIA AI** — for RMBG-2.0.
- **comfyanonymous & the [ComfyUI](https://github.com/comfyanonymous/ComfyUI) community** — for the extensible GPU inference server and custom-node ecosystem (including `comfyui-rmbg`).
- **Demo reference inspiration:** AI-reimagined portrait used in the demo recording inspired by [Design Scene — Saint Laurent Winter 2021](https://www.designscene.net/2021/10/saint-laurent-winter-2021.html).

## License

Plugin C++ and Python sources are licensed under **GPL-2.0-or-later** (matching Krita). Third-party models remain subject to their respective licenses.
