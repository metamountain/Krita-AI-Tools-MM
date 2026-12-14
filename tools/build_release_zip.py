"""Build a Krita 6.0.5-compatible plugin ZIP for Tools -> Scripts -> Import Python Plugin from File.

Writes explicit directory entries (required by Krita's plugin_importer.py) and
excludes __pycache__ / *.pyc files.
"""

from __future__ import annotations

import hashlib
import os
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = ROOT / "plugin"
INCLUDE_FILES = [
    "sam2_select.desktop",
    "sam2_select/__init__.py",
    "sam2_select/manual.html",
    "sam2_select/sam2_select.svg",
    "sam2_select/lib/kritatoolsamselect.dll",
]
DIR_ENTRIES = [
    "sam2_select/",
    "sam2_select/lib/",
]


def build_zip(out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for d in DIR_ENTRIES:
            zf.writestr(zipfile.ZipInfo(d), b"")
        for rel in INCLUDE_FILES:
            src = PLUGIN_DIR / rel
            if not src.is_file():
                raise FileNotFoundError(f"Missing required plugin file: {src}")
            zf.write(src, arcname=rel)
    sha = hashlib.sha256(out_path.read_bytes()).hexdigest()
    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"Built {out_path} ({size_mb:.2f} MB) SHA256={sha}")


if __name__ == "__main__":
    version = sys.argv[1] if len(sys.argv) > 1 else "v1.0.0"
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(
        rf"D:\Coding\Krita\tmp\Krita-AI-Tools-MM-{version}-krita6.0.5-win64.zip"
    )
    build_zip(out)
