"""core.nexus: request building, defensive parsing, URL checks and transport error mapping.

Every test uses a fake transport or no transport at all; the autouse ``no_network`` fixture fails
any test that tries to open a real connection.
"""
from __future__ import annotations

import ast
import email.message
import io
import json
import socket
import ssl
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ds3modmanager import __version__
from ds3modmanager.core import nexus
from ds3modmanager.core.nexus import (
    GRAPHQL_URL,
    MAX_IMAGE_BYTES,
    MAX_RESPONSE_BYTES,
    MAX_SEARCH_LENGTH,
    MODS_QUERY,
    PAGE_SIZE,
    ModPage,
    NexusClient,
    NexusError,
    NexusMod,
    SortOrder,
    build_mods_request,
    is_allowed_image_url,
    mod_page_url,
    parse_mods_response,
)

FIXTURES = Path(__file__).parent / "fixtures" / "nexus"
THUMB = "https://staticdelivery.nexusmods.com/mods/1392/images/thumbnails/310/310-1546528102-726872281.png"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


class FakeResponse:
    def __init__(self, body: bytes = b"", *, status: int = 200, headers: dict | None = None) -> None:
        self._body = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}
        self.closed = False
        self.read_sizes: list[int] = []

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        return self._body.read(size)

    def close(self) -> None:
        self.closed = True


class EndlessResponse(FakeResponse):
    """A body that never ends: reading it all would exhaust memory."""

    def read(self, size: int = -1) -> bytes:
        assert size > 0, "an unbounded read() was attempted"
        self.read_sizes.append(size)
        return b"x" * size


class FakeTransport:
    def __init__(self, response=None, *, error: BaseException | None = None) -> None:
        self.response = response if response is not None else FakeResponse(fixture_bytes("sample_top.json"))
        self.error = error
        self.requests: list[tuple[urllib.request.Request, float]] = []

    def __call__(self, request: urllib.request.Request, timeout: float):
        self.requests.append((request, timeout))
        if self.error is not None:
            raise self.error
        return self.response

    @property
    def last(self) -> urllib.request.Request:
        return self.requests[-1][0]


def headers_of(request: urllib.request.Request) -> dict[str, str]:
    return {name.lower(): value for name, value in request.header_items()}


def body_of(request: urllib.request.Request) -> dict:
    return json.loads(request.data.decode("ascii"))


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(GRAPHQL_URL, code, "error", email.message.Message(), None)


# ----- request body -----


def test_query_document_is_constant_and_search_text_only_travels_in_variables() -> None:
    injection = '"}) { __typename } #'
    body = build_mods_request(injection, SortOrder.DOWNLOADS, 40, 20)
    assert body["query"] == MODS_QUERY
    assert injection not in body["query"] and "__typename" not in body["query"]
    assert body["variables"]["filter"]["nameStemmed"] == [{"value": injection, "op": "MATCHES"}]
    other = build_mods_request("something else", SortOrder.NEWEST, 0, 5)
    assert other["query"] == body["query"] == build_mods_request()["query"]
    assert body["operationName"] == other["operationName"]


def test_every_request_filters_on_ds3_and_excludes_adult_content() -> None:
    for search in ("", "seamless"):
        f = build_mods_request(search)["variables"]["filter"]
        assert f["op"] == "AND"
        assert f["gameDomainName"] == [{"value": "darksouls3", "op": "EQUALS"}]
        assert f["adultContent"] == [{"value": False, "op": "EQUALS"}]


def test_name_filter_is_only_added_for_a_non_empty_search() -> None:
    assert "nameStemmed" not in build_mods_request("")["variables"]["filter"]
    assert "nameStemmed" not in build_mods_request("   \t ")["variables"]["filter"]
    assert "nameStemmed" not in build_mods_request(None)["variables"]["filter"]
    assert build_mods_request("  seamless  ")["variables"]["filter"]["nameStemmed"][0]["value"] == "seamless"


@pytest.mark.parametrize(
    ("order", "key", "label"),
    [
        (SortOrder.ENDORSEMENTS, "endorsements", "Most endorsed"),
        (SortOrder.DOWNLOADS, "downloads", "Most downloaded"),
        (SortOrder.UPDATED, "updatedAt", "Recently updated"),
        (SortOrder.NEWEST, "createdAt", "Newest"),
    ],
)
def test_sort_orders_map_to_graphql_keys(order: SortOrder, key: str, label: str) -> None:
    assert order.label == label
    assert build_mods_request("", order)["variables"]["sort"] == [{key: {"direction": "DESC"}}]


def test_default_sort_is_most_endorsed_and_listed_first() -> None:
    assert list(SortOrder)[0] is SortOrder.ENDORSEMENTS
    assert build_mods_request()["variables"]["sort"] == [{"endorsements": {"direction": "DESC"}}]


def test_sort_must_be_a_sort_order() -> None:
    with pytest.raises(TypeError):
        build_mods_request("", "endorsements")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("offset", "count", "want_offset", "want_count"),
    [(0, 20, 0, 20), (-5, 20, 0, 20), (40, 0, 40, 1), (0, -3, 0, 1), (0, 999, 0, PAGE_SIZE), (7, 5, 7, 5)],
)
def test_offset_and_count_are_clamped(offset: int, count: int, want_offset: int, want_count: int) -> None:
    variables = build_mods_request("", SortOrder.ENDORSEMENTS, offset, count)["variables"]
    assert (variables["offset"], variables["count"]) == (want_offset, want_count)


def test_long_search_is_truncated_and_whitespace_and_controls_are_collapsed() -> None:
    long_text = "a" * (MAX_SEARCH_LENGTH + 150)
    value = build_mods_request(long_text)["variables"]["filter"]["nameStemmed"][0]["value"]
    assert value == "a" * MAX_SEARCH_LENGTH
    messy = build_mods_request(" dark\n\tsouls\x00  mod ")["variables"]["filter"]["nameStemmed"][0]["value"]
    assert messy == "dark souls mod"


def test_search_must_be_text() -> None:
    with pytest.raises(TypeError):
        build_mods_request(123)  # type: ignore[arg-type]


# ----- parsing -----


def test_parse_top_listing_fixture() -> None:
    page = parse_mods_response(load_fixture("sample_top.json"), offset=0)
    assert isinstance(page, ModPage)
    assert page.total == 1650 and page.offset == 0 and len(page.mods) == 5
    first = page.mods[0]
    assert first == NexusMod(
        mod_id=310,
        name="Cinders",
        summary=first.summary,
        author="Vawser",
        uploader="Vawser",
        version="-",
        category="Gameplay Changes",
        endorsements=30959,
        downloads=2102705,
        created_at=datetime(2019, 1, 3, 15, 20, 22, tzinfo=timezone.utc),
        updated_at=datetime(2025, 2, 27, 4, 11, 57, tzinfo=timezone.utc),
        thumbnail_url=THUMB,
    )
    assert first.summary.startswith("Cinders aims to provide a fresh experience")
    assert first.page_url == "https://www.nexusmods.com/darksouls3/mods/310"
    assert [m.mod_id for m in page.mods] == [310, 332, 672, 28, 607]
    assert page.mods[3].summary == "Dump and replace textures used by the game.\nAllows to apply shader effects without affecting the GUI."
    assert all(m.created_at.tzinfo is not None and m.updated_at.tzinfo is not None for m in page.mods)


def test_parse_search_fixture_keeps_unicode_and_separate_author_and_uploader() -> None:
    page = parse_mods_response(load_fixture("sample_search.json"), offset=16)
    assert page.total == 21 and page.offset == 16 and len(page.mods) == 5
    russian = page.mods[0]
    assert russian.mod_id == 1934
    assert russian.author == "Darkwraith" and russian.uploader == "rusrasiel"
    assert russian.summary == "Русский перевод для мода Seamless Coop к Dark Souls 3"
    assert page.mods[2].category == "User Interface"


def test_parse_empty_fixture() -> None:
    page = parse_mods_response(load_fixture("sample_empty.json"), offset=0)
    assert page == ModPage(mods=(), total=0, offset=0)


def test_graphql_errors_become_a_short_nexus_error() -> None:
    payload = {"errors": [{"message": "Field 'adult' doesn't exist on type 'Mod' " + "x" * 2000}], "data": None}
    with pytest.raises(NexusError) as caught:
        parse_mods_response(payload)
    text = str(caught.value)
    assert "Field 'adult' doesn't exist" in text
    assert len(text) <= 300 and "\n" not in text


def test_graphql_errors_win_even_when_some_data_came_back() -> None:
    payload = load_fixture("sample_top.json")
    payload["errors"] = [{"message": "partial failure"}]
    with pytest.raises(NexusError, match="partial failure"):
        parse_mods_response(payload)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "data",
        42,
        {},
        {"data": None},
        {"data": {"mods": None}},
        {"data": {"mods": {"nodes": "nope", "totalCount": 3}}},
        {"data": {"mods": {"nodes": []}}},  # no totalCount
        {"data": {"mods": {"nodes": [], "totalCount": "many"}}},
        {"data": {"mods": {"nodes": [], "totalCount": -1}}},
    ],
)
def test_wrong_shapes_raise_nexus_error(payload: object) -> None:
    with pytest.raises(NexusError):
        parse_mods_response(payload)


def test_malformed_nodes_are_skipped_and_fields_coerced() -> None:
    good = load_fixture("sample_top.json")["data"]["mods"]["nodes"][0]
    nodes = [
        good,
        "not a node",
        None,
        {"modId": "abc", "name": "bad id"},
        {"modId": -3, "name": "negative id"},
        {"modId": True, "name": "bool id"},
        {"name": "no id"},
        {"modId": 5, "name": "Adult", "adultContent": True},
        {
            "modId": "6",
            "name": None,
            "summary": 17,
            "author": ["x"],
            "uploader": "not a dict",
            "endorsements": "12",
            "downloads": -40,
            "createdAt": "garbage",
            "updatedAt": "2024-05-06T07:08:09",
            "thumbnailUrl": "http://staticdelivery.nexusmods.com/x.png",
            "category": "Fallback Category",
            "modCategory": None,
        },
    ]
    page = parse_mods_response({"data": {"mods": {"nodes": nodes, "totalCount": 9}}})
    assert [m.mod_id for m in page.mods] == [310, 6]
    odd = page.mods[1]
    assert (odd.name, odd.summary, odd.author, odd.uploader) == ("", "", "", "")
    assert (odd.endorsements, odd.downloads) == (12, 0)
    assert odd.created_at is None
    assert odd.updated_at == datetime(2024, 5, 6, 7, 8, 9, tzinfo=timezone.utc)  # naive taken as UTC
    assert odd.thumbnail_url is None  # http is not allowed
    assert odd.category == "Fallback Category"


def test_text_fields_lose_control_characters_and_names_stay_on_one_line() -> None:
    node = {"modId": 1, "name": "Evil\nName\x07\ttab", "summary": "line one\r\nline\x00two", "version": " 1.0 "}
    mod = parse_mods_response({"data": {"mods": {"nodes": [node], "totalCount": 1}}}).mods[0]
    assert mod.name == "Evil Name tab"
    assert mod.summary == "line one\nline two"
    assert mod.version == "1.0"


def test_total_is_never_below_what_the_page_shows() -> None:
    nodes = load_fixture("sample_top.json")["data"]["mods"]["nodes"]
    page = parse_mods_response({"data": {"mods": {"nodes": nodes, "totalCount": 0}}}, offset=40)
    assert page.total == 45


# ----- URLs -----


def test_mod_page_url_accepts_only_positive_ints() -> None:
    assert mod_page_url(1895) == "https://www.nexusmods.com/darksouls3/mods/1895"
    for bad in (0, -1, True, False, "310", 3.0, None, "1/../../evil"):
        with pytest.raises(ValueError):
            mod_page_url(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "url",
    [
        THUMB,
        "https://staticdelivery.nexusmods.com/mods/1392/images/thumbnails/28-4-1466246391.jpg",
        "https://staticdelivery.nexusmods.com:443/x.png",
        "HTTPS://STATICDELIVERY.NEXUSMODS.COM/x.png",
        "https://images.nexusmods.com/x.webp",
    ],
)
def test_allowed_image_urls(url: str) -> None:
    assert is_allowed_image_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://staticdelivery.nexusmods.com/x.png",
        "https://evil.com/x.png",
        "https://staticdelivery.nexusmods.com@evil.com/x.png",
        "https://user:pass@staticdelivery.nexusmods.com/x.png",
        "https://staticdelivery.nexusmods.com:8443/x.png",
        "https://staticdelivery.nexusmods.com:80/x.png",
        "https://staticdelivery.nexusmods.com:notaport/x.png",
        "https://nexusmods.com.evil.com/x.png",
        "https://evilnexusmods.com/x.png",
        "https://nexusmods.com/x.png",
        "https://.nexusmods.com/x.png",
        "https://staticdelivery.nexusmods.com\\@evil.com/x.png",
        "https://staticdelivery.nexusmods.com/x .png",
        "https://staticdelivery.nexusmods.com/x\n.png",
        "https://static\u0434elivery.nexusmods.com/x.png",
        "//staticdelivery.nexusmods.com/x.png",
        "file:///C:/Windows/win.ini",
        "javascript:alert(1)",
        "",
        None,
        12,
        "https://staticdelivery.nexusmods.com/" + "a" * 3000,
    ],
)
def test_rejected_image_urls(url: object) -> None:
    assert not is_allowed_image_url(url)


def test_redirects_are_followed_only_to_allowed_nexus_urls() -> None:
    handler = nexus._NexusOnlyRedirects()
    request = urllib.request.Request(THUMB)
    assert handler.redirect_request(request, None, 302, "Found", {}, "https://evil.com/x.png") is None
    assert handler.redirect_request(request, None, 302, "Found", {}, "http://staticdelivery.nexusmods.com/x") is None
    followed = handler.redirect_request(request, None, 302, "Found", {}, "https://cdn.nexusmods.com/x.png")
    assert followed is not None and followed.full_url == "https://cdn.nexusmods.com/x.png"


# ----- client -----


def test_search_mods_posts_the_built_body_and_parses_the_page() -> None:
    transport = FakeTransport(FakeResponse(fixture_bytes("sample_search.json")))
    page = NexusClient(transport, timeout=7.5).search_mods("seamless", SortOrder.UPDATED, 16, 5)
    request, timeout = transport.requests[0]
    assert len(transport.requests) == 1 and timeout == 7.5
    assert request.full_url == GRAPHQL_URL and request.get_method() == "POST"
    assert body_of(request) == build_mods_request("seamless", SortOrder.UPDATED, 16, 5)
    assert page.total == 21 and page.offset == 16 and page.mods[0].mod_id == 1934
    assert transport.response.closed


def test_requests_identify_the_app() -> None:
    transport = FakeTransport()
    NexusClient(transport).search_mods()
    headers = headers_of(transport.last)
    assert __version__ == "1.3.1"
    assert headers["application-name"] == "DS3ModManager"
    assert headers["application-version"] == __version__
    assert headers["user-agent"] == f"DS3ModManager/{__version__}"
    assert headers["content-type"] == "application/json"
    assert headers["accept"] == "application/json"
    assert "apikey" not in headers


def test_default_transport_is_urllib_and_nothing_is_sent_on_construction(no_network) -> None:
    client = NexusClient()
    assert client._transport is nexus.urllib_transport
    assert no_network == []


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed")), nexus.NO_CONNECTION_MESSAGE),
        (urllib.error.URLError(ConnectionRefusedError(10061, "refused")), nexus.NO_CONNECTION_MESSAGE),
        (urllib.error.URLError(TimeoutError("timed out")), nexus.TIMEOUT_MESSAGE),
        (urllib.error.URLError("timed out"), nexus.TIMEOUT_MESSAGE),
        (TimeoutError("timed out"), nexus.TIMEOUT_MESSAGE),
        (socket.timeout("timed out"), nexus.TIMEOUT_MESSAGE),
        (ConnectionResetError(10054, "reset"), nexus.NO_CONNECTION_MESSAGE),
    ],
)
def test_connection_failures_map_to_friendly_errors(error: BaseException, expected: str) -> None:
    with pytest.raises(NexusError) as caught:
        NexusClient(FakeTransport(error=error)).search_mods()
    assert str(caught.value) == expected


def test_certificate_failures_get_their_own_message() -> None:
    error = urllib.error.URLError(ssl.SSLCertVerificationError(1, "certificate verify failed"))
    with pytest.raises(NexusError, match="secure connection"):
        NexusClient(FakeTransport(error=error)).search_mods()


def test_http_429_says_rate_limited() -> None:
    with pytest.raises(NexusError) as caught:
        NexusClient(FakeTransport(error=http_error(429))).search_mods()
    assert "rate limit" in str(caught.value).lower() and "try again later" in str(caught.value).lower()


@pytest.mark.parametrize(("code", "fragment"), [(500, "HTTP 500"), (503, "HTTP 503"), (403, "HTTP 403"), (404, "HTTP 404")])
def test_other_http_statuses_name_the_status(code: int, fragment: str) -> None:
    with pytest.raises(NexusError, match=fragment):
        NexusClient(FakeTransport(error=http_error(code))).search_mods()


def test_a_non_2xx_response_object_is_an_error_too() -> None:
    with pytest.raises(NexusError, match="HTTP 502"):
        NexusClient(FakeTransport(FakeResponse(b"{}", status=502))).search_mods()


def test_oversized_body_is_refused_without_reading_it_all() -> None:
    response = EndlessResponse()
    with pytest.raises(NexusError, match="more data than expected"):
        NexusClient(FakeTransport(response)).search_mods()
    assert sum(response.read_sizes) == MAX_RESPONSE_BYTES + 1
    assert response.closed


def test_body_exactly_at_the_limit_is_read_but_one_byte_more_is_not() -> None:
    padding = b" " * (MAX_RESPONSE_BYTES - len(fixture_bytes("sample_empty.json")))
    at_limit = fixture_bytes("sample_empty.json") + padding
    assert NexusClient(FakeTransport(FakeResponse(at_limit))).search_mods().total == 0
    with pytest.raises(NexusError):
        NexusClient(FakeTransport(FakeResponse(at_limit + b" "))).search_mods()


def test_declared_oversized_content_length_is_refused_before_reading() -> None:
    response = FakeResponse(b"{}", headers={"Content-Length": str(MAX_RESPONSE_BYTES + 1)})
    with pytest.raises(NexusError):
        NexusClient(FakeTransport(response)).search_mods()
    assert response.read_sizes == []


@pytest.mark.parametrize("body", [b"<html>Just a moment...</html>", b"", b"\xff\xfe\x00garbage", b"[" * 100_000])
def test_unreadable_json_is_a_nexus_error(body: bytes) -> None:
    with pytest.raises(NexusError, match="couldn't be read"):
        NexusClient(FakeTransport(FakeResponse(body))).search_mods()


def test_graphql_errors_from_the_server_surface_as_nexus_error() -> None:
    body = json.dumps({"errors": [{"message": "Variable $filter of type ModsFilter was provided invalid value"}]})
    with pytest.raises(NexusError, match="invalid value"):
        NexusClient(FakeTransport(FakeResponse(body.encode()))).search_mods()


def test_interrupted_read_is_a_nexus_error() -> None:
    class Broken(FakeResponse):
        def read(self, size: int = -1) -> bytes:
            raise ConnectionResetError(10054, "reset mid-body")

    with pytest.raises(NexusError, match="interrupted"):
        NexusClient(FakeTransport(Broken())).search_mods()


# ----- images -----


def test_fetch_image_refuses_disallowed_urls_without_any_request() -> None:
    transport = FakeTransport()
    client = NexusClient(transport)
    for url in ("https://evil.com/x.png", "http://staticdelivery.nexusmods.com/x.png",
                "https://staticdelivery.nexusmods.com@evil.com/x.png", "https://staticdelivery.nexusmods.com:8080/x.png"):
        with pytest.raises(NexusError):
            client.fetch_image(url)
    assert transport.requests == []


def test_fetch_image_gets_allowed_urls_with_app_headers() -> None:
    transport = FakeTransport(FakeResponse(b"RIFF....WEBPVP8 fake"))
    assert NexusClient(transport).fetch_image(THUMB) == b"RIFF....WEBPVP8 fake"
    request = transport.last
    assert request.full_url == THUMB and request.get_method() == "GET" and request.data is None
    headers = headers_of(request)
    assert headers["application-name"] == "DS3ModManager" and headers["user-agent"] == f"DS3ModManager/{__version__}"
    assert headers["accept"].startswith("image/")


def test_fetch_image_enforces_the_size_cap() -> None:
    response = EndlessResponse()
    with pytest.raises(NexusError, match="too large"):
        NexusClient(FakeTransport(response)).fetch_image(THUMB)
    assert sum(response.read_sizes) == MAX_IMAGE_BYTES + 1


def test_fetch_image_maps_http_errors_and_empty_bodies() -> None:
    with pytest.raises(NexusError, match="HTTP 404"):
        NexusClient(FakeTransport(error=http_error(404))).fetch_image(THUMB)
    with pytest.raises(NexusError, match="empty"):
        NexusClient(FakeTransport(FakeResponse(b""))).fetch_image(THUMB)


# ----- layering -----


def test_core_nexus_does_not_import_qt() -> None:
    tree = ast.parse(Path(nexus.__file__).read_text(encoding="utf-8"))
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    assert not any(name.split(".")[0] in {"PySide6", "shiboken6", "PyQt5", "PyQt6"} for name in modules)
