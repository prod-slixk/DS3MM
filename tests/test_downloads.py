"""core.downloads: allowlist, redirects, size caps, disk space, cancel and .part cleanup. No network."""
from __future__ import annotations

import email.message
import io
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from ds3modmanager.core import downloads
from ds3modmanager.core.downloads import (
    DISK_MARGIN_BYTES,
    HARD_MAX_BYTES,
    SIZE_SLACK_BYTES,
    DownloadCancelled,
    DownloadError,
    download_to_file,
    size_limit,
)

URL = "https://cf-files.nexusmods.com/cdn/310/1116/Cinders 1.02.zip?md5=abc&expires=1"
PLENTY = lambda _p: 10**15  # noqa: E731 - "lots of free space"


class Resp:
    def __init__(self, body: bytes = b"data", *, status: int = 200, headers: dict | None = None, url: str | None = None,
                 chunk: int | None = None) -> None:
        self._io = io.BytesIO(body)
        self.status = status
        self.headers = headers if headers is not None else {"Content-Length": str(len(body))}
        self._url = url
        self.closed = False
        self.chunk = chunk

    def read(self, n: int = -1) -> bytes:
        assert n > 0, "unbounded read"
        return self._io.read(min(n, self.chunk) if self.chunk else n)

    def geturl(self):
        return self._url

    def close(self) -> None:
        self.closed = True


class Endless(Resp):
    def __init__(self) -> None:
        super().__init__(b"", headers={})

    def read(self, n: int = -1) -> bytes:
        return b"x" * n


class Transport:
    def __init__(self, response=None, *, error: BaseException | None = None) -> None:
        self.response = response if response is not None else Resp(b"hello world")
        self.error = error
        self.requests: list[urllib.request.Request] = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return self.response


def files_in(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


# ---------- success ----------


def test_downloads_into_place_with_progress_and_no_leftovers(tmp_path: Path) -> None:
    body = b"PK\x03\x04" + b"z" * (3 * 1024 * 1024)
    t = Transport(Resp(body, url=URL))
    seen: list[tuple[int, int | None]] = []
    dest = tmp_path / "dl" / "Cinders.zip"
    result = download_to_file(URL, dest, expected_size=len(body), progress=lambda d, tot: seen.append((d, tot)),
                              transport=t, disk_free=PLENTY)
    assert result.path == dest and result.size == len(body)
    assert dest.read_bytes() == body
    assert files_in(dest.parent) == ["Cinders.zip"]
    assert seen[-1] == (len(body), len(body)) and len(seen) >= 3
    assert t.response.closed


def test_request_uses_the_encoded_url_and_never_sends_an_api_key(tmp_path: Path) -> None:
    t = Transport(Resp(b"abc"))
    download_to_file(URL, tmp_path / "f.zip", transport=t, disk_free=PLENTY)
    req = t.requests[0]
    assert req.full_url == "https://cf-files.nexusmods.com/cdn/310/1116/Cinders%201.02.zip?md5=abc&expires=1"
    headers = {k.lower() for k, _ in req.header_items()}
    assert "apikey" not in headers and "cookie" not in headers and "authorization" not in headers
    assert "user-agent" in headers


def test_unknown_length_is_accepted(tmp_path: Path) -> None:
    t = Transport(Resp(b"abc", headers={}))
    assert download_to_file(URL, tmp_path / "f.zip", transport=t, disk_free=PLENTY).size == 3


# ---------- refusals before any request ----------


@pytest.mark.parametrize(
    "url",
    ["http://cf-files.nexusmods.com/x.zip", "https://evil.example.com/x.zip", "https://nexusmods.com.evil.io/x",
     "https://user@cf-files.nexusmods.com/x", "file:///C:/x.zip"],
)
def test_non_allowlisted_urls_are_refused_and_name_the_host(tmp_path: Path, url: str) -> None:
    t = Transport()
    with pytest.raises(DownloadError) as info:
        download_to_file(url, tmp_path / "f.zip", transport=t, disk_free=PLENTY)
    assert t.requests == []
    host = urllib.parse.urlsplit(url).hostname or ""
    assert host in str(info.value)


def test_existing_destination_is_never_overwritten(tmp_path: Path) -> None:
    dest = tmp_path / "f.zip"
    dest.write_bytes(b"mine")
    with pytest.raises(DownloadError, match="already exists"):
        download_to_file(URL, dest, transport=Transport(), disk_free=PLENTY)
    assert dest.read_bytes() == b"mine"


def test_free_space_is_checked_first(tmp_path: Path) -> None:
    t = Transport()
    with pytest.raises(DownloadError, match="disk space"):
        download_to_file(URL, tmp_path / "f.zip", expected_size=10 * 1024**3, transport=t,
                         disk_free=lambda _p: 10 * 1024**3 + DISK_MARGIN_BYTES - 1)
    assert t.requests == []


def test_cancel_before_start_makes_no_request(tmp_path: Path) -> None:
    t = Transport()
    ev = threading.Event()
    ev.set()
    with pytest.raises(DownloadCancelled):
        download_to_file(URL, tmp_path / "f.zip", cancel_event=ev, transport=t, disk_free=PLENTY)
    assert t.requests == []


# ---------- caps ----------


def test_size_limit_rules() -> None:
    assert size_limit(None) == HARD_MAX_BYTES
    assert size_limit(1000) == 1100 + SIZE_SLACK_BYTES
    assert size_limit(100 * 1024**3) == HARD_MAX_BYTES
    assert size_limit(None, max_bytes=5) == 5
    assert size_limit(0) == HARD_MAX_BYTES


def test_declared_length_over_the_cap_is_refused_without_reading(tmp_path: Path) -> None:
    resp = Resp(b"", headers={"Content-Length": str(2000 + SIZE_SLACK_BYTES)})
    with pytest.raises(DownloadError, match="larger than expected"):
        download_to_file(URL, tmp_path / "f.zip", expected_size=1000, transport=Transport(resp), disk_free=PLENTY)
    assert files_in(tmp_path) == []
    assert resp.closed


def test_declared_length_needs_free_space_too(tmp_path: Path) -> None:
    resp = Resp(b"", headers={"Content-Length": str(5 * 1024**3)})
    with pytest.raises(DownloadError, match="disk space"):
        download_to_file(URL, tmp_path / "f.zip", transport=Transport(resp), disk_free=lambda _p: 1024**3)


def test_body_beyond_max_bytes_is_aborted_and_part_removed(tmp_path: Path) -> None:
    with pytest.raises(DownloadError, match="larger"):
        download_to_file(URL, tmp_path / "f.zip", max_bytes=3 * 1024 * 1024, transport=Transport(Endless()), disk_free=PLENTY)
    assert files_in(tmp_path) == []


def test_body_beyond_expected_size_slack_is_aborted(tmp_path: Path) -> None:
    with pytest.raises(DownloadError, match="larger"):
        download_to_file(URL, tmp_path / "f.zip", expected_size=1, transport=Transport(Endless()), disk_free=PLENTY)
    assert files_in(tmp_path) == []


def test_short_body_with_content_length_is_incomplete(tmp_path: Path) -> None:
    resp = Resp(b"abc", headers={"Content-Length": "10"})
    with pytest.raises(DownloadError, match="incomplete") as info:
        download_to_file(URL, tmp_path / "f.zip", transport=Transport(resp), disk_free=PLENTY)
    assert info.value.retryable
    assert files_in(tmp_path) == []


def test_empty_body_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(DownloadError, match="empty"):
        download_to_file(URL, tmp_path / "f.zip", transport=Transport(Resp(b"", headers={})), disk_free=PLENTY)
    assert files_in(tmp_path) == []


# ---------- cancel mid-download ----------


def test_cancel_mid_download_removes_the_part_file(tmp_path: Path) -> None:
    ev = threading.Event()
    seen: list[bool] = []

    def progress(done, total):
        seen.append((tmp_path / "f.zip.part").exists())
        ev.set()

    with pytest.raises(DownloadCancelled):
        download_to_file(URL, tmp_path / "f.zip", progress=progress, cancel_event=ev,
                         transport=Transport(Endless()), disk_free=PLENTY)
    assert seen == [True]  # the .part existed while downloading
    assert files_in(tmp_path) == []


# ---------- server and network errors ----------


@pytest.mark.parametrize(
    "error",
    [urllib.error.HTTPError(URL, 503, "busy", email.message.Message(), None), urllib.error.URLError("down"),
     TimeoutError(), ConnectionResetError()],
)
def test_transport_errors_are_retryable_download_errors(tmp_path: Path, error) -> None:
    with pytest.raises(DownloadError) as info:
        download_to_file(URL, tmp_path / "f.zip", transport=Transport(error=error), disk_free=PLENTY)
    assert info.value.retryable
    assert files_in(tmp_path) == []


def test_error_status_on_the_response(tmp_path: Path) -> None:
    with pytest.raises(DownloadError, match="HTTP 404"):
        download_to_file(URL, tmp_path / "f.zip", transport=Transport(Resp(b"nope", status=404)), disk_free=PLENTY)
    assert files_in(tmp_path) == []


def test_interrupted_read_is_retryable_and_cleans_up(tmp_path: Path) -> None:
    class Broken(Resp):
        def read(self, n=-1):
            if self._io.tell() == 0:
                self._io.read(2)
                return b"ab"
            raise ConnectionResetError("gone")

    with pytest.raises(DownloadError, match="interrupted") as info:
        download_to_file(URL, tmp_path / "f.zip", transport=Transport(Broken(b"abcd", headers={})), disk_free=PLENTY)
    assert info.value.retryable
    assert files_in(tmp_path) == []


def test_final_url_outside_the_allowlist_is_refused(tmp_path: Path) -> None:
    resp = Resp(b"abc", url="https://evil.example.com/x.zip")
    with pytest.raises(DownloadError, match="evil.example.com"):
        download_to_file(URL, tmp_path / "f.zip", transport=Transport(resp), disk_free=PLENTY)
    assert files_in(tmp_path) == []


# ---------- redirects through urllib's own machinery (fake HTTPS handler, no sockets) ----------


class _FakeResponse(io.BytesIO):
    def __init__(self, url: str, code: int, body: bytes = b"", location: str | None = None) -> None:
        super().__init__(body)
        self.url = url
        self.code = self.status = code
        self.msg = "OK" if code == 200 else "Found"
        headers = email.message.Message()
        if location:
            headers["Location"] = location
        headers["Content-Length"] = str(len(body))
        self.headers = headers

    def info(self):
        return self.headers

    def geturl(self):
        return self.url


class FakeHTTPS(urllib.request.BaseHandler):
    handler_order = 100  # before the real HTTPSHandler, which would open a socket

    def __init__(self, routes: dict[str, tuple[int, str | None]]) -> None:
        self.routes = routes
        self.opened: list[str] = []

    def https_open(self, req):
        url = req.full_url
        self.opened.append(url)
        code, location = self.routes[url]
        return _FakeResponse(url, code, b"PKDATA" if code == 200 else b"", location)


def redirecting_transport(routes):
    fake = FakeHTTPS(routes)

    def transport(request, timeout):
        return urllib.request.build_opener(fake, downloads._CdnOnlyRedirects).open(request, timeout=timeout)

    return transport, fake


def test_redirect_within_the_allowlist_is_followed(tmp_path: Path) -> None:
    start = "https://cf-files.nexusmods.com/a.zip"
    target = "https://premium-files.nexus-cdn.com/b c.zip"
    transport, fake = redirecting_transport({start: (302, target), "https://premium-files.nexus-cdn.com/b%20c.zip": (200, None)})
    result = download_to_file(start, tmp_path / "f.zip", transport=transport, disk_free=PLENTY)
    assert result.path.read_bytes() == b"PKDATA"
    assert fake.opened == [start, "https://premium-files.nexus-cdn.com/b%20c.zip"]


@pytest.mark.parametrize(
    "target",
    ["https://evil.example.com/x.zip", "http://cf-files.nexusmods.com/x.zip", "https://nexusmods.com.evil.io/x.zip"],
)
def test_redirect_outside_the_allowlist_is_refused_and_names_the_host(tmp_path: Path, target: str) -> None:
    start = "https://cf-files.nexusmods.com/a.zip"
    transport, fake = redirecting_transport({start: (302, target)})
    with pytest.raises(DownloadError) as info:
        download_to_file(start, tmp_path / "f.zip", transport=transport, disk_free=PLENTY)
    assert urllib.parse.urlsplit(target).hostname in str(info.value)
    assert fake.opened == [start]
    assert files_in(tmp_path) == []


def test_redirect_loops_are_bounded(tmp_path: Path) -> None:
    a, b = "https://a.nexusmods.com/x", "https://b.nexusmods.com/x"
    transport, fake = redirecting_transport({a: (302, b), b: (302, a)})
    with pytest.raises(DownloadError):
        download_to_file(a, tmp_path / "f.zip", transport=transport, disk_free=PLENTY)
    assert len(fake.opened) <= 3  # a -> b -> a is recognised as a loop


def test_long_redirect_chains_are_bounded(tmp_path: Path) -> None:
    hops = [f"https://h{i}.nexusmods.com/x" for i in range(20)]
    transport, fake = redirecting_transport({hops[i]: (302, hops[i + 1]) for i in range(19)})
    with pytest.raises(DownloadError):
        download_to_file(hops[0], tmp_path / "f.zip", transport=transport, disk_free=PLENTY)
    assert len(fake.opened) <= downloads.MAX_REDIRECTS + 1
