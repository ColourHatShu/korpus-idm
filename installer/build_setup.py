"""Build script: generates .ico, builds PyInstaller binaries, bundles extension + ffmpeg, compiles Inno Setup."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
INSTALLER_DIR = ROOT / "installer"
DIST_DIR = ROOT / "dist"
BUILD_DIR = ROOT / "build"
BUNDLE_DIR = DIST_DIR / "NexusDM"


def generate_ico(out_path: Path) -> None:
    sys.path.insert(0, str(ROOT))
    from idm_clone.ui.theme import render_brand_qimage

    # Render supersampled 1024px HD vector master via Qt QPainter (zero jaggy diagonals),
    # then save from largest master so Pillow preserves all 7 sizes cleanly up to 256x256.
    qimg = render_brand_qimage(1024)
    buf = bytes(qimg.constBits())
    master = Image.frombytes("RGBA", (1024, 1024), buf)
    ico_sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)]
    master.save(out_path, format="ICO", sizes=ico_sizes)
    print(f"Generated HD multi-size icon ({len(ico_sizes)} layers up to 256x256): {out_path}")

    # Also keep Chrome extension PNG icons crisp & synchronized
    ext_icons = ROOT / "extension" / "icons"
    if ext_icons.is_dir():
        for sz in (16, 48, 128):
            q_ext = render_brand_qimage(sz * 4)
            pil_ext = Image.frombytes("RGBA", (sz * 4, sz * 4), bytes(q_ext.constBits())).resize(
                (sz, sz), Image.Resampling.LANCZOS
            )
            pil_ext.save(ext_icons / f"icon-{sz}.png", format="PNG")


def write_pyinstaller_spec(spec_path: Path, ico_path: Path) -> None:
    spec_text = f"""# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all, collect_submodules

yt_hidden = collect_submodules('yt_dlp')
ejs_datas, ejs_bins, ejs_hidden = collect_all('yt_dlp_ejs')
excludes = [
    'PySide6.QtWebEngineCore',
    'PySide6.QtWebEngineWidgets',
    'PySide6.QtWebEngineQuick',
    'PySide6.QtPdf',
    'PySide6.QtPdfWidgets',
    'PySide6.Qt3DCore',
    'PySide6.Qt3DRender',
    'PySide6.QtQuick',
    'PySide6.QtQml',
    'PySide6.QtMultimedia',
    'torch',
    'numpy',
    'tkinter',
]

a_gui = Analysis(
    [r'{ROOT / "run_idm.py"}'],
    pathex=[r'{ROOT}'],
    binaries=ejs_bins,
    datas=ejs_datas,
    hiddenimports=yt_hidden + ejs_hidden + ['win32com', 'winreg'],
    hookspath=[],
    hooksconfig={{}},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

a_host = Analysis(
    [r'{ROOT / "run_host.py"}'],
    pathex=[r'{ROOT}'],
    binaries=[],
    datas=[],
    hiddenimports=['winreg', 'win32com.client', 'pythoncom'],
    hookspath=[],
    hooksconfig={{}},
    runtime_hooks=[],
    excludes=excludes + ['PySide6'],
    noarchive=False,
)

pyz_gui = PYZ(a_gui.pure)
exe_gui = EXE(
    pyz_gui,
    a_gui.scripts,
    [],
    exclude_binaries=True,
    name='NexusDM',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=r'{ico_path}',
)

pyz_host = PYZ(a_host.pure)
exe_host = EXE(
    pyz_host,
    a_host.scripts,
    [],
    exclude_binaries=True,
    name='NexusDMHost',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon=r'{ico_path}',
)

coll = COLLECT(
    exe_gui,
    a_gui.binaries,
    a_gui.datas,
    exe_host,
    a_host.binaries,
    a_host.datas,
    strip=False,
    upx=False,
    name='NexusDM',
)
"""
    spec_path.write_text(spec_text, encoding="utf-8")
    print(f"Wrote PyInstaller spec: {spec_path}")


def find_iscc() -> Path:
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Inno Setup 6" / "ISCC.exe",
        Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
        Path(r"C:\Program Files\Inno Setup 6\ISCC.exe"),
    ]
    for c in candidates:
        if c.is_file():
            return c
    found = shutil.which("iscc")
    if found:
        return Path(found)
    raise FileNotFoundError("Inno Setup 6 ISCC.exe not found.")


def main() -> int:
    ico_path = INSTALLER_DIR / "nexusdm.ico"
    spec_path = INSTALLER_DIR / "NexusDM.spec"

    generate_ico(ico_path)
    write_pyinstaller_spec(spec_path, ico_path)

    if BUNDLE_DIR.exists():
        shutil.rmtree(BUNDLE_DIR)
    if BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR)

    print("Running PyInstaller...")
    subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--noconfirm", str(spec_path)],
        cwd=str(ROOT),
        check=True,
    )

    # Copy extension/ folder into dist/NexusDM/extension
    ext_dst = BUNDLE_DIR / "extension"
    if ext_dst.exists():
        shutil.rmtree(ext_dst)
    shutil.copytree(ROOT / "extension", ext_dst)
    print(f"Bundled extension -> {ext_dst}")

    # Copy ffmpeg.exe into dist/NexusDM/ffmpeg.exe if present on host
    sys.path.insert(0, str(ROOT))
    from idm_clone.media_engine import find_ffmpeg

    ffmpeg_src = find_ffmpeg()
    if ffmpeg_src and Path(ffmpeg_src).exists():
        shutil.copy2(ffmpeg_src, BUNDLE_DIR / "ffmpeg.exe")
        print(f"Bundled ffmpeg.exe -> {BUNDLE_DIR / 'ffmpeg.exe'}")

    qjs_src = INSTALLER_DIR / "qjs.exe"
    if qjs_src.is_file():
        shutil.copy2(qjs_src, BUNDLE_DIR / "qjs.exe")
        print(f"Bundled qjs.exe -> {BUNDLE_DIR / 'qjs.exe'}")

    # Compile Inno Setup installer (single source of truth version from idm_clone.__version__)
    from idm_clone import __version__

    iscc = find_iscc()
    iss_path = INSTALLER_DIR / "NexusDM.iss"
    print(f"Running Inno Setup compiler: {iscc} (version {__version__})")
    subprocess.run([str(iscc), f"/DMyAppVersion={__version__}", str(iss_path)], cwd=str(INSTALLER_DIR), check=True)

    setup_exe = DIST_DIR / f"KorpusIDM-Setup-{__version__}.exe"
    assert setup_exe.exists(), f"Expected installer missing: {setup_exe}"
    print(f"SUCCESS: Built installer at {setup_exe} ({setup_exe.stat().st_size / (1024*1024):.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
