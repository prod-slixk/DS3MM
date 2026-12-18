"""Stream one mod file from the Nexus Mods CDN to disk.

Pure Python (no Qt), ``urllib`` only. Only ``https`` URLs on ``nexusmods.com`` / ``nexus-cdn.com``
(or a subdomain) are fetched, and redirects are followed only within that allowlist. Data goes to
``<dest>.part``, which is fsynced and renamed into place only when the whole file has arrived; on any
failure or cancel the ``.part`` file is removed. Free disk space is checked first, and the number of
bytes received is capped (a hard 64 GiB, and the advertised size plus 10 % + 16 MiB when it is known).
No API key or cookie is ever sent to the CDN.
"""
from __future__ import annotations

import http.client
import os
import shutil
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import __version__
from .nexus import (
    APP_NAME,
    USER_AGENT,
    _as_int,
    download_url_host,
    is_allowed_download_url,
    normalize_download_url,
)

HARD_MAX_BYTES = 64 * 1024**3
SIZE_SLACK_RATIO = 1.10
SIZE_SLACK_BYTES = 16 * 1024**2
DISK_MARGIN_BYTES = 256 * 1024**2
CHUNK_SIZE = 1024 * 1024
TIMEOUT_SECONDS = 60.0
MAX_REDIRECTS = 5

Transport = Callable[[urllib.request.Request, float], Any]
Progress = Callable[[int, "int | None"], None]
DiskFree = Callable[[Path], int]


class DownloadError(Exception):
    """A download failed or was refused; no partial file is left behind. ``retryable``: another URL may work."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class DownloadCancelled(DownloadError):
    """The download was cancelled by the user; the partial file was removed."""


@dataclass(frozen=True)
class DownloadResult:
    path: Path
    size: int


def size_limit(expected_size: int | None, max_bytes: int = HARD_MAX_BYTES) -> int:
    """Most bytes accepted: ``max_bytes``, and at most ``expected_size`` * 1.10 + 16 MiB when it is known."""
    limit = min(max_bytes, HARD_MAX_BYTES)
    if expected_size is not None and expected_size > 0:
        limit = min(limit, int(expected_size * SIZE_SLACK_RATIO) + SIZE_SLACK_BYTES)
    return limit


def disk_free_bytes(path: Path) -> int:
    """Free bytes on the volume holding ``path`` (or its nearest existing parent)."""
    probe = Path(path)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return shutil.disk_usage(probe).free


def _gib(n: int) -> str:
    return f"{n / 1024**3:.1f} GB"


def check_free_space(folder: Path, needed: int, disk_free: DiskFree | None = None) -> None:
    """Raise :class:`DownloadError` unless ``folder``'s volume has ``needed`` bytes plus a safety margin free."""
    try:
        free = (disk_free or disk_free_bytes)(folder)
    except OSError as exc:
        raise DownloadError(f"Could not check the free disk space in {folder}: {exc.strerror or exc}") from None
    if free < needed + DISK_MARGIN_BYTES:
        raise DownloadError(
            f"Not enough free disk space in {folder}: about {_gib(needed + DISK_MARGIN_BYTES)} is needed, "
            f"{_gib(free)} is free."
        )


class _CdnOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to another allowlisted https URL; anything else stops the download."""

    max_redirections = MAX_REDIRECTS  # distinct URLs in one chain
    max_repeats = 1  # the same URL twice is a loop

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if not is_allowed_download_url(newurl):
            raise DownloadError(
                f"The download was redirected to an untrusted host ({download_url_host(newurl)}), so it was stopped."
            )
        return super().redirect_request(req, fp, code, msg, headers, normalize_download_url(newurl))


def cdn_transport(request: urllib.request.Request, timeout: float) -> Any:
    """Default transport: urllib with system proxy settings and certificates, allowlisted redirects only."""
    return urllib.request.build_opener(_CdnOnlyRedirects).open(request, timeout=timeout)


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelled("The download was cancelled.")


def _final_url(response: Any) -> str | None:
    geturl = getattr(response, "geturl", None)
    if callable(geturl):
        try:
            value = geturl()
        except Exception:
            return None
        return value if isinstance(value, str) else None
    value = getattr(response, "url", None)
    return value if isinstance(value, str) else None


def _close_quietly(obj: object) -> None:
    close = getattr(obj, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def download_to_file(
    url: str,
    dest: Path,
    *,
    expected_size: int | None = None,
    progress: Progress | None = None,
    cancel_event: threading.Event | None = None,
    transport: Transport | None = None,
    max_bytes: int = HARD_MAX_BYTES,
    disk_free: DiskFree | None = None,
    timeout: float = TIMEOUT_SECONDS,
) -> DownloadResult:
    """Download ``url`` to ``dest`` (which must not exist yet) via ``dest.part``.

    ``progress(received, total)`` is called after every chunk (``total`` is None when unknown).
    Raises :class:`DownloadCancelled` when ``cancel_event`` is set, :class:`DownloadError` for
    everything else; in both cases ``dest.part`` is removed and ``dest`` is not created.
    """
    if not is_allowed_download_url(url):
        raise DownloadError(
            f"Refused to download from {download_url_host(url)}: only https downloads from Nexus Mods are allowed."
        )
    dest = Path(dest)
    part = dest.with_name(dest.name + ".part")
    if dest.exists():
        raise DownloadError(f"{dest.name} already exists in {dest.parent}; it was not overwritten.")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DownloadError(f"Could not create the download folder {dest.parent}: {exc.strerror or exc}") from None
    limit = size_limit(expected_size, max_bytes)
    check_free_space(dest.parent, expected_size or 0, disk_free)
    _check_cancel(cancel_event)

    headers = {"Accept": "*/*", "User-Agent": USER_AGENT, "Application-Name": APP_NAME, "Application-Version": __version__}
    request = urllib.request.Request(normalize_download_url(url), headers=headers, method="GET")
    try:
        response = (transport or cdn_transport)(request, timeout)
    except DownloadError:
        raise
    except urllib.error.HTTPError as exc:
        _close_quietly(exc)
        raise DownloadError(f"The download server answered with an error (HTTP {exc.code}).", retryable=True) from None
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, ValueError):
        raise DownloadError("Couldn't connect to the download server. Check your internet connection.", retryable=True) from None

    try:
        return _stream(response, part, dest, limit, expected_size, progress, cancel_event, disk_free)
    except BaseException:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        _close_quietly(response)


def _stream(
    response: Any,
    part: Path,
    dest: Path,
    limit: int,
    expected_size: int | None,
    progress: Progress | None,
    cancel_event: threading.Event | None,
    disk_free: DiskFree | None,
) -> DownloadResult:
    status = getattr(response, "status", None)
    if isinstance(status, int) and not 200 <= status <= 299:
        raise DownloadError(f"The download server answered with an error (HTTP {status}).", retryable=True)
    final = _final_url(response)
    if final is not None and not is_allowed_download_url(final):
        raise DownloadError(f"The download came from an untrusted host ({download_url_host(final)}), so it was stopped.")
    response_headers = getattr(response, "headers", None)
    declared = _as_int(response_headers.get("Content-Length")) if response_headers is not None else None
    if declared is not None and declared < 0:
        declared = None
    if declared is not None:
        if declared > limit:
            raise DownloadError(f"The file is larger than expected ({_gib(declared)}), so it was not downloaded.")
        check_free_space(dest.parent, declared, disk_free)
    total = declared if declared is not None else expected_size
    received = 0
    try:
        fh = open(part, "wb")
    except OSError as exc:
        raise DownloadError(f"Could not create {part.name}: {exc.strerror or exc}") from None
    with fh:
        while True:
            _check_cancel(cancel_event)
            try:
                chunk = response.read(CHUNK_SIZE)
            except (OSError, http.client.HTTPException, ValueError):
                raise DownloadError("The connection was interrupted during the download.", retryable=True) from None
            if not chunk:
                break
            received += len(chunk)
            if received > limit:
                raise DownloadError("The file is larger than Nexus Mods said it would be, so the download was stopped.")
            try:
                fh.write(chunk)
            except OSError as exc:
                raise DownloadError(f"Could not write the download to disk: {exc.strerror or exc}") from None
            if progress is not None:
                progress(received, total)
        try:
            fh.flush()
            os.fsync(fh.fileno())
        except OSError as exc:
            raise DownloadError(f"Could not write the download to disk: {exc.strerror or exc}") from None
    _check_cancel(cancel_event)
    if declared is not None and received != declared:
        raise DownloadError("The download ended early (the file is incomplete).", retryable=True)
    if received == 0:
        raise DownloadError("The download server sent an empty file.", retryable=True)
    try:
        os.replace(part, dest)
    except OSError as exc:
        raise DownloadError(f"Could not save the download as {dest.name}: {exc.strerror or exc}") from None
    return DownloadResult(path=dest, size=received)
