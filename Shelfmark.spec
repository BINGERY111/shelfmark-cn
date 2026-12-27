# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification for building standalone single-file Shelfmark.exe."""

import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

def _walk_package_modules(pkg_root: Path, pkg_name: str) -> list[str]:
    mods: list[str] = [pkg_name]
    for py_file in pkg_root.rglob("*.py"):
        rel = py_file.relative_to(pkg_root).with_suffix("")
        parts = list(rel.parts)
        if parts and parts[-1] == "__init__":
            parts = parts[:-1]
        if any(part.startswith(".") or part == "__pycache__" for part in parts):
            continue
        mod = ".".join([pkg_name, *parts]) if parts else pkg_name
        mods.append(mod)
    return sorted(set(mods))

hiddenimports = []
hiddenimports += _walk_package_modules(ROOT / "shelfmark", "shelfmark")
hiddenimports += [
    "engineio.async_drivers.threading",
    "flask_socketio",
    "socketio",
    "engineio",
    "simple_websocket",
    "wsproto",
    "werkzeug.middleware.proxy_fix",
    "dns",
    "dns.resolver",
    "dns.rdatatype",
    "dns.message",
    "socks",
    "socksio",
    "httpx",
    "httpcore",
    "h2",
    "hpack",
    "hyperframe",
    "bs4",
    "rarfile",
    "defusedxml",
    "authlib",
    "joserfc",
    "cryptography",
    "psutil",
    "tqdm",
    "certifi",
    "publicsuffixlist",
    "emoji",
]
# Collect dynamic submodules of key networking / websocket libraries
for pkg in ("dns", "simple_websocket", "wsproto", "httpx", "httpcore", "authlib", "joserfc"):
    try:
        hiddenimports += collect_submodules(pkg)
    except Exception:
        pass

datas = [
    (str(ROOT / "frontend-dist"), "frontend-dist"),
    (str(ROOT / "data" / "book-languages.json"), "data"),
    (str(ROOT / "tools" / "libtorrent" / "lt_worker.exe"), "tools/libtorrent"),
    (str(ROOT / "LICENSE"), "."),
    (str(ROOT / "LICENSE-UPSTREAM"), "."),
]
for pkg in ("certifi", "publicsuffixlist", "emoji"):
    try:
        datas += collect_data_files(pkg)
    except Exception:
        pass

excludes = [
    "pytest",
    "seleniumbase",
    "pyvirtualdisplay",
    "pyautogui",
    "tkinter",
    "unittest",
    "matplotlib",
    "numpy",
    "scipy",
    "PyQt5",
    "PyQt6",
    "PySide2",
    "PySide6",
    "IPython",
]

a = Analysis(
    [str(ROOT / "desktop_entry.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=1,
)

pyz = PYZ(a.pure)

icon_path = ROOT / "frontend-dist" / "favicon.ico"

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="Shelfmark",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(icon_path) if icon_path.is_file() else None,
)
