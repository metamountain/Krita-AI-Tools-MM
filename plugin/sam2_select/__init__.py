# SPDX-FileCopyrightText: 2026 metamountain <mail@metamountain.net>
# SPDX-License-Identifier: GPL-2.0-or-later
"""SAM 2.1 Large Select - native tool loader.

Not a Python tool itself: it loads the native SAM 2.1 selection tool
(lib/kritatoolsamselect.dll), which works directly on the Krita canvas -
point/box prompts, real marching-ants selection, no dialogs, no ctypes
callbacks into Python. Same distribution model as Acly's krita-vision-tools.
"""
import ctypes
import hashlib
import os
import sys
from pathlib import Path

from krita import Extension, Krita

# The DLL is binary-locked to the Krita build it was compiled against.
SUPPORTED_VERSIONS = ("6.0.5",)
DLL_NAME = "kritatoolsamselect.dll"


def _warn(text):
    # Printed to Krita's log (Settings > Tool Views > Enable Log Capture).
    print(f"[sam2_select] {text}")


def _shadow_copy(lib_file):
    """Copy the DLL to a per-content cache file and return its path.

    Windows locks a loaded DLL. Loading from %LOCALAPPDATA% keeps the plugin
    folder replaceable (updates while Krita runs) and lets stale copies of
    older DLL versions be cleaned up automatically.
    """
    data = lib_file.read_bytes()
    digest = hashlib.sha1(data).hexdigest()[:12]
    cache = Path(os.environ.get("LOCALAPPDATA", str(lib_file.parent))) / "sam2_select"
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / f"kritatoolsamselect-{digest}.dll"
    if not target.exists():
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, target)
    for old in cache.glob("kritatoolsamselect-*.dll"):
        if old != target:
            try:
                old.unlink()
            except OSError:
                pass  # still loaded by another Krita instance
    return target


class Sam2SelectLoader(Extension):
    def __init__(self, parent):
        super().__init__(parent)
        if sys.platform not in ("win32", "cygwin", "msys"):
            _warn("This build of the SAM 2.1 Select tool is for Windows only.")
            return
        version = Krita.instance().version()
        if not version.startswith(SUPPORTED_VERSIONS):
            _warn(f"This build of the SAM 2.1 Select tool is for Krita "
                  f"{', '.join(SUPPORTED_VERSIONS)} only, but this is Krita "
                  f"{version}. The tool was not loaded.")
            return
        lib_file = Path(__file__).parent / "lib" / DLL_NAME
        if not lib_file.is_file():
            _warn(f"{lib_file} is missing; the tool was not loaded.")
            return
        try:
            load_path = _shadow_copy(lib_file)
        except OSError as e:
            _warn(f"Failed to prepare {lib_file}: {e}")
            return
        # Dependencies (libkritaui.dll, Qt, ...) live next to krita.exe and
        # are already loaded; keep them findable while the DLL resolves its
        # imports, then restore the environment.
        lib_dir = str(lib_file.parent)
        exe_dir = str(Path(sys.executable).parent)
        prev_path = os.environ.get("PATH", "")
        added_dirs = []
        try:
            if hasattr(os, "add_dll_directory"):
                for d in (lib_dir, exe_dir):
                    try:
                        added_dirs.append(os.add_dll_directory(d))
                    except OSError:
                        pass
            os.environ["PATH"] = os.pathsep.join([lib_dir, exe_dir, prev_path])
            lib = ctypes.CDLL(str(load_path))
            lib.load_samselect_plugin()
        except (OSError, AttributeError) as e:
            _warn(f"Failed to load {lib_file}: {e}")
        finally:
            os.environ["PATH"] = prev_path
            for handle in added_dirs:
                try:
                    handle.close()
                except OSError:
                    pass

    def setup(self):
        pass

    def createActions(self, window):
        pass  # no menu actions: the tool lives in the toolbox Selections section


Krita.instance().addExtension(Sam2SelectLoader(Krita.instance()))