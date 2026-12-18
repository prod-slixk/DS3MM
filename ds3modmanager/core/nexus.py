"""Read-only client for the public Nexus Mods GraphQL API: Dark Souls III mod listings.

Pure Python (no Qt), ``urllib`` only, no API key. Requests are made only when the caller asks,
one page at a time; nothing is cached, polled or prefetched here. User text travels only in the
GraphQL ``variables``, never in the query document. Responses are read with a size cap and parsed
defensively: every failure the user could hit becomes a :class:`NexusError` with a friendly message.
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
from typing import Any
from urllib.parse import urlsplit

from .. import __version__

GRAPHQL_URL = "https://api.nexusmods.com/v2/graphql"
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
