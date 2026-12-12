# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for BidGuard zero-dependency Windows --onedir distribution."""

import os
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve().parent
FRONTEND_DIST = ROOT / "frontend" / "dist"
if not (FRONTEND_DIST / "index.html").exists():
    raise SystemExit("frontend/dist/index.html missing — run 'cd frontend && npm run build' before PyInstaller.")

icon_path = ROOT / "build" / "bidguard.ico"

pymupdf_datas, pymupdf_binaries, pymupdf_hidden = collect_all("pymupdf")
pil_datas, pil_binaries, pil_hidden = collect_all("PIL")

datas = [
    (str(FRONTEND_DIST), "frontend/dist"),
    *collect_data_files("docx"),
    *collect_data_files("certifi"),
    *pymupdf_datas,
    *pil_datas,
]
if icon_path.exists():
    datas.append((str(icon_path), "."))

binaries = [
    *pymupdf_binaries,
    *pil_binaries,
]

# Bundle Visual C++ runtime DLLs on Windows so clean machines without VC++ Redistributable launch cleanly
if sys.platform == "win32":
    vc_search_dirs = [
        Path(sys.executable).resolve().parent,
        Path(sys.base_prefix).resolve(),
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32",
    ]
    for dll_name in ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll"):
        for search_dir in vc_search_dirs:
            candidate = search_dir / dll_name
            if candidate.is_file():
                binaries.append((str(candidate), "."))
                break

hiddenimports = [
    *collect_submodules("backend"),
    *collect_submodules("uvicorn"),
    *pymupdf_hidden,
    *pil_hidden,
    "anyio._backends._asyncio",
    "certifi",
    "multipart",
    "python_multipart",
    "httpx",
    "openai",
    "lxml.etree",
    "lxml._elementpath",
    "openpyxl",
    "PIL.Image",
    "PIL.JpegImagePlugin",
    "PIL.PngImagePlugin",
    "PIL.WebPImagePlugin",
    "tkinter",
    "tkinter.ttk",
]

a = Analysis(
    [str(ROOT / "launcher.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "_pytest"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="BidGuard",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(icon_path) if icon_path.exists() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="BidGuard",
)
