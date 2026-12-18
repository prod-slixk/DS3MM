"""core.nexus v1 account client: requests, parsing, error mapping and API-key secrecy. Fake transport only."""
from __future__ import annotations

import email.message
import io
import json
import pickle
import traceback
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlsplit

import pytest

from ds3modmanager import __version__
from ds3modmanager.core.nexus import (
    API_V1_URL,
    EXPIRED_LINK_MESSAGE,
    NexusAccount,
    NexusAccountClient,
    NexusApiError,
    NexusError,
    NexusFileInfo,
    is_allowed_download_url,
    normalize_download_url,
    parse_rate_limit,
)
from ds3modmanager.core.nxm import parse_nxm

API_KEY = "FAKE-api-key-abc123==--not-real"
NXM_KEY = "zzFYUa2yB3AoJ2a4fPx-hw"
LINK = parse_nxm(f"nxm://darksouls3/mods/310/files/1116?key={NXM_KEY}&expires=1700000000&user_id=4242")


class Resp:
    def __init__(self, body: object, status: int = 200, headers: dict | None = None) -> None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self._io = io.BytesIO(raw)
        self.status = status
        self.headers = headers or {}
        self.closed = False

    def read(self, n: int = -1) -> bytes:
        return self._io.read(n)

    def close(self) -> None:
        self.closed = True


class Transport:
    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.requests: list[urllib.request.Request] = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def http_error(code: int, headers: dict | None = None, url: str = API_V1_URL) -> urllib.error.HTTPError:
    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return urllib.error.HTTPError(url, code, "error", msg, io.BytesIO(b'{"message":"nope"}'))


def client(*responses) -> tuple[NexusAccountClient, Transport]:
    t = Transport(*responses)
    return NexusAccountClient(API_KEY, transport=t), t


def assert_no_key(exc: BaseException) -> None:
    rendered = "".join(traceback.format_exception(exc)) + repr(exc) + str(exc)
    assert API_KEY not in rendered
    assert NXM_KEY not in rendered


# ---------- requests ----------


def test_validate_key_sends_headers_and_parses_account() -> None:
    c, t = client(Resp({"user_id": 4242, "key": API_KEY, "name": "Ashen One", "email": "x@y", "is_premium": False,
                        "is_supporter": True}))
    account = c.validate_key()
    assert account == NexusAccount(user_id=4242, name="Ashen One", is_premium=False)
    assert API_KEY not in repr(account)
    req = t.requests[0]
    assert req.full_url == f"{API_V1_URL}/users/validate.json"
    assert req.get_method() == "GET"
    headers = {k.lower(): v for k, v in req.header_items()}
    assert headers["apikey"] == API_KEY
    assert headers["application-name"] == "DS3ModManager"
    assert headers["application-version"] == __version__
    assert headers["user-agent"].startswith("DS3ModManager/")


def test_validate_key_accepts_the_legacy_premium_field() -> None:
    c, _ = client(Resp({"user_id": "7", "name": "x", "is_premium?": True}))
    assert c.validate_key().is_premium is True


@pytest.mark.parametrize("payload", [[], {"name": "x"}, {"user_id": 0}, {"user_id": "abc"}, "nope"])
def test_validate_key_rejects_bad_payloads(payload) -> None:
    c, _ = client(Resp(payload))
    with pytest.raises(NexusError):
        c.validate_key()


def test_file_info_prefers_size_in_bytes() -> None:
    c, t = client(Resp({"file_id": 1116, "name": "Cinders 1.02", "version": "1.02", "category_name": "MAIN",
                        "file_name": "Cinders-310-1-02-1546680497.zip", "size": 1051, "size_kb": 1051,
                        "size_in_bytes": 1076549}))
    info = c.file_info(310, 1116)
    assert info == NexusFileInfo(file_id=1116, name="Cinders 1.02", version="1.02",
                                 file_name="Cinders-310-1-02-1546680497.zip", size_bytes=1076549, category="MAIN")
    assert t.requests[0].full_url == f"{API_V1_URL}/games/darksouls3/mods/310/files/1116.json"


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"size_in_bytes": None, "size_kb": 10, "size": 99}, 10 * 1024),
        ({"size": 7}, 7 * 1024),
        ({"size_in_bytes": "2048"}, 2048),
        ({}, None),
        ({"size": -1}, None),
    ],
)
def test_file_info_size_fallbacks(payload, expected) -> None:
    c, _ = client(Resp({"file_id": 1116, **payload}))
    assert c.file_info(310, 1116).size_bytes == expected


def test_file_info_rejects_a_mismatched_file_id() -> None:
    c, _ = client(Resp({"file_id": 999}))
    with pytest.raises(NexusError):
        c.file_info(310, 1116)


def test_file_info_cleans_text() -> None:
    c, _ = client(Resp({"file_id": 1116, "name": "A\nB\x00C", "file_name": "x\ty.zip"}))
    info = c.file_info(310, 1116)
    assert info.name == "A B C" and info.file_name == "x y.zip"


def test_mod_info() -> None:
    c, t = client(Resp({"name": "Cinders", "version": "1.73"}))
    info = c.mod_info(310)
    assert (info.name, info.version) == ("Cinders", "1.73")
    assert t.requests[0].full_url == f"{API_V1_URL}/games/darksouls3/mods/310.json"


@pytest.mark.parametrize("bad", [0, -1, True, "310", 1.5])
def test_ids_must_be_positive_ints(bad) -> None:
    c, t = client()
    with pytest.raises(ValueError):
        c.file_info(bad, 1)
    assert t.requests == []


def test_download_urls_sends_key_and_expires_encoded_and_filters_hosts() -> None:
    c, t = client(Resp([
        {"name": "Evil", "short_name": "Evil", "URI": "https://evil.example.com/x.zip"},
        {"name": "Nexus CDN", "short_name": "Nexus CDN", "URI": "https://cf-files.nexusmods.com/cdn/310/1116/Cinders 1.02.zip?md5=a&expires=1"},
        {"name": "Premium", "URI": "https://premium-files.nexus-cdn.com/310/1116/c.zip"},
        {"name": "No URI"},
        "junk",
    ]))
    urls = c.download_urls(LINK)
    assert urls == [
        "https://cf-files.nexusmods.com/cdn/310/1116/Cinders%201.02.zip?md5=a&expires=1",
        "https://premium-files.nexus-cdn.com/310/1116/c.zip",
    ]
    url = urlsplit(t.requests[0].full_url)
    assert url.path == "/v1/games/darksouls3/mods/310/files/1116/download_link.json"
    assert parse_qs(url.query) == {"key": [NXM_KEY], "expires": ["1700000000"]}


def test_download_urls_names_the_refused_host_when_nothing_is_allowed() -> None:
    c, _ = client(Resp([{"URI": "http://cf-files.nexusmods.com/x.zip"}, {"URI": "https://evil.example.com/x.zip"}]))
    with pytest.raises(NexusError, match="cf-files.nexusmods.com|evil.example.com"):
        c.download_urls(LINK)


def test_download_urls_empty_list() -> None:
    c, _ = client(Resp([]))
    with pytest.raises(NexusError, match="did not offer"):
        c.download_urls(LINK)


def test_download_urls_refuses_other_games_without_a_request() -> None:
    c, t = client()
    other = parse_nxm(f"nxm://skyrim/mods/1/files/2?key={NXM_KEY}&expires=1&user_id=1")
    with pytest.raises(NexusError, match="skyrim"):
        c.download_urls(other)
    assert t.requests == []


# ---------- error mapping ----------


@pytest.mark.parametrize(
    "code,endpoint,needle",
    [
        (400, "download", "did not accept this download link"),
        (401, "validate", "did not accept your API key"),
        (401, "download", "did not accept your API key"),
        (403, "download", "Mod Manager Download"),
        (403, "validate", "HTTP 403"),
        (404, "download", "could not find this mod file"),
        (404, "file", "could not find this mod file"),
        (410, "download", EXPIRED_LINK_MESSAGE),
        (500, "file", "HTTP 500"),
        (503, "validate", "HTTP 503"),
    ],
)
def test_status_codes_map_to_friendly_messages(code, endpoint, needle) -> None:
    for error in (http_error(code, url=f"{API_V1_URL}/x?key={NXM_KEY}"), Resp({}, status=code)):
        c, _ = client(error)
        call = {"validate": c.validate_key, "file": lambda: c.file_info(310, 1116),
                "download": lambda: c.download_urls(LINK)}[endpoint]
        with pytest.raises(NexusApiError) as info:
            call()
        assert needle in str(info.value)
        assert info.value.status == code
        assert_no_key(info.value)


def test_rate_limit_headers_are_parsed_into_the_429_error() -> None:
    headers = {"X-RL-Hourly-Limit": "100", "X-RL-Hourly-Remaining": "0", "X-RL-Hourly-Reset": "2026-12-18T12:00:00+00:00",
               "X-RL-Daily-Limit": "2500", "X-RL-Daily-Remaining": "1234", "X-RL-Daily-Reset": "2026-12-19 00:00:00 +0000"}
    c, _ = client(http_error(429, headers))
    with pytest.raises(NexusApiError) as info:
        c.validate_key()
    err = info.value
    assert err.status == 429
    assert err.rate_limit is not None
    assert (err.rate_limit.hourly_limit, err.rate_limit.hourly_remaining, err.rate_limit.daily_remaining) == (100, 0, 1234)
    assert "rate limiting" in str(err) and "2026-12-18T12:00:00+00:00" in str(err)
    assert_no_key(err)


def test_daily_limit_reset_is_named_when_the_day_is_used_up() -> None:
    c, _ = client(Resp({}, status=429, headers={"X-RL-Hourly-Remaining": "50", "X-RL-Daily-Remaining": "0",
                                                 "X-RL-Daily-Reset": "tomorrow-ish"}))
    with pytest.raises(NexusApiError, match="tomorrow-ish"):
        c.validate_key()


def test_parse_rate_limit_without_headers() -> None:
    assert parse_rate_limit({}) is None
    assert parse_rate_limit(None) is None
    assert parse_rate_limit({"X-RL-Hourly-Limit": "abc"}) is None


@pytest.mark.parametrize(
    "error,needle",
    [
        (urllib.error.URLError(OSError("no route")), "Couldn't reach"),
        (urllib.error.URLError("timed out"), "too long"),
        (TimeoutError(), "too long"),
        (ConnectionResetError(), "Couldn't reach"),
        (NexusError("The download was redirected"), "redirected"),
    ],
)
def test_network_errors_are_friendly(error, needle) -> None:
    c, _ = client(error)
    with pytest.raises(NexusApiError, match=needle) as info:
        c.validate_key()
    assert_no_key(info.value)


@pytest.mark.parametrize("body", [b"not json", b"{", b"[" * 100000])
def test_bad_json_is_friendly(body) -> None:
    c, _ = client(Resp(body))
    with pytest.raises(NexusError, match="couldn't be read"):
        c.validate_key()


def test_oversized_response_is_refused() -> None:
    c, _ = client(Resp(b" " * (2 * 1024 * 1024)))
    with pytest.raises(NexusError, match="more data"):
        c.validate_key()


def test_response_is_closed() -> None:
    resp = Resp({"user_id": 1, "name": "x"})
    c, _ = client(resp)
    c.validate_key()
    assert resp.closed


# ---------- key secrecy ----------


def test_key_never_appears_in_repr_or_pickle() -> None:
    c = NexusAccountClient(API_KEY, transport=Transport())
    assert API_KEY not in repr(c) and API_KEY not in str(c)
    with pytest.raises(TypeError):
        pickle.dumps(c)


@pytest.mark.parametrize("bad", ["", "has space", "line\nbreak", "tab\tkey", "ünïcode", "x" * 2000, None])
def test_invalid_keys_are_refused_without_echoing_them(bad) -> None:
    with pytest.raises(NexusError) as info:
        NexusAccountClient(bad)  # type: ignore[arg-type]
    if isinstance(bad, str) and bad:
        assert bad not in str(info.value)


def test_key_absent_from_every_error_message() -> None:
    errors = [http_error(c, url=f"{API_V1_URL}/x?key={NXM_KEY}") for c in (400, 401, 403, 404, 410, 429, 500, 502)]
    errors += [urllib.error.URLError("x"), TimeoutError(), OSError("x"), ValueError("x")]
    responses = [Resp(b"garbage"), Resp({}, status=418)]
    for item in errors + responses:
        for call in ("validate", "file", "mod", "download"):
            c, _ = client(item if not isinstance(item, Resp) else Resp(item._io.getvalue(), status=item.status))
            fn = {"validate": c.validate_key, "file": lambda: c.file_info(310, 1116), "mod": lambda: c.mod_info(310),
                  "download": lambda: c.download_urls(LINK)}[call]
            with pytest.raises(NexusError) as info:
                fn()
            assert_no_key(info.value)
            assert info.value.__cause__ is None  # raised "from None": no request details ride along


# ---------- URL allowlist ----------


@pytest.mark.parametrize(
    "url,ok",
    [
        ("https://nexusmods.com/x", True),
        ("https://cf-files.nexusmods.com/cdn/x.zip", True),
        ("https://supporter-files.nexus-cdn.com/x.zip", True),
        ("https://nexus-cdn.com/x.zip", True),
        ("https://a.b.nexus-cdn.com:443/x.zip", True),
        ("http://cf-files.nexusmods.com/x.zip", False),
        ("https://evilnexusmods.com/x", False),
        ("https://nexusmods.com.evil.com/x", False),
        ("https://nexus-cdn.com.evil.com/x", False),
        ("https://user@cf-files.nexusmods.com/x", False),
        ("https://cf-files.nexusmods.com:8443/x", False),
        ("https://cf-files.nexusmods.com\\@evil.com/x", False),
        ("https://cf-files.nexusmods.com/x\r\nHost: evil", False),
        ("ftp://cf-files.nexusmods.com/x", False),
        ("file:///C:/Windows/win.ini", False),
        ("", False),
        (None, False),
    ],
)
def test_download_url_allowlist(url, ok) -> None:
    assert is_allowed_download_url(url) is ok


def test_normalize_download_url_encodes_spaces_but_keeps_existing_escapes() -> None:
    assert normalize_download_url("https://x.nexusmods.com/a b/%20c.zip?q=1 2") == "https://x.nexusmods.com/a%20b/%20c.zip?q=1%202"
