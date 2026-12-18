# PyInstaller spec for DS3 Mod Manager (v1.1, optional).  Build with:  pyinstaller ds3modmanager.spec
# Windowed one-folder build. Not yet tested on a real Windows machine.

a = Analysis(
    ["ds3modmanager/app.py"],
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
