# -*- mode: python ; coding: utf-8 -*-
# Build a standalone executable or onedir bundle (Linux or Windows):
#   One-file portable:   pyinstaller packaging/live_debug.spec
#   One-dir (installer): set LIVE_DEBUG_ONEDIR=1 && pyinstaller packaging/live_debug.spec
# Requires: pip install pyinstaller pylink-square
# On Windows, SEGGER J-Link Pack must be installed on the target PC (or place
# JLink_x64.dll next to the .exe or set JLINK_LIB_PATH).

import os
import sys

block_cipher = None

_spec_dir = os.path.dirname(os.path.abspath(SPEC)) if "SPEC" in globals() else os.path.abspath("packaging")
_root_dir = os.path.dirname(_spec_dir)
_ico_path = os.path.join(_root_dir, "assets", "icon.ico")
_png_path = os.path.join(_root_dir, "assets", "icon.png")
_onedir = str(os.environ.get("LIVE_DEBUG_ONEDIR", "")).strip().lower() in ("1", "true", "yes")

if sys.platform.startswith("win"):
    if os.path.isfile(_ico_path):
        _exe_icon = _ico_path
    else:
        try:
            import PIL  # noqa: F401
            _exe_icon = _png_path if os.path.isfile(_png_path) else None
        except ImportError:
            _exe_icon = None
else:
    _exe_icon = _png_path if os.path.isfile(_png_path) else None

a = Analysis(
    ["../main.py"],
    pathex=[".."],
    binaries=[],
    datas=[("../assets", "assets")],
    hiddenimports=[
        "pylink",
        "elftools",
        "scipy.spatial.transform",
        "PySide6",
        "live_debug.updater",
    ],
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib"],
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

if _onedir:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="live-debug",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=True,
        console=False,
        icon=_exe_icon,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=True,
        upx_exclude=[],
        name="live-debug",
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="live-debug",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=True,
        console=False,          # GUI app: no console window
        icon=_exe_icon,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
