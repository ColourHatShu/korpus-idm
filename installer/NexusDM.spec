# -*- mode: python ; coding: utf-8 -*-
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
    [r'C:\Code\IDM-Clone\run_idm.py'],
    pathex=[r'C:\Code\IDM-Clone'],
    binaries=ejs_bins,
    datas=ejs_datas,
    hiddenimports=yt_hidden + ejs_hidden + ['win32com', 'winreg'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

a_host = Analysis(
    [r'C:\Code\IDM-Clone\run_host.py'],
    pathex=[r'C:\Code\IDM-Clone'],
    binaries=[],
    datas=[],
    hiddenimports=['winreg', 'win32com.client', 'pythoncom'],
    hookspath=[],
    hooksconfig={},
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
    icon=r'C:\Code\IDM-Clone\installer\nexusdm.ico',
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
    icon=r'C:\Code\IDM-Clone\installer\nexusdm.ico',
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
