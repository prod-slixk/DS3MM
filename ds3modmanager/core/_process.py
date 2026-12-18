"""Starting other programs from this app, also from the PyInstaller build."""
from __future__ import annotations

import ctypes
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager


def external_environment() -> dict[str, str]:
    """Our environment minus what a PyInstaller build adds, so another program starts as it normally would.

    ``PYINSTALLER_RESET_ENVIRONMENT=1`` makes a PyInstaller-built program start as a fresh instance,
    PyInstaller's private ``_PYI_*`` variables are dropped, and ``PATH`` entries inside our bundle go.
    """
    env = dict(os.environ)
    if not getattr(sys, "frozen", False):
        return env
    env = {k: v for k, v in env.items() if not k.upper().startswith("_PYI_")}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle and env.get("PATH"):
        root = os.path.normcase(os.path.abspath(bundle)).rstrip("\\/")
        kept = [p for p in env["PATH"].split(os.pathsep)
                if p and not (os.path.normcase(os.path.abspath(p)) + os.sep).startswith(root + os.sep)]
        env["PATH"] = os.pathsep.join(kept)
    return env


@contextmanager
def standard_dll_search() -> Iterator[None]:
    """In a PyInstaller build, undo its ``SetDllDirectoryW`` while a child starts (children inherit it).

    The previous DLL directory is put back afterwards, so this app keeps loading its own DLLs.
    """
    if not getattr(sys, "frozen", False) or os.name != "nt":
        yield
        return
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetDllDirectoryW.argtypes = [wintypes.DWORD, wintypes.LPWSTR]
    kernel32.GetDllDirectoryW.restype = wintypes.DWORD
    kernel32.SetDllDirectoryW.argtypes = [wintypes.LPCWSTR]
    kernel32.SetDllDirectoryW.restype = wintypes.BOOL
    buffer = ctypes.create_unicode_buffer(32768)
    length = kernel32.GetDllDirectoryW(len(buffer), buffer)
    previous = buffer.value if 0 < length < len(buffer) else None
    kernel32.SetDllDirectoryW(None)
    try:
        yield
    finally:
        if previous:
            kernel32.SetDllDirectoryW(previous)
