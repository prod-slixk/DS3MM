"""Encrypt small secrets (the Nexus API key) for the current Windows user with DPAPI.

Pure Python (no Qt): ``CryptProtectData`` / ``CryptUnprotectData`` from ``crypt32`` through
``ctypes``, CurrentUser scope (only the same Windows account can decrypt), a fixed app-specific
entropy, and base64 text so the blob can live in ``settings.json``. Error messages never contain the
secret or the blob. The backend is injectable so tests never depend on the platform.
"""
from __future__ import annotations

import base64
import binascii
import ctypes
import os
from typing import Protocol

APP_ENTROPY = b"DS3ModManager/nexus-api-key/v1"
_DESCRIPTION = "DS3 Mod Manager"
_MAX_SECRET_CHARS = 4096
_MAX_BLOB_CHARS = 64 * 1024
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


class SecretError(Exception):
    """A secret could not be encrypted or decrypted (the message never contains the secret)."""


class DpapiBackend(Protocol):
    """Encrypts and decrypts raw bytes. Implementations raise :class:`SecretError` on failure."""

    def protect(self, data: bytes, entropy: bytes) -> bytes: ...

    def unprotect(self, blob: bytes, entropy: bytes) -> bytes: ...


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob_from(buffer: ctypes.Array) -> _DataBlob:
    return _DataBlob(len(buffer), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))


class WindowsDpapi:
    """The real DPAPI through ``crypt32.dll``. CurrentUser scope, no UI. Windows only."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise SecretError("Encrypted storage of the API key is only available on Windows.")
        from ctypes import wintypes

        self._crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        pblob = ctypes.POINTER(_DataBlob)
        for name in ("CryptProtectData", "CryptUnprotectData"):
            func = getattr(self._crypt32, name)
            func.argtypes = [pblob, ctypes.c_void_p, pblob, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, pblob]
            func.restype = wintypes.BOOL
        self._kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        self._kernel32.LocalFree.restype = ctypes.c_void_p

    def _call(self, func, data: bytes, entropy: bytes, description: str | None) -> bytes:
        in_buf = ctypes.create_string_buffer(data, len(data))
        ent_buf = ctypes.create_string_buffer(entropy, len(entropy))
        in_blob, ent_blob, out_blob = _blob_from(in_buf), _blob_from(ent_buf), _DataBlob()
        desc = ctypes.c_wchar_p(description) if description is not None else None
        try:
            ok = func(ctypes.byref(in_blob), desc, ctypes.byref(ent_blob), None, None,
                      _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob))
            if not ok:
                raise SecretError(f"Windows could not process the protected data (error {ctypes.get_last_error()}).")
            try:
                return ctypes.string_at(out_blob.pbData, out_blob.cbData)
            finally:
                ctypes.memset(out_blob.pbData, 0, out_blob.cbData)
                self._kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))
        finally:
            ctypes.memset(in_buf, 0, len(data))

    def protect(self, data: bytes, entropy: bytes) -> bytes:
        return self._call(self._crypt32.CryptProtectData, data, entropy, _DESCRIPTION)

    def unprotect(self, blob: bytes, entropy: bytes) -> bytes:
        return self._call(self._crypt32.CryptUnprotectData, blob, entropy, None)


def default_backend() -> DpapiBackend:
    """The Windows DPAPI backend; raises :class:`SecretError` on other platforms."""
    return WindowsDpapi()


def protect_text(text: str, *, backend: DpapiBackend | None = None) -> str:
    """Encrypt ``text`` for the current Windows user; returns base64 ASCII for ``settings.json``."""
    if not isinstance(text, str) or not text or len(text) > _MAX_SECRET_CHARS:
        raise SecretError("The secret must be a non-empty string of reasonable length.")
    try:
        blob = (backend or default_backend()).protect(text.encode("utf-8"), APP_ENTROPY)
    except SecretError:
        raise
    except Exception as exc:  # a backend failure must never echo the input
        raise SecretError(f"Encrypting the secret failed ({type(exc).__name__}).") from None
    if not isinstance(blob, bytes) or not blob:
        raise SecretError("Encrypting the secret produced no data.")
    return base64.b64encode(blob).decode("ascii")


def unprotect_text(blob_b64: str, *, backend: DpapiBackend | None = None) -> str:
    """Decrypt a value made by :func:`protect_text` (same Windows user only)."""
    if not isinstance(blob_b64, str) or not blob_b64.strip() or len(blob_b64) > _MAX_BLOB_CHARS:
        raise SecretError("The saved secret is missing or damaged.")
    try:
        blob = base64.b64decode(blob_b64.strip().encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError):
        raise SecretError("The saved secret is damaged.") from None
    try:
        data = (backend or default_backend()).unprotect(blob, APP_ENTROPY)
    except SecretError:
        raise
    except Exception as exc:
        raise SecretError(f"Decrypting the secret failed ({type(exc).__name__}).") from None
    try:
        text = data.decode("utf-8")
    except (UnicodeDecodeError, AttributeError):
        raise SecretError("The saved secret is damaged.") from None
    if not text:
        raise SecretError("The saved secret is empty.")
    return text
