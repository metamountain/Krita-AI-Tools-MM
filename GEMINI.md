# Project guide — Krita AI Tools MM

Orientation for development sessions (human or AI-assisted). This file states
what is true *now* and the rules that keep the project consistent; the
user-facing guide is `README.md`, verified build pitfalls are in
`docs/PITFALLS.md`.

## What this project is

Two native C++ AI selection/cutout tools for **Krita 6.0.5 (Windows)** backed
by an existing **ComfyUI** GPU server over plain HTTP:

- **Native C++ tools (`Tool-plugin/`, single DLL `kritatoolsamselect.dll`):**
  1. **`KisToolSamSelect`** (`KritaShape/KisToolSamSelect`, `ToolBoxSection::Select`,
     priority `100`, monochrome SVG icon `sam2_select`): inherits Krita's native
     `KisToolSelect` (`kis_tool_select_base.h`). Short click (< 6 view px) sends
     a single positive SAM 2.1 point; hold-and-drag sends a single box. Live drag
     outline uses Krita's native `paintToolOutline(&gc, path)` and is erased
     immediately on release — zero persistent boxes or point dots on canvas.
     `Shift` (Add), `Alt` (Subtract), `Shift+Alt` (Intersect), selection moving,
     and right-click selection context menu are handled natively by
     `KisToolSelectBase`, with `selectionAction()` snapshotted before
     `endSelectInteraction()`.
  2. **`KisToolRemoveBg`** (`KritaShape/KisToolRemoveBg`, `ToolBoxSection::Select`,
     priority `101`, monochrome SVG icon `rmbg`): inherits `KisToolSelect`. Short
     click runs BiRefNet/RMBG-2.0 across the full canvas/layer — or, when an
     active Krita selection exists, crops to `selectedExactRect()` and multiplies
     the returned 8-bit soft alpha matte by the selection's soft pixel values
     (outside = `0`, feathered edges blend cleanly, selection stays active).
     Hold-and-drag runs on the boxed region (superseding any in-flight run).
     All four output modes share one unified `buildSelectionFromMatte()` pipeline
     (invert, grow/shrink, feather, anti-alias):
     - **Transparency Mask** (default, non-destructive `KisTransparencyMask`)
     - **New Layer (Cutout)** (`KisPaintLayer` inserted directly above the current
       layer while restoring focus to the original layer via `sigNodeAddedAsync` +
       `KisNodeManager::slotNonUiActivatedNode`)
     - **Selection** (`KisSelectionToolHelper`, Shift=Add / Alt=Subtract bypass
       active-selection cropping)
     - **Erase Background** (`KisTransaction` + `KoColorSpace::multiplyAlpha` via
       `KisProcessingApplicator::NONE`)
  - **Shared server config (`AiServerConfig.{h,cpp}`):** stores `server_url` in
    `%APPDATA%/krita/ai_tools_mm/settings.json`, auto-imports from
    `%APPDATA%/krita/ai_diffusion/settings.json` on first run, falls back to
    `http://127.0.0.1:8188` (never hardcode private LAN IPs), and provides a
    `QInputDialog` editor. Both tools display a green/red/gray connection lamp
    and attach a structured, multi-document-safe right-click quick-settings menu
    (`addSection()` + `Model` / `Candidates` / `ComfyUI` submenus) to their own
    `KoToolBoxButton` (`QToolButton` matching `toolId()`).
- **Minimal Python DLL loader (`plugin/sam2_select/`):** version-checks Krita
  6.0.5, shadow-copies `kritatoolsamselect.dll` to `%LOCALAPPDATA%\sam2_select\`,
  `ctypes`-loads it, and calls `load_samselect_plugin()`. Includes `manual.html`
  for Krita's Python Plugin Manager help. Zero ML dependencies or callbacks in
  Krita.
- **ComfyUI HTTP backend (`comfyui_sam2_interactive/`):** registers
  `/sam2_interactive/*` (`engine.py`, SAM 2.1 Large FP16) and `/rmbg/*`
  (`rmbg_engine.py`, local BiRefNet HR / Matting / Dynamic / General / RMBG-2.0
  under `ComfyUI/models/RMBG/`, zero downloads, private `sys.modules` config
  names, FP16 CUDA with CPU OOM fallback, at most one RMBG model on GPU, 180 s
  idle auto-unload).

## Repository layout (`D:\Coding\Krita\Krita-AI-Tools-MM`)

| Path | Contents |
| --- | --- |
| `__init__.py` | Root ComfyUI custom-node entry point (delegates to `comfyui_sam2_interactive` for 1-click ComfyUI-Manager Git URL installs) |
| `Tool-plugin/` | `AiServerConfig.{h,cpp}`, `KisToolSamSelect.{h,cpp}`, `KisToolRemoveBg.{h,cpp}`, `SamSelectToolPlugin.{h,cpp}`, `CMakeLists.txt`, `kritatoolsamselect.json`, `tool_samselect.qrc`, `dark_sam2_select.svg`, `light_sam2_select.svg`, `dark_rmbg.svg`, `light_rmbg.svg` |
| `plugin/sam2_select/` | Python loader `__init__.py`, `manual.html`, `lib/kritatoolsamselect.dll`, `sam2_select.svg` |
| `plugin/sam2_select.desktop` | Krita Python plugin descriptor (`X-Krita-Manual=manual.html`) |
| `comfyui_sam2_interactive/` | `__init__.py` (with duplicate-registration guard), `engine.py` (SAM 2.1), `rmbg_engine.py` (BiRefNet / RMBG-2.0), `routes.py` |
| `tools/` | `build_release_zip.py` — builds the 1-click Krita plugin ZIP (explicit dir entries, no `__pycache__`) |
| `tests/` | `test_backend.py` (SAM 2 GPU + HTTP), `test_rmbg_backend.py` (BiRefNet / RMBG-2.0 GPU + HTTP) |
| `docs/` | `PITFALLS.md` (verified build/runtime pitfalls), `assets/demo.gif` (README live demo) |

## Machine layout (Windows)

| Location | Contents |
| --- | --- |
| `D:\Coding\Krita\Krita-AI-Tools-MM\` | Local Git repository (`origin` -> `https://github.com/metamountain/Krita-AI-Tools-MM.git`) |
| `D:\_Code\Krita\krita-src\plugins\tools\tool_samselect\` | Build copy of `Tool-plugin/` inside Krita `v6.0.5` source tree |
| `D:\_Code\Krita\dev\env611\` | Build dependencies (Qt 6.11.3) |
| `D:\_Code\Krita\dev\build611\` | CMake 3.31.8 + Ninja + llvm-mingw build tree; output `bin\kritatoolsamselect.dll` |
| `D:\ComfyUI_windows_portable\ComfyUI\custom_nodes\comfyui_sam2_interactive` | Junction -> `D:\Coding\Krita\Krita-AI-Tools-MM\comfyui_sam2_interactive` |
| `%APPDATA%\krita\pykrita\sam2_select\` | Junction -> `D:\Coding\Krita\Krita-AI-Tools-MM\plugin\sam2_select`; `.desktop` file sits beside it |
| `%LOCALAPPDATA%\sam2_select\` | Shadow-copy cache loaded at runtime |
| `C:\Program Files\Krita (x64)\` | Official Krita 6.0.5 — reference install for ABI/load checks |

## Hard rules

1. **Native `KisToolSelect` base & clean canvas.** Both tools derive from
   `KisToolSelect` (`kis_tool_select_base.h`), compile a local copy of
   `kis_selection_modifier_mapper.cc` (not exported by `kritaselectiontools.dll`),
   and paint ONLY the live drag rectangle via `paintToolOutline()` (erased
   immediately on release). Never paint persistent boxes or `+`/`-` dots.
2. **Async-safe `SelectionAction` snapshot.** Always snapshot `selectionAction()`
   in `endPrimaryAction()` *before* `endSelectInteraction()`, never inside
   network reply handlers.
3. **Zero ML dependencies in Krita and zero private IPs in code.** All
   PyTorch/CUDA work stays in ComfyUI; server URL comes exclusively from
   `AiServerConfig`.
4. **Binary-locked to Krita 6.0.5 (Qt 6.11.3).** After any C++ change, always
   verify: incremental build, strict 8-flag `clang++ -fsyntax-only` (0 own
   warnings), `abi_check.py` (`TOTAL MISSING: 0`), and `load_test.py`
   (`LOADED OK`).
5. **Never kill Krita with unsaved documents.** Redirect stdout/stderr to files
   (never pipes) for headless smoke runs.

## Fast build & verification

```powershell
# 1. Sync sources into Krita build tree
Copy-Item D:\Coding\Krita\Krita-AI-Tools-MM\Tool-plugin\* `
          D:\_Code\Krita\krita-src\plugins\tools\tool_samselect\ -Force

# 2. Incremental rebuild
$env:PATH = "D:\_Code\Krita\dev\llvm-mingw\bin;D:\_Code\Krita\dev\cmake-3.31.8\bin;D:\_Code\Krita\dev\ninja;" + $env:PATH
cmake --build D:\_Code\Krita\dev\build611 --target kritatoolsamselect -j 8

# 3. Strict clang++ check (0 own warnings)
D:\Coding\MCP\rags\.venv\Scripts\python.exe D:\Coding\Krita\tmp\strict_check.py

# 4. Copy DLL & run ABI + load checks
Copy-Item D:\_Code\Krita\dev\build611\bin\kritatoolsamselect.dll `
          D:\Coding\Krita\Krita-AI-Tools-MM\plugin\sam2_select\lib\ -Force
D:\Coding\MCP\rags\.venv\Scripts\python.exe D:\Coding\Krita\krita-clonestamp\tools\compat\abi_check.py `
    D:\Coding\Krita\Krita-AI-Tools-MM\plugin\sam2_select\lib\kritatoolsamselect.dll `
    "C:\Program Files\Krita (x64)\bin"
D:\Coding\MCP\rags\.venv\Scripts\python.exe D:\Coding\Krita\krita-clonestamp\tools\compat\load_test.py `
    D:\Coding\Krita\Krita-AI-Tools-MM\plugin\sam2_select\lib\kritatoolsamselect.dll `
    "C:\Program Files\Krita (x64)\bin"

# 5. Real GPU backend tests (clear CUDA_VISIBLE_DEVICES first!)
Remove-Item Env:CUDA_VISIBLE_DEVICES -ErrorAction SilentlyContinue
D:\ComfyUI_windows_portable\python_embeded\python.exe D:\Coding\Krita\Krita-AI-Tools-MM\tests\test_backend.py
D:\ComfyUI_windows_portable\python_embeded\python.exe D:\Coding\Krita\Krita-AI-Tools-MM\tests\test_rmbg_backend.py

# 6. Build & verify 1-click Krita release ZIP (must print OK)
D:\Coding\MCP\rags\.venv\Scripts\python.exe D:\Coding\Krita\Krita-AI-Tools-MM\tools\build_release_zip.py v1.0.0
D:\Coding\MCP\rags\.venv\Scripts\python.exe D:\Coding\Krita\krita-clonestamp\tools\check_plugin_zip.py `
    D:\Coding\Krita\tmp\Krita-AI-Tools-MM-v1.0.0-krita6.0.5-win64.zip
```
