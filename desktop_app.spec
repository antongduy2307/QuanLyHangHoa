# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_submodules

block_cipher = None

hiddenimports = sorted(
    set(
        collect_submodules("modules")
        + collect_submodules("shell")
        # psycopg loads its C implementation (psycopg_binary) dynamically, so name it.
        # psycopg_binary cannot be imported on its own, so collect_submodules() fails on it;
        # its libpq/libssl DLLs (psycopg_binary.libs) are picked up by the binary analysis.
        + collect_submodules("psycopg")
        + ["psycopg_binary", "psycopg_binary.pq", "psycopg_binary._psycopg"]
        + [
            "modules.inventory",
            "modules.sales",
            "modules.customer",
            "modules.reporting",
            "modules.returns",
        ]
    )
)


a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tests"],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="QuanLyHangHoa",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="QuanLyHangHoa",
)
