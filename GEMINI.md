# Project guide — Krita SamSelect MM

Orientation for development sessions (human or AI-assisted). This file states
what is true *now* and the rules that keep the project consistent; the
user-facing guide is `README.md`, verified build pitfalls are in
`docs/PITFALLS.md`.

## What this project is

Interactive SAM 2.1 object selection for Krita, built as three pieces:

- **Native direct-on-canvas tool** (`KisToolSamSelect`): a real C++ `KisTool`
  registered in the toolbox **Selections** section (`ToolBoxSection::Select`,
  priority 100 — built-in selection tools use 0–15, so this tool sits last).
  Tool id `KritaShape/KisToolSamSelect`, tooltip "SAM 2.1 Large Select",
  monochrome 1-color SVG icon (`sam2_select`, dark/light UI variants via
  `tool_samselect.qrc`). Clicks/drags on the canvas become point/box prompts;
  predictions land as Krita's real marching-ants selection through
  `KisSelectionToolHelper` (undoable). No popup dialogs, no Python UI.
- **Minimal Python DLL loader** (`plugin/sam2_select/`): a ~100-line Krita
  extension that only version-checks, shadow-copies the DLL to
  `%LOCALAPPDATA%\sam2_select\` and `ctypes`-loads it, then calls
  `load_samselect_plugin()`. **Zero ML dependencies inside Krita** — no
  torch, no numpy, no PIL, no PyQt widgets, no callbacks into Python.
- **ComfyUI HTTP backend** (`comfyui_sam2_interactive/`): a custom node that
  registers `/sam2_interactive/*` routes on ComfyUI's own PyTorch/CUDA stack
  and runs SAM 2.1 Large (`sam2.1_hiera_large-fp16.safetensors`). The image
  embedding is encoded once per canvas and cached, so point/box prompts answer
  in ~100 ms; VRAM is auto-freed after 180 s of idleness.

## Repository layout

| Path | Contents |
| --- | --- |
| `Tool-plugin/` | Native tool sources: `KisToolSamSelect.h/.cpp`, `SamSelectToolPlugin.h/.cpp`, `CMakeLists.txt` (builds `kritatoolsamselect.dll`), `kritatoolsamselect.json`, `tool_samselect.qrc`, `dark_sam2_select.svg`, `light_sam2_select.svg` |
| `plugin/sam2_select/` | Python loader `__init__.py` + `lib/kritatoolsamselect.dll` + `sam2_select.svg` (icon source) |
| `plugin/sam2_select.desktop` | Krita Python plugin descriptor ("SAM 2.1 Large Select") |
| `comfyui_sam2_interactive/` | ComfyUI backend: `__init__.py` (route registration), `engine.py` (SAM2 engine), `routes.py` (aiohttp routes) |
| `tests/` | `test_backend.py` — real-GPU + HTTP integration tests for the backend |
| `docs/` | `PITFALLS.md` — verified Krita/Qt build pitfalls with evidence |

## Machine layout (Windows)

| Location | Contents |
| --- | --- |
| `D:\_Code\Krita\krita-src\` | Krita source at tag `v6.0.5`; the tool sources live in `plugins\tools\tool_samselect\` (copy them from `Tool-plugin\`) and `plugins\tools\CMakeLists.txt` carries `add_subdirectory( tool_samselect )` |
| `D:\_Code\Krita\dev\env611\` | Build dependencies: Qt 6.11.3 in `_install\` |
| `D:\_Code\Krita\dev\build611\` | CMake build tree (CMake 3.31.8 + Ninja + llvm-mingw clang); output `bin\kritatoolsamselect.dll` |
| `D:\ComfyUI_windows_portable\ComfyUI\custom_nodes\comfyui_sam2_interactive` | Junction to this repo's `comfyui_sam2_interactive\` |
| `%APPDATA%\krita\pykrita\sam2_select\` | Installed Krita plugin (loader + `lib\kritatoolsamselect.dll`); the `.desktop` file sits next to it |
| `%LOCALAPPDATA%\sam2_select\` | Shadow-copy cache the loader actually loads (`kritatoolsamselect-<sha1-12>.dll`) |
| `C:\Program Files\Krita (x64)\` | Official Krita 6.0.5 — the reference install for ABI/load checks |

## Hard rules

1. **One direct-on-canvas tool.** A single `KisTool` in `ToolBoxSection::Select`
   with priority 100, a monochrome 1-color SVG icon, no popup dialogs, no
   Python UI, no ctypes callbacks into Python.
2. **Interaction contract.** Plain click = immediate new point selection;
   plain hold-drag (≥ 6 view px, `kBoxDragThreshold`) = immediate new box
   selection; `Shift+Click` / `Shift+Drag` = expand (`+`); `Alt+Click` /
   right-click = shrink/subtract (`−`). Right-click arrives via a priority
   event filter on `KisInputManager` (the default profile binds it to "Show
   Popup Widget"); Shift/Ctrl arrive as alternate actions
   (`ChangeSize` / `SampleFgImage`).
3. **Zero ML dependencies in Krita.** All PyTorch/SAM2 work stays in ComfyUI
   (`sam2.1_hiera_large-fp16.safetensors`); the Krita side is one small DLL
   plus the loader, talking plain HTTP/JSON.
4. **The DLL is binary-locked to Krita 6.0.5 (Qt 6.11.3).** After any C++
   change always run, in this order: the strict clang++ check (0 warnings),
   `abi_check.py` (TOTAL MISSING: 0) and `load_test.py` (`LOADED OK`) —
   commands below. The loader itself refuses any other Krita version.
5. **Never kill Krita with unsaved documents.** For console smoke tests use
   file redirection, never pipes (a piped Krita console can deadlock its
   output); see `docs/PITFALLS.md` for verified build/test pitfalls.

## Fast build & verification

PowerShell, copy-paste ready. Rebuild the tool after every C++ change:

```powershell
# 1. Sync sources into the Krita build tree
Copy-Item D:\Coding\Krita\Krita-SamSelect-MM\Tool-plugin\* `
          D:\_Code\Krita\krita-src\plugins\tools\tool_samselect\ -Force

# 2. Incremental rebuild (output: build611\bin\kritatoolsamselect.dll)
cmake --build D:\_Code\Krita\dev\build611 --target kritatoolsamselect

# 3. Strict clang++ check — must exit 0 with no warnings
#    (reuses build611's compile_commands.json + 8 warning flags)
python D:\Coding\Krita\tmp\strict_samselect.py

# 4. ABI check against the installed Krita — must print TOTAL MISSING: 0
python D:\Coding\Krita\krita-clonestamp\tools\compat\abi_check.py `
    D:\_Code\Krita\dev\build611\bin\kritatoolsamselect.dll `
    "C:\Program Files\Krita (x64)\bin"

# 5. Load test in a neutral directory — must print LOADED OK
python D:\Coding\Krita\krita-clonestamp\tools\compat\load_test.py `
    D:\_Code\Krita\dev\build611\bin\kritatoolsamselect.dll `
    "C:\Program Files\Krita (x64)\bin"

# 6. Ship the DLL into the repo (loader shadow-copies it at runtime)
Copy-Item D:\_Code\Krita\dev\build611\bin\kritatoolsamselect.dll `
          D:\Coding\Krita\Krita-SamSelect-MM\plugin\sam2_select\lib\ -Force

# 7. Backend tests on the real GPU (CUDA_VISIBLE_DEVICES must be unset/empty)
Remove-Item Env:CUDA_VISIBLE_DEVICES -ErrorAction SilentlyContinue
D:\ComfyUI_windows_portable\python_embeded\python.exe `
    D:\Coding\Krita\Krita-SamSelect-MM\tests\test_backend.py
```

Notes:

- If CMake ever needs to **re-configure** `build611`, put
  `D:\_Code\Krita\dev\llvm-mingw\x86_64-w64-mingw32\bin` (and
  `...\llvm-mingw\bin`) on `PATH` first, or `qtpaths` fails with
  `0xc0000135` (`docs/PITFALLS.md`).
- `load_test.py`'s `libkritaui.dll -> <host exe>` line can be a probe
  artifact (the DLL may not statically import it); trust `LOADED OK` and the
  exit code, not that line.
- The backend tests need the SAM 2.1 checkpoint in
  `ComfyUI\models\sam2\` and a free GPU (they assert on real IoU values).

## Architecture quick reference

### `KisToolSamSelect.h/.cpp` — the tool

- **Input**: `beginPrimaryAction` handles plain click / hold-drag (box only
  after the 6-view-px threshold, else it degrades to a point) and Alt-click
  (negative point); `beginAlternateAction` maps Shift (`ChangeSize`) and Ctrl
  (`SampleFgImage`) to additive prompts; `eventFilter` (priority filter on
  `KisInputManager`, attached in `activate()`) turns right-click — including
  tablet right-press — into a negative point.
- **Keyboard**: `1`/`2`/`3` switch the cached multimask candidates
  instantaneously (no server round-trip); `Backspace` pops the last prompt
  and re-predicts; `Enter`/`Return` commits (clears markers, keeps the
  selection); `Escape` clears prompts, cached masks and cancels in-flight
  requests.
- **Networking** (`QNetworkAccessManager`, fully async): `POST
  /sam2_interactive/set_image` with the PNG of the merged projection or the
  active layer (`convertToQImage` at image bounds); re-encodes when the image,
  bounds or source mode change, or on HTTP 404 (session evicted). `POST
  /sam2_interactive/predict` with `session_id`, `points`, `labels`, optional
  `box`, `multimask_output: true`. Request coalescing: a prompt change during
  an in-flight request only sets `m_predictDirty`; the latest state fires when
  the reply lands, so stale responses can never pile up. Every handler
  compares the sender against `m_activeReply` and deletes mismatched replies,
  so closing the tool mid-request is safe.
- **Server URL**: `serverBaseUrl()` reads `server_url` from
  `%APPDATA%\krita\ai_diffusion\settings.json` (the file the AI Diffusion
  docker writes, trailing slashes stripped), fallback
  `http://192.168.188.114:8188`.
- **Selection application**: each candidate arrives as a base64 PNG mask
  (decoded to `Format_Grayscale8`, optional invert) → row-by-row
  `KisPixelSelection::writeBytes` at the image-bounds origin (Qt scanline
  padding stripped) → optional `KisFeatherSelectionFilter` (0–30 px) →
  `KisSelectionToolHelper::selectPixelSelection` with
  `SELECTION_REPLACE/ADD/SUBTRACT/INTERSECT` → real marching ants + undo.
- **Option widget** (`createOptionWidget()`): candidate buttons `1·score`
  /`2·score`/`3·score` (IoU scores, best auto-checked), `Replace`/`Add`/
  `Subtract`/`Intersect`, `Merged`/`Layer` source (switching clears the
  session), `Invert` checkbox, `Feather` spinbox (0–30 px), `Clear`,
  `Free VRAM` (POST `/unload`), one-line status label.

### `SamSelectToolPlugin.h/.cpp` — registration

- `KisToolSamSelectFactory` (`KoToolFactoryBase`): tool id
  `KritaShape/KisToolSamSelect`, section `ToolBoxSection::Select`, priority
  100, icon name `sam2_select`, activation shape `KRITA_TOOL_ACTIVATION_ID`.
- `registerSamSelectTool()` adds the factory to `KoToolRegistry` once.
- `injectToolboxAction()` appends the tool's `KoToolAction` to
  `KoToolManager::Private::toolActionList` (needs `KoToolManager_p.h`),
  duplicate-guarded — without it a tool registered after startup has no
  toolbox button (same approach as Acly's krita-vision-tools).
- Exported entry point: `extern "C" Q_DECL_EXPORT void load_samselect_plugin()`
  — **no arguments**, no callbacks; calls register + inject.
- Plugin metadata is compiled in from `kritatoolsamselect.json`
  (`K_PLUGIN_FACTORY_WITH_JSON`), so that file must sit next to the sources.

### `plugin/sam2_select/__init__.py` — the loader

- `Sam2SelectLoader(Extension)`: Windows-only check, then
  `Krita.instance().version()` must start with `SUPPORTED_VERSIONS = ("6.0.5",)`.
- Shadow-copies `lib/kritatoolsamselect.dll` to
  `%LOCALAPPDATA%\sam2_select\kritatoolsamselect-<sha1-12>.dll` (atomic
  tmp+rename, stale copies removed) so Windows file locks never block plugin
  updates; adds the DLL dir and the Krita exe dir via `os.add_dll_directory`
  + `PATH` (restored in `finally`), then `ctypes.CDLL(...)` and
  `lib.load_samselect_plugin()`. Any failure only prints to Krita's log
  (Settings > Tool Views > Enable Log Capture) — Krita never breaks.
- `setup()`/`createActions()` are no-ops: the tool lives in the toolbox only.

### `comfyui_sam2_interactive/` — the backend

- `__init__.py`: on import, if ComfyUI's `server` module is loaded, builds one
  `SAM2InteractiveEngine` and registers the routes on
  `PromptServer.instance.routes`. `NODE_CLASS_MAPPINGS` stays empty — HTTP
  only, no workflow nodes. Registration failure never breaks ComfyUI startup.
- `engine.py` (`SAM2InteractiveEngine`): lazy model load (architecture built
  on CPU, weights injected from safetensors, moved to CUDA; fp16 weights with
  bf16 autocast; CPU fp32 fallback on `torch.cuda.OutOfMemoryError`). LRU of
  **2** cached image sessions (`MAX_SESSIONS`), **180 s idle auto-unload**
  (`IDLE_UNLOAD_SECONDS`, releases model + `torch.cuda.empty_cache()` +
  ComfyUI `soft_empty_cache()`), all GPU state behind an `RLock`, inference
  under `torch.inference_mode()`. Model dir: `folder_paths.models_dir/sam2`
  (fallback `D:\ComfyUI_windows_portable\ComfyUI\models\sam2`), default model
  `sam2.1_hiera_large-fp16.safetensors`.
- `routes.py`: `register_routes(app_or_routes, engine)` works on both an
  `aiohttp.web.Application` (tests) and ComfyUI's `RouteTableDef`; every GPU
  call runs in the default thread pool behind an `asyncio.Lock` so the event
  loop never blocks.

Endpoints (all under `/sam2_interactive`):

| Method | Path | Request | Response (200) |
| --- | --- | --- | --- |
| GET | `/health` | — | `{ok, loaded, model, available_models, sessions, device, vram_allocated_mb}` |
| POST | `/set_image` | raw image body, or multipart field `image`, or JSON `{image_base64}`; optional `?model=<file>` | `{session_id, width, height, model, device, encode_ms}` |
| POST | `/predict` | JSON `{session_id, points?, labels?, box?, multimask_output?}` — `points` = `[x, y]` image pixels, `labels` = 1/0 same length, `box` = `[x0, y0, x1, y1]`; at least one point or a box required | `{session_id, width, height, best_index, scores, masks_png_b64, predict_ms}` |
| POST | `/unload` | — | `{unloaded: true}` |

Errors are `{"error": "<message>"}` with 400 (bad input), 404 (unknown or
evicted `session_id` — the tool then re-encodes automatically) and 500
(unexpected). `masks_png_b64` are 0/255 8-bit grayscale PNGs in SAM 2
multimask order; `scores` are per-mask IoU predictions and `best_index` their
argmax.