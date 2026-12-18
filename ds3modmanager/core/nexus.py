"""Nexus Mods API clients: public GraphQL listings, and the v1 account API used for downloads.

Pure Python (no Qt), ``urllib`` only. :class:`NexusClient` reads public Dark Souls III mod listings
without an API key: requests are made only when the caller asks, one page at a time; nothing is
cached, polled or prefetched here. User text travels only in the GraphQL ``variables``, never in the
query document. :class:`NexusAccountClient` uses the user's personal API key (``apikey`` header) to
check the account and turn an ``nxm://`` link into CDN download URLs; the key never appears in a
message, ``repr`` or exception. Responses are read with a size cap and parsed defensively: every
failure the user could hit becomes a :class:`NexusError` with a friendly message.
"""
from __future__ import annotations

import http.client
import json
import ssl
import unicodedata
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

from .. import __version__

if TYPE_CHECKING:
    from .nxm import NxmLink

GRAPHQL_URL = "https://api.nexusmods.com/v2/graphql"
API_V1_URL = "https://api.nexusmods.com/v1"
DOWNLOAD_HOST_SUFFIXES = ("nexusmods.com", "nexus-cdn.com")
GAME_DOMAIN = "darksouls3"
MOD_PAGE_URL_PREFIX = f"https://www.nexusmods.com/{GAME_DOMAIN}/mods/"
APP_NAME = "DS3ModManager"
USER_AGENT = f"{APP_NAME}/{__version__}"

PAGE_SIZE = 20
MAX_SEARCH_LENGTH = 100
TIMEOUT_SECONDS = 15.0
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_ERROR_LENGTH = 200
MAX_URL_LENGTH = 2048
_MAX_LINE_LENGTH = 300  # names, authors, versions, categories
_MAX_SUMMARY_LENGTH = 2000
_READ_CHUNK = 64 * 1024

MAX_V1_RESPONSE_BYTES = 1024 * 1024
MAX_API_KEY_LENGTH = 1024

NO_CONNECTION_MESSAGE = "Couldn't reach Nexus Mods. Check your internet connection."
TIMEOUT_MESSAGE = "Nexus Mods took too long to respond. Please try again."
BAD_RESPONSE_MESSAGE = "Nexus Mods sent a response this app doesn't understand."

# One constant document for every listing and search. Filter, sort and paging are variables.
MODS_QUERY = """\
query ExploreMods($filter: ModsFilter, $sort: [ModsSort!], $offset: Int, $count: Int) {
  mods(filter: $filter, sort: $sort, offset: $offset, count: $count) {
    totalCount
    nodes {
      modId
      name
      summary
      author
      uploader { name }
      version
      endorsements
      downloads
      createdAt
      updatedAt
      thumbnailUrl
      adultContent
      category
      modCategory { name }
    }
  }
}"""
MODS_OPERATION = "ExploreMods"

Transport = Callable[[urllib.request.Request, float], Any]


class NexusError(Exception):
    """A Nexus Mods request failed; the message is meant for the user."""


class SortOrder(Enum):
    """Listing orders offered in the UI: (label, GraphQL ``ModsSort`` key). All sort descending."""

    ENDORSEMENTS = ("Most endorsed", "endorsements")
    DOWNLOADS = ("Most downloaded", "downloads")
    UPDATED = ("Recently updated", "updatedAt")
    NEWEST = ("Newest", "createdAt")

    def __init__(self, label: str, sort_key: str) -> None:
        self.label = label
        self.sort_key = sort_key


def mod_page_url(mod_id: int) -> str:
    """The nexusmods.com page of a Dark Souls III mod. Only a positive int is accepted."""
    if isinstance(mod_id, bool) or not isinstance(mod_id, int) or mod_id <= 0:
        raise ValueError(f"Invalid Nexus mod id: {mod_id!r}")
    return f"{MOD_PAGE_URL_PREFIX}{mod_id}"


@dataclass(frozen=True)
class NexusMod:
    """One mod as listed by Nexus Mods. Text fields are cleaned; missing text is ``""``.

    ``created_at``/``updated_at`` are aware UTC datetimes, or None if Nexus sent no usable date.
    ``thumbnail_url`` is None unless it passed :func:`is_allowed_image_url`.
    """

    mod_id: int
    name: str
    summary: str = ""
    author: str = ""
    uploader: str = ""
    version: str = ""
    category: str = ""
    endorsements: int = 0
    downloads: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None
    thumbnail_url: str | None = None

    @property
    def page_url(self) -> str:
        return mod_page_url(self.mod_id)


@dataclass(frozen=True)
class ModPage:
    """One page of results. ``total`` is the size of the whole filtered set, ``offset`` where this page starts."""

    mods: tuple[NexusMod, ...]
    total: int
    offset: int


# ----- text helpers -----


def _controls_to_spaces(text: str) -> str:
    return "".join(" " if unicodedata.category(ch) == "Cc" else ch for ch in text)


def _clean_line(value: object, limit: int = _MAX_LINE_LENGTH) -> str:
    """One line of display text: control characters and runs of whitespace become single spaces."""
    if not isinstance(value, str):
        return ""
    return " ".join(_controls_to_spaces(value[: limit * 2]).split())[:limit].strip()


def _clean_multiline(value: object, limit: int = _MAX_SUMMARY_LENGTH) -> str:
    """Like :func:`_clean_line` but keeps line breaks."""
    if not isinstance(value, str):
        return ""
    lines = (" ".join(_controls_to_spaces(line).split()) for line in value[: limit * 2].splitlines())
    return "\n".join(lines).strip()[:limit].strip()


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def normalize_search(search: str | None) -> str:
    """The search text as sent: controls removed, whitespace collapsed, at most ``MAX_SEARCH_LENGTH`` chars."""
    if search is None:
        return ""
    if not isinstance(search, str):
        raise TypeError(f"search must be a string, not {type(search).__name__}")
    return " ".join(_controls_to_spaces(search).split())[:MAX_SEARCH_LENGTH].strip()


# ----- request -----


def _clamp(value: int, low: int, high: int | None = None) -> int:
    number = int(value)
    number = max(low, number)
    return number if high is None else min(high, number)


def build_mods_request(
    search: str = "",
    sort: SortOrder = SortOrder.ENDORSEMENTS,
    offset: int = 0,
    count: int = PAGE_SIZE,
) -> dict[str, Any]:
    """The JSON body for one page of DS3 mods. Adult content is always filtered out.

    The query document is the constant :data:`MODS_QUERY`; the search text only ever appears in
    ``variables``. ``offset`` is clamped to >= 0 and ``count`` to 1..PAGE_SIZE.
    """
    if not isinstance(sort, SortOrder):
        raise TypeError(f"sort must be a SortOrder, not {type(sort).__name__}")
    text = normalize_search(search)
    mods_filter: dict[str, Any] = {
        "op": "AND",
        "gameDomainName": [{"value": GAME_DOMAIN, "op": "EQUALS"}],
        "adultContent": [{"value": False, "op": "EQUALS"}],
    }
    if text:
        mods_filter["nameStemmed"] = [{"value": text, "op": "MATCHES"}]
    return {
        "query": MODS_QUERY,
        "operationName": MODS_OPERATION,
        "variables": {
            "filter": mods_filter,
            "sort": [{sort.sort_key: {"direction": "DESC"}}],
            "offset": _clamp(offset, 0),
            "count": _clamp(count, 1, PAGE_SIZE),
        },
    }


# ----- response -----


def _as_int(value: object) -> int | None:
    """An int from an int, an integral float or a short digit string (BigInt); None otherwise."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        text = value.strip()
        digits = text[1:] if text.startswith("-") else text
        if 0 < len(text) <= 20 and digits.isascii() and digits.isdigit():
            return int(text)
    return None


def _count(value: object) -> int:
    number = _as_int(value)
    return number if number is not None and number > 0 else 0


def _parse_datetime(value: object) -> datetime | None:
    """ISO 8601 (``...Z`` or with an offset) to an aware UTC datetime; naive values are taken as UTC."""
    if not isinstance(value, str) or not 0 < len(value) <= 40:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _error_summary(errors: object) -> str:
    """A short, single-line digest of a GraphQL ``errors`` array."""
    items = errors if isinstance(errors, list) else [errors]
    messages = []
    for item in items[:3]:
        message = item.get("message") if isinstance(item, Mapping) else item
        line = _clean_line(message, MAX_ERROR_LENGTH)
        if line:
            messages.append(line)
    return _truncate("; ".join(messages) or "unknown error", MAX_ERROR_LENGTH)


def _parse_mod(node: object) -> NexusMod | None:
    """One node, or None if it is unusable (no positive mod id) or adult content slipped through."""
    if not isinstance(node, Mapping):
        return None
    mod_id = _as_int(node.get("modId"))
    if mod_id is None or mod_id <= 0 or node.get("adultContent") is True:
        return None
    uploader = node.get("uploader")
    mod_category = node.get("modCategory")
    category = _clean_line(mod_category.get("name")) if isinstance(mod_category, Mapping) else ""
    thumbnail = node.get("thumbnailUrl")
    return NexusMod(
        mod_id=mod_id,
        name=_clean_line(node.get("name")),
        summary=_clean_multiline(node.get("summary")),
        author=_clean_line(node.get("author")),
        uploader=_clean_line(uploader.get("name")) if isinstance(uploader, Mapping) else "",
        version=_clean_line(node.get("version")),
        category=category or _clean_line(node.get("category")),
        endorsements=_count(node.get("endorsements")),
        downloads=_count(node.get("downloads")),
        created_at=_parse_datetime(node.get("createdAt")),
        updated_at=_parse_datetime(node.get("updatedAt")),
        thumbnail_url=thumbnail if is_allowed_image_url(thumbnail) else None,
    )


def parse_mods_response(payload: object, offset: int = 0) -> ModPage:
    """Turn a decoded GraphQL response into a :class:`ModPage`.

    A GraphQL ``errors`` array or a response of the wrong shape raises :class:`NexusError`.
    Individual malformed nodes are skipped.
    """
    if not isinstance(payload, Mapping):
        raise NexusError(BAD_RESPONSE_MESSAGE)
    errors = payload.get("errors")
    if errors:
        raise NexusError(f"Nexus Mods reported an error: {_error_summary(errors)}")
    data = payload.get("data")
    page = data.get("mods") if isinstance(data, Mapping) else None
    nodes = page.get("nodes") if isinstance(page, Mapping) else None
    total = _as_int(page.get("totalCount")) if isinstance(page, Mapping) else None
    if not isinstance(nodes, list) or total is None or total < 0:
        raise NexusError(BAD_RESPONSE_MESSAGE)
    start = _clamp(offset, 0)
    mods = tuple(mod for mod in map(_parse_mod, nodes) if mod is not None)
    return ModPage(mods=mods, total=max(total, start + len(mods)), offset=start)


# ----- URLs -----


def is_allowed_image_url(url: object) -> bool:
    """True only for ``https://<something>.nexusmods.com/...`` on the default port, without userinfo.

    Thumbnails come from ``staticdelivery.nexusmods.com``. Anything else (http, other hosts, odd
    ports, ``user@host`` tricks, whitespace, non-ASCII hosts) is refused.
    """
    if not isinstance(url, str) or not 0 < len(url) <= MAX_URL_LENGTH or not url.isascii():
        return False
    if any(ch.isspace() or not ch.isprintable() or ch == "\\" for ch in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or "@" in parts.netloc or port not in (None, 443):
        return False
    host = parts.hostname or ""
    return host.endswith(".nexusmods.com") and len(host) > len(".nexusmods.com")


# ----- transport -----


class _NexusOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to another allowed ``https://*.nexusmods.com`` URL; refuse the rest."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if not is_allowed_image_url(newurl):
            return None  # urllib then raises HTTPError for the 3xx
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def urllib_transport(request: urllib.request.Request, timeout: float) -> Any:
    """Default transport: urllib with the system proxy settings and certificate store."""
    return urllib.request.build_opener(_NexusOnlyRedirects).open(request, timeout=timeout)


def _status_message(code: int) -> str:
    if code == 429:
        return "Nexus Mods is rate limiting requests right now. Please try again later."
    if code in (401, 403):
        return f"Nexus Mods refused the request (HTTP {code}). Please try again later."
    if 500 <= code <= 599:
        return f"Nexus Mods is having problems right now (HTTP {code}). Please try again later."
    return f"Nexus Mods returned an unexpected response (HTTP {code})."


def _connection_message(reason: object) -> str:
    if isinstance(reason, TimeoutError) or (isinstance(reason, str) and "timed out" in reason.lower()):
        return TIMEOUT_MESSAGE
    if isinstance(reason, ssl.SSLError):
        return "Couldn't make a secure connection to Nexus Mods. Check your internet connection and system clock."
    return NO_CONNECTION_MESSAGE


def _read_limited(response: Any, limit: int, too_large: str) -> bytes:
    """Read the whole body, but never more than ``limit`` bytes (plus one to detect overflow)."""
    headers = getattr(response, "headers", None)
    declared = _as_int(headers.get("Content-Length")) if headers is not None else None
    if declared is not None and declared > limit:
        raise NexusError(too_large)
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = response.read(min(_READ_CHUNK, limit + 1 - size))
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        size += len(chunk)
        if size > limit:
            raise NexusError(too_large)


class NexusClient:
    """Talks to the Nexus Mods GraphQL API and its image CDN. Stateless, so safe to share between threads.

    ``transport(request, timeout)`` performs one HTTP request and returns a response object with
    ``read(n)`` (and optionally ``status``, ``headers``, ``close()``), raising urllib's exceptions on
    failure. It defaults to :func:`urllib_transport`; tests pass a fake so they never hit the network.
    """

    def __init__(self, transport: Transport | None = None, *, timeout: float = TIMEOUT_SECONDS) -> None:
        self._transport = transport if transport is not None else urllib_transport
        self._timeout = timeout

    @staticmethod
    def _headers(accept: str) -> dict[str, str]:
        return {
            "Accept": accept,
            "User-Agent": USER_AGENT,
            "Application-Name": APP_NAME,
            "Application-Version": __version__,
        }

    def search_mods(
        self,
        search: str = "",
        sort: SortOrder = SortOrder.ENDORSEMENTS,
        offset: int = 0,
        count: int = PAGE_SIZE,
    ) -> ModPage:
        """One page of non-adult DS3 mods, optionally filtered by name. One HTTP request."""
        body = build_mods_request(search, sort, offset, count)
        headers = {**self._headers("application/json"), "Content-Type": "application/json"}
        request = urllib.request.Request(
            GRAPHQL_URL, data=json.dumps(body).encode("ascii"), headers=headers, method="POST"
        )
        raw = self._send(request, MAX_RESPONSE_BYTES, "Nexus Mods sent more data than expected, so it was ignored.")
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise NexusError("Nexus Mods sent a response that couldn't be read. Please try again later.") from exc
        return parse_mods_response(payload, body["variables"]["offset"])

    def fetch_image(self, url: str) -> bytes:
        """The bytes of a thumbnail. Only allowlisted Nexus Mods URLs are fetched, up to ``MAX_IMAGE_BYTES``."""
        if not is_allowed_image_url(url):
            raise NexusError("The preview image is not hosted on Nexus Mods, so it was not loaded.")
        request = urllib.request.Request(url, headers=self._headers("image/webp,image/*"), method="GET")
        data = self._send(request, MAX_IMAGE_BYTES, "The preview image is too large to show.")
        if not data:
            raise NexusError("The preview image was empty.")
        return data

    def _send(self, request: urllib.request.Request, limit: int, too_large: str) -> bytes:
        """Perform ``request`` and return its body; every failure becomes a NexusError."""
        try:
            response = self._transport(request, self._timeout)
        except urllib.error.HTTPError as exc:
            raise NexusError(_status_message(exc.code)) from exc
        except urllib.error.URLError as exc:
            raise NexusError(_connection_message(exc.reason)) from exc
        except TimeoutError as exc:
            raise NexusError(TIMEOUT_MESSAGE) from exc
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise NexusError(NO_CONNECTION_MESSAGE) from exc
        try:
            status = getattr(response, "status", None)
            if isinstance(status, int) and not 200 <= status <= 299:
                raise NexusError(_status_message(status))
            return _read_limited(response, limit, too_large)
        except TimeoutError as exc:
            raise NexusError(TIMEOUT_MESSAGE) from exc
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise NexusError("The connection to Nexus Mods was interrupted. Please try again.") from exc
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # closing a broken connection must not hide the real outcome
                    pass


# ===== v1 account API (personal API key): account check, file info, download links =====

EXPIRED_LINK_MESSAGE = "This download link has expired. Click 'Mod Manager Download' on Nexus again."
BAD_KEY_MESSAGE = "Nexus Mods did not accept your API key. Check the personal API key in Settings."
_RL_HEADERS = {
    "hourly_limit": "X-RL-Hourly-Limit",
    "hourly_remaining": "X-RL-Hourly-Remaining",
    "hourly_reset": "X-RL-Hourly-Reset",
    "daily_limit": "X-RL-Daily-Limit",
    "daily_remaining": "X-RL-Daily-Remaining",
    "daily_reset": "X-RL-Daily-Reset",
}


@dataclass(frozen=True)
class RateLimit:
    """The ``X-RL-*`` headers of a v1 response. Counts are ints; resets are the server's text (a date)."""

    hourly_limit: int | None = None
    hourly_remaining: int | None = None
    hourly_reset: str | None = None
    daily_limit: int | None = None
    daily_remaining: int | None = None
    daily_reset: str | None = None

    @property
    def is_empty(self) -> bool:
        return all(getattr(self, name) is None for name in _RL_HEADERS)


def parse_rate_limit(headers: object) -> RateLimit | None:
    """Read the ``X-RL-*`` headers from a mapping or ``email.message.Message``; None if there are none."""
    get = getattr(headers, "get", None)
    if not callable(get):
        return None
    values: dict[str, Any] = {}
    for attr, header in _RL_HEADERS.items():
        raw = get(header)
        if raw is None:
            raw = get(header.lower())
        if attr.endswith("_reset"):
            values[attr] = _clean_line(raw, 64) or None
        else:
            number = _as_int(raw.strip() if isinstance(raw, str) else raw)
            values[attr] = number if number is not None and number >= 0 else None
    limit = RateLimit(**values)
    return None if limit.is_empty else limit


class NexusApiError(NexusError):
    """A v1 request was refused; ``status`` is the HTTP code (None for network errors)."""

    def __init__(self, message: str, *, status: int | None = None, rate_limit: RateLimit | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.rate_limit = rate_limit


@dataclass(frozen=True)
class NexusAccount:
    """Who the API key belongs to. Nothing else from the validate response (e-mail, the key) is kept."""

    user_id: int
    name: str
    is_premium: bool


@dataclass(frozen=True)
class NexusFileInfo:
    """One mod file. ``size_bytes`` is advisory (Nexus has used several units over time); None if unknown."""

    file_id: int
    name: str
    version: str
    file_name: str
    size_bytes: int | None
    category: str


@dataclass(frozen=True)
class NexusModInfo:
    mod_id: int
    name: str
    version: str


def is_allowed_download_url(url: object) -> bool:
    """True only for ``https`` on the default port to ``nexusmods.com`` / ``nexus-cdn.com`` or a subdomain.

    No userinfo, no backslashes or control characters, ASCII host. Spaces and other unsafe characters
    in the path are tolerated here (Nexus file names contain spaces); :func:`normalize_download_url`
    percent-encodes them before the request.
    """
    if not isinstance(url, str) or not 0 < len(url) <= MAX_URL_LENGTH:
        return False
    if any(unicodedata.category(ch) == "Cc" or ch == "\\" for ch in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or "@" in parts.netloc or port not in (None, 443):
        return False
    host = (parts.hostname or "").rstrip(".")
    if not host.isascii() or not host:
        return False
    return any(host == suffix or host.endswith("." + suffix) for suffix in DOWNLOAD_HOST_SUFFIXES)


def download_url_host(url: object) -> str:
    """The host part of a URL for messages (cleaned, never empty)."""
    try:
        host = urlsplit(url).hostname if isinstance(url, str) else None
    except ValueError:
        host = None
    return _clean_line(host or "", 120) or "an unknown host"


def normalize_download_url(url: str) -> str:
    """Percent-encode spaces and non-ASCII in the path and query so ``http.client`` accepts the URL."""
    parts = urlsplit(url)
    path = quote(parts.path, safe="/%:@!$&'()*+,;=~-._")
    query = quote(parts.query, safe="=&%:@!$'()*+,;/?~-._")
    return urlunsplit((parts.scheme, parts.netloc, path, query, ""))


def _check_id(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"Invalid Nexus {what}: {value!r}")
    return value


def _parse_size_bytes(payload: Mapping) -> int | None:
    """``size_in_bytes``, else ``size_kb`` * 1024, else ``size`` taken as KB. None if none is usable."""
    in_bytes = _as_int(payload.get("size_in_bytes"))
    if in_bytes is not None and in_bytes > 0:
        return in_bytes
    for key in ("size_kb", "size"):
        kb = _as_int(payload.get(key))
        if kb is not None and kb > 0:
            return kb * 1024
    return None


class NexusAccountClient:
    """The Nexus Mods v1 API with the user's personal API key. Thread-safe (no mutable state).

    ``transport`` is the same callable as for :class:`NexusClient` (default :func:`urllib_transport`,
    which only follows redirects to ``https://*.nexusmods.com``). The key is sent only to
    ``api.nexusmods.com`` and is never put in a message, ``repr`` or exception.
    """

    def __init__(self, api_key: str, transport: Transport | None = None, *, timeout: float = TIMEOUT_SECONDS) -> None:
        if (
            not isinstance(api_key, str)
            or not 0 < len(api_key) <= MAX_API_KEY_LENGTH
            or not api_key.isascii()
            or any(not ch.isprintable() or ch.isspace() for ch in api_key)
        ):
            raise NexusApiError("The Nexus API key in Settings is not valid. Copy it again from your Nexus Mods account.")
        self.__api_key = api_key
        self._transport = transport if transport is not None else urllib_transport
        self._timeout = timeout

    def __repr__(self) -> str:
        return "NexusAccountClient(api_key=<hidden>)"

    def __reduce__(self):  # never pickle the key into a cache or crash dump
        raise TypeError("NexusAccountClient cannot be pickled")

    # ----- endpoints -----

    def validate_key(self) -> NexusAccount:
        """``GET users/validate.json``: whose key this is."""
        payload = self._get_json("users/validate.json", {
            404: "Nexus Mods could not check your API key right now. Please try again later.",
        })
        if not isinstance(payload, Mapping):
            raise NexusApiError(BAD_RESPONSE_MESSAGE)
        user_id = _as_int(payload.get("user_id"))
        if user_id is None or user_id <= 0:
            raise NexusApiError(BAD_RESPONSE_MESSAGE)
        premium = payload.get("is_premium")
        if not isinstance(premium, bool):
            premium = payload.get("is_premium?")
        return NexusAccount(user_id=user_id, name=_clean_line(payload.get("name")), is_premium=premium is True)

    def mod_info(self, mod_id: int) -> NexusModInfo:
        """``GET games/darksouls3/mods/{mod_id}.json``: the mod's name and version."""
        mod_id = _check_id(mod_id, "mod id")
        payload = self._get_json(f"games/{GAME_DOMAIN}/mods/{mod_id}.json", {
            404: "Nexus Mods could not find this mod. It may have been removed or hidden.",
        })
        if not isinstance(payload, Mapping):
            raise NexusApiError(BAD_RESPONSE_MESSAGE)
        return NexusModInfo(mod_id=mod_id, name=_clean_line(payload.get("name")), version=_clean_line(payload.get("version")))

    def file_info(self, mod_id: int, file_id: int) -> NexusFileInfo:
        """``GET games/darksouls3/mods/{mod_id}/files/{file_id}.json``."""
        mod_id, file_id = _check_id(mod_id, "mod id"), _check_id(file_id, "file id")
        payload = self._get_json(f"games/{GAME_DOMAIN}/mods/{mod_id}/files/{file_id}.json", {
            404: "Nexus Mods could not find this mod file. It may have been removed or hidden.",
        })
        if not isinstance(payload, Mapping):
            raise NexusApiError(BAD_RESPONSE_MESSAGE)
        reported = _as_int(payload.get("file_id"))
        if reported is not None and reported != file_id:
            raise NexusApiError(BAD_RESPONSE_MESSAGE)
        return NexusFileInfo(
            file_id=file_id,
            name=_clean_line(payload.get("name")),
            version=_clean_line(payload.get("version")) or _clean_line(payload.get("mod_version")),
            file_name=_clean_line(payload.get("file_name")),
            size_bytes=_parse_size_bytes(payload),
            category=_clean_line(payload.get("category_name")),
        )

    def download_urls(self, link: "NxmLink") -> list[str]:
        """``GET .../files/{file_id}/download_link.json?key=..&expires=..``: allowed CDN URLs, preferred first.

        URLs on hosts outside :data:`DOWNLOAD_HOST_SUFFIXES` (or not https) are dropped; if none is
        left the error names the refused host.
        """
        if not link.is_ds3:
            raise NexusApiError(f"This link is for the game {link.game!r}, not Dark Souls III.")
        mod_id, file_id = _check_id(link.mod_id, "mod id"), _check_id(link.file_id, "file id")
        query = urlencode({"key": link.key, "expires": str(link.expires)})
        payload = self._get_json(f"games/{GAME_DOMAIN}/mods/{mod_id}/files/{file_id}/download_link.json?{query}", {
            400: "Nexus Mods did not accept this download link (it may belong to another account or file). "
                 "Click 'Mod Manager Download' on Nexus again.",
            403: "Nexus Mods refused the download. Free accounts must start each download with the "
                 "'Mod Manager Download' button on the mod's Files tab.",
            404: "Nexus Mods could not find this mod file. It may have been removed or hidden.",
            410: EXPIRED_LINK_MESSAGE,
        })
        if not isinstance(payload, list):
            raise NexusApiError(BAD_RESPONSE_MESSAGE)
        allowed: list[str] = []
        refused: list[str] = []
        for entry in payload[:20]:
            uri = entry.get("URI") if isinstance(entry, Mapping) else None
            if not isinstance(uri, str):
                continue
            if is_allowed_download_url(uri):
                allowed.append(normalize_download_url(uri))
            else:
                refused.append(download_url_host(uri))
        if allowed:
            return allowed
        if refused:
            raise NexusApiError(
                f"Nexus Mods offered the download only from an untrusted host ({refused[0]}), so nothing was downloaded."
            )
        raise NexusApiError("Nexus Mods did not offer any download location for this file.")

    # ----- transport -----

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Application-Name": APP_NAME,
            "Application-Version": __version__,
            "apikey": self.__api_key,
        }

    def _get_json(self, path: str, overrides: Mapping[int, str]) -> Any:
        """GET ``API_V1_URL/path`` and decode JSON. Exceptions are raised ``from None`` so no request
        detail (headers, the nxm key in the URL) can travel with them."""
        request = urllib.request.Request(f"{API_V1_URL}/{path}", headers=self._headers(), method="GET")
        error: NexusApiError | None = None
        try:
            response = self._transport(request, self._timeout)
        except urllib.error.HTTPError as exc:
            error = NexusApiError(_v1_status_message(exc.code, overrides, exc.headers), status=exc.code,
                                  rate_limit=parse_rate_limit(exc.headers))
            _close_quietly(exc)
        except urllib.error.URLError as exc:
            error = NexusApiError(_connection_message(exc.reason))
        except TimeoutError:
            error = NexusApiError(TIMEOUT_MESSAGE)
        except NexusError as exc:  # e.g. a refused redirect from the transport
            error = NexusApiError(str(exc))
        except (OSError, http.client.HTTPException, ValueError):
            error = NexusApiError(NO_CONNECTION_MESSAGE)
        if error is not None:
            raise error from None
        try:
            status = getattr(response, "status", None)
            headers = getattr(response, "headers", None)
            if isinstance(status, int) and not 200 <= status <= 299:
                error = NexusApiError(_v1_status_message(status, overrides, headers), status=status,
                                      rate_limit=parse_rate_limit(headers))
            else:
                raw = _read_limited(response, MAX_V1_RESPONSE_BYTES, "Nexus Mods sent more data than expected, so it was ignored.")
        except NexusError as exc:
            error = NexusApiError(str(exc))
        except TimeoutError:
            error = NexusApiError(TIMEOUT_MESSAGE)
        except (OSError, http.client.HTTPException, ValueError):
            error = NexusApiError("The connection to Nexus Mods was interrupted. Please try again.")
        finally:
            _close_quietly(response)
        if error is not None:
            raise error from None
        try:
            return json.loads(raw)
        except (ValueError, RecursionError):
            pass
        raise NexusApiError("Nexus Mods sent a response that couldn't be read. Please try again later.")


def _close_quietly(obj: object) -> None:
    close = getattr(obj, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # closing a broken connection must not hide the real outcome
            pass


def _v1_status_message(code: int, overrides: Mapping[int, str], headers: object = None) -> str:
    if code in overrides:
        return overrides[code]
    if code == 401:
        return BAD_KEY_MESSAGE
    if code == 403:
        return "Nexus Mods refused the request (HTTP 403). Check the API key in Settings."
    if code == 404:
        return "Nexus Mods could not find what was asked for (HTTP 404)."
    if code == 410:
        return EXPIRED_LINK_MESSAGE
    if code == 429:
        limit = parse_rate_limit(headers)
        when = ""
        if limit is not None:
            if limit.daily_remaining == 0 and limit.hourly_remaining != 0:
                reset = limit.daily_reset or limit.hourly_reset
            else:
                reset = limit.hourly_reset or limit.daily_reset
            when = f" The limit resets at {reset}." if reset else ""
        return f"Nexus Mods is rate limiting your account (too many API requests).{when} Please try again later."
    return _status_message(code)
