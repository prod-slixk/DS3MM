"""core.secrets: DPAPI wrapping with a fake backend, plus one real Windows round trip (never a real API key)."""
from __future__ import annotations

import base64
import os
import traceback

import pytest

from ds3modmanager.core import secrets
from ds3modmanager.core.secrets import APP_ENTROPY, SecretError, protect_text, unprotect_text

SECRET = "not-a-real-key-0123456789"


class FakeDpapi:
    """Reversible 'encryption' that also checks the entropy is passed through."""

    def __init__(self) -> None:
        self.entropies: list[bytes] = []

    def protect(self, data: bytes, entropy: bytes) -> bytes:
        self.entropies.append(entropy)
        return b"FAKE" + bytes(b ^ 0x5A for b in data)

    def unprotect(self, blob: bytes, entropy: bytes) -> bytes:
        self.entropies.append(entropy)
        if not blob.startswith(b"FAKE"):
            raise SecretError("Windows could not process the protected data (error 13).")
        return bytes(b ^ 0x5A for b in blob[4:])


class ExplodingDpapi:
    def protect(self, data: bytes, entropy: bytes) -> bytes:
        raise RuntimeError(f"boom {data!r}")  # a careless backend that echoes the input

    def unprotect(self, blob: bytes, entropy: bytes) -> bytes:
        raise RuntimeError(f"boom {blob!r}")


def test_round_trip_with_fake_backend_uses_app_entropy() -> None:
    fake = FakeDpapi()
    blob = protect_text(SECRET, backend=fake)
    assert SECRET not in blob
    base64.b64decode(blob, validate=True)
    assert unprotect_text(blob, backend=fake) == SECRET
    assert fake.entropies == [APP_ENTROPY, APP_ENTROPY]


def test_unicode_round_trip() -> None:
    fake = FakeDpapi()
    assert unprotect_text(protect_text("ключ-✓", backend=fake), backend=fake) == "ключ-✓"


@pytest.mark.parametrize("bad", ["", None, 5, "x" * 5000])
def test_protect_rejects_bad_input(bad) -> None:
    with pytest.raises(SecretError):
        protect_text(bad, backend=FakeDpapi())


@pytest.mark.parametrize("bad", ["", "   ", "not base64!!", None, "é", base64.b64encode(b"other").decode()])
def test_unprotect_rejects_damaged_blobs(bad) -> None:
    with pytest.raises(SecretError):
        unprotect_text(bad, backend=FakeDpapi())


def test_backend_errors_never_leak_the_secret() -> None:
    with pytest.raises(SecretError) as info:
        protect_text(SECRET, backend=ExplodingDpapi())
    rendered = "".join(traceback.format_exception(info.value))
    assert SECRET not in rendered
    blob = protect_text(SECRET, backend=FakeDpapi())
    with pytest.raises(SecretError) as info:
        unprotect_text(blob, backend=ExplodingDpapi())
    assert SECRET not in "".join(traceback.format_exception(info.value))


def test_non_utf8_plaintext_is_reported_as_damaged() -> None:
    class Garbage(FakeDpapi):
        def unprotect(self, blob: bytes, entropy: bytes) -> bytes:
            return b"\xff\xfe"

    with pytest.raises(SecretError, match="damaged"):
        unprotect_text(base64.b64encode(b"x").decode(), backend=Garbage())


@pytest.mark.skipif(os.name == "nt", reason="non-Windows behaviour")
def test_default_backend_refuses_off_windows() -> None:
    with pytest.raises(SecretError, match="Windows"):
        protect_text(SECRET)


@pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
def test_real_dpapi_round_trip() -> None:
    blob = protect_text(SECRET)
    assert SECRET not in blob
    assert unprotect_text(blob) == SECRET


@pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
def test_real_dpapi_rejects_a_tampered_blob() -> None:
    raw = bytearray(base64.b64decode(protect_text(SECRET)))
    raw[-1] ^= 0xFF
    with pytest.raises(SecretError):
        unprotect_text(base64.b64encode(bytes(raw)).decode())


@pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
def test_real_dpapi_entropy_is_required() -> None:
    backend = secrets.WindowsDpapi()
    blob = backend.protect(SECRET.encode(), APP_ENTROPY)
    with pytest.raises(SecretError):
        backend.unprotect(blob, b"some other app")
