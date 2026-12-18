# PyInstaller spec for DS3 Mod Manager (v1.1, optional).  Build with:  pyinstaller ds3modmanager.spec
# Windowed one-folder build. Built and launched on Windows 11 (Python 3.12, PySide6 6.12, PyInstaller 6.22).
# The entry script is the launcher run_ds3modmanager.py, not ds3modmanager/app.py: frozen as a top-level script,
# app.py's relative imports fail ("no known parent package"), so the launcher imports it as part of the package.

a = Analysis(
    ["run_ds3modmanager.py"],
    pathex=["."],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="DS3ModManager",
    console=False,
    icon="assets/ds3modmanager.ico",
    debug=False,
    strip=False,
    upx=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="DS3ModManager",
)
