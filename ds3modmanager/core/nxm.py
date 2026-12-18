"""``nxm://`` links from the Nexus website's "Mod Manager Download" button, and the Windows handler for them.

Pure Python (no Qt). :func:`parse_nxm` accepts only mod-file links of the exact form
``nxm://<game>/mods/<modId>/files/<fileId>?key=<k>&expires=<epoch>&user_id=<id>`` and refuses
collections, OAuth callbacks, premium pages and anything with odd characters. The download ``key``
is a per-user secret, so it is masked in every ``repr``.

Handler registration only ever touches ``HKEY_CURRENT_USER\\Software\\Classes\\nxm`` and goes through an
injectable :class:`RegistryBackend`; tests use a fake. Before overwriting, the whole existing key
tree is captured in a :class:`HandlerRecord` so :func:`restore_handler` can put back exactly what
was there. Links for other games are passed on to that previous handler with
:func:`build_forward_command`, which never involves a shell.
"""
from __future__ import annotations

import base64
import binascii
import json
import math
import ntpath
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

DS3_GAME = "darksouls3"
NXM_KEY_PATH = r"Software\Classes\nxm"  # under HKEY_CURRENT_USER only
MAX_URL_LENGTH = 2048
URL_PROTOCOL_DESCRIPTION = "URL:NXM Protocol"

# Registry value types (same numbers as winreg, so the module also works where winreg is missing).
REG_NONE, REG_SZ, REG_EXPAND_SZ, REG_BINARY, REG_DWORD, REG_MULTI_SZ, REG_QWORD = 0, 1, 2, 3, 4, 7, 11
_STRING_TYPES = (REG_SZ, REG_EXPAND_SZ)
_INT_TYPES = (REG_DWORD, REG_QWORD)

_URL_CHARS_RE = re.compile(r"[A-Za-z0-9:/?=&._~\-]+")
_GAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-]{0,63}")
_PATH_RE = re.compile(r"/mods/([0-9]{1,12})/files/([0-9]{1,12})/?")
_KEY_RE = re.compile(r"[A-Za-z0-9_\-]{1,512}")
_INT_RE = re.compile(r"[1-9][0-9]{0,15}")
_EXTRA_NAME_RE = re.compile(r"[A-Za-z0-9_]{1,32}")
_EXTRA_VALUE_RE = re.compile(r"[A-Za-z0-9._~\-]{0,256}")
_MAX_EXTRA_PARAMS = 16
_REQUIRED_PARAMS = ("key", "expires", "user_id")
_PLACEHOLDER_RE = re.compile(r"%[1lL*]")

# Limits on a captured registry tree: anything bigger is refused rather than half-backed-up.
_MAX_DEPTH = 8
_MAX_KEYS = 64
_MAX_VALUES = 256
_MAX_TEXT = 32 * 1024
_MAX_BINARY = 64 * 1024
_MAX_COMMAND_LENGTH = 32 * 1024
_JSON_FORMAT = 1


class NxmError(Exception):
    """An nxm link or the nxm handler registration was refused or failed."""


# ----- links -----


@dataclass(frozen=True)
class NxmLink:
    """One parsed mod-file link. ``key`` is secret: it is left out of ``repr``. ``game`` is lower-case."""

    game: str
    mod_id: int
    file_id: int
    key: str = field(repr=False)
    expires: int
    user_id: int

    def __repr__(self) -> str:
        return (
            f"NxmLink(game={self.game!r}, mod_id={self.mod_id}, file_id={self.file_id}, key='***', "
            f"expires={self.expires}, user_id={self.user_id})"
        )

    __str__ = __repr__

    @property
    def is_ds3(self) -> bool:
        return self.game == DS3_GAME

    @property
    def expires_at(self) -> float:
        """Expiry in epoch seconds. Values above 1e12 are taken to be milliseconds."""
        return self.expires / 1000.0 if self.expires > 1e12 else float(self.expires)

    def is_expired(self, now: float) -> bool:
        """True once ``now`` (epoch seconds, e.g. ``time.time()``) has reached the expiry."""
        return not math.isfinite(now) or now >= self.expires_at


def _bad(why: str) -> NxmError:
    return NxmError(f"This is not a valid Nexus Mods download link: {why}.")


def parse_nxm(url: str) -> NxmLink:
    """Parse and strictly validate a mod-file ``nxm://`` link for any game.

    Accepted: ``nxm://<game>/mods/<int>/files/<int>[/]?key=..&expires=..&user_id=..`` with
    ``key`` matching ``[A-Za-z0-9_-]{1,512}``, positive integers, at most 2048 printable ASCII
    characters from a conservative set (no whitespace, quotes, ``%``, ``\\``, ``^`` ...). Extra simple
    ``name=value`` parameters (Nexus adds some, e.g. ``view``) are allowed and ignored.
    """
    if not isinstance(url, str):
        raise _bad("not text")
    if not url or len(url) > MAX_URL_LENGTH:
        raise _bad("empty or too long")
    if not _URL_CHARS_RE.fullmatch(url):
        raise _bad("it contains characters that never appear in a Nexus link")
    if url[:6].lower() != "nxm://":
        raise _bad("it does not start with nxm://")
    rest = url[6:]
    if "?" not in rest:
        raise _bad("it has no download key")
    location, query = rest.split("?", 1)
    host, sep, path = location.partition("/")
    if not sep:
        raise _bad("it does not point at a mod file")
    if not _GAME_RE.fullmatch(host):
        raise _bad(f"the game part {host!r} is not valid")
    match = _PATH_RE.fullmatch("/" + path)
    if match is None:
        raise _bad(f"only links to a single mod file are supported (game {host!r})")
    mod_id, file_id = (int(match.group(i)) for i in (1, 2))
    if mod_id <= 0 or file_id <= 0:
        raise _bad("the mod and file ids must be positive")
    params: dict[str, str] = {}
    extras = 0
    for part in query.split("&"):
        name, eq, value = part.partition("=")
        if not eq or not _EXTRA_NAME_RE.fullmatch(name):
            raise _bad("its parameters are malformed")
        if name in params:
            raise _bad(f"the parameter {name!r} appears twice")
        if name not in _REQUIRED_PARAMS:
            extras += 1
            if extras > _MAX_EXTRA_PARAMS or not _EXTRA_VALUE_RE.fullmatch(value):
                raise _bad("its parameters are malformed")
        params[name] = value
    missing = [name for name in _REQUIRED_PARAMS if name not in params]
    if missing:
        raise _bad(f"it is missing {', '.join(missing)}")
    if not _KEY_RE.fullmatch(params["key"]):
        raise _bad("its download key is malformed")
    for name in ("expires", "user_id"):
        if not _INT_RE.fullmatch(params[name]):
            raise _bad(f"its {name} value is not a positive number")
    return NxmLink(
        game=host.lower(),
        mod_id=mod_id,
        file_id=file_id,
        key=params["key"],
        expires=int(params["expires"]),
        user_id=int(params["user_id"]),
    )


# ----- registry snapshot model -----


@dataclass(frozen=True)
class RegValue:
    """One registry value. ``name`` is ``""`` for the key's default value."""

    name: str
    type: int
    data: str | int | bytes | tuple[str, ...] | None


@dataclass(frozen=True)
class RegKey:
    """A registry key with its values and subkeys, captured recursively."""

    name: str
    values: tuple[RegValue, ...] = ()
    subkeys: tuple["RegKey", ...] = ()

    def value(self, name: str) -> RegValue | None:
        for item in self.values:
            if item.name.casefold() == name.casefold():
                return item
        return None

    def subkey(self, *names: str) -> "RegKey | None":
        node: RegKey | None = self
        for wanted in names:
            node = next((k for k in node.subkeys if k.name.casefold() == wanted.casefold()), None) if node else None
        return node


def _string_value(key: RegKey | None, name: str = "") -> str | None:
    item = key.value(name) if key is not None else None
    if item is None or item.type not in _STRING_TYPES or not isinstance(item.data, str):
        return None
    return item.data


def _check_tree(tree: RegKey) -> None:
    """Refuse trees that are too big, too deep, or have names/values the backend cannot round-trip."""
    counts = {"keys": 0, "values": 0}

    def visit(key: RegKey, depth: int) -> None:
        if depth > _MAX_DEPTH:
            raise NxmError("The existing nxm handler registration is too deeply nested to back up safely.")
        counts["keys"] += 1
        counts["values"] += len(key.values)
        if counts["keys"] > _MAX_KEYS or counts["values"] > _MAX_VALUES:
            raise NxmError("The existing nxm handler registration is too large to back up safely.")
        if not isinstance(key.name, str) or not key.name or len(key.name) > 255 or "\\" in key.name or not key.name.isprintable():
            raise NxmError("The existing nxm handler registration has a key name that cannot be backed up.")
        for item in key.values:
            _check_value(item)
        for child in key.subkeys:
            visit(child, depth + 1)

    visit(tree, 0)


def _check_value(item: RegValue) -> None:
    def fail() -> NxmError:
        return NxmError("The existing nxm handler registration has a value that cannot be backed up.")

    if not isinstance(item.name, str) or len(item.name) > 16383 or "\x00" in item.name:
        raise fail()
    if not isinstance(item.type, int) or isinstance(item.type, bool) or not 0 <= item.type <= 0xFFFF:
        raise fail()
    data = item.data
    if item.type in _STRING_TYPES:
        ok = isinstance(data, str) and len(data) <= _MAX_TEXT
    elif item.type == REG_DWORD:
        ok = isinstance(data, int) and not isinstance(data, bool) and 0 <= data <= 0xFFFFFFFF
    elif item.type == REG_QWORD:
        ok = isinstance(data, int) and not isinstance(data, bool) and 0 <= data <= 0xFFFFFFFFFFFFFFFF
    elif item.type == REG_MULTI_SZ:
        ok = isinstance(data, tuple) and all(isinstance(s, str) for s in data) and sum(map(len, data)) <= _MAX_TEXT
    else:
        ok = data is None or (isinstance(data, bytes) and len(data) <= _MAX_BINARY)
    if not ok:
        raise fail()


@dataclass(frozen=True)
class HandlerRecord:
    """The ``nxm`` key as it was found: the full tree (for an exact restore) plus convenient views of it."""

    tree: RegKey

    @property
    def description(self) -> str | None:
        return _string_value(self.tree)

    @property
    def has_url_protocol(self) -> bool:
        return self.tree.value("URL Protocol") is not None

    @property
    def command(self) -> str | None:
        """``shell\\open\\command`` default value: the command line Windows runs for a link."""
        return _string_value(self.tree.subkey("shell", "open", "command"))

    @property
    def command_is_expandable(self) -> bool:
        """True if the command is REG_EXPAND_SZ (``%SystemRoot%``-style variables must be expanded first)."""
        command = self.tree.subkey("shell", "open", "command")
        item = command.value("") if command is not None else None
        return item is not None and item.type == REG_EXPAND_SZ

    @property
    def icon(self) -> str | None:
        return _string_value(self.tree.subkey("DefaultIcon"))

    @property
    def program(self) -> str | None:
        """The executable named at the start of :attr:`command` (quoted or not), or None."""
        return command_program(self.command) if self.command else None

    def points_to(self, exe_path: str | Path) -> bool:
        """True if :attr:`command` starts this exact executable (compared case-insensitively, normalized)."""
        program = self.program
        return program is not None and _same_file_name(program, str(exe_path))

    def forward_command(self, url: str) -> str:
        """:func:`build_forward_command` for this handler, with REG_EXPAND_SZ variables expanded first."""
        command = self.command
        if command is None:
            raise NxmError("The previous nxm handler has no command to pass the link to.")
        if self.command_is_expandable:
            command = ntpath.expandvars(command)
        return build_forward_command(command, url)


def command_program(command: str) -> str | None:
    """The first token of a Windows command line: the quoted part, or everything up to the first space."""
    text = command.strip()
    if not text:
        return None
    if text.startswith('"'):
        end = text.find('"', 1)
        return text[1:end] if end > 1 else None
    return text.split(" ", 1)[0] or None


def _same_file_name(a: str, b: str) -> bool:
    def norm(p: str) -> str:
        return ntpath.normcase(ntpath.normpath(p.strip()))

    return norm(a) == norm(b)


# ----- JSON (Settings.nxm_previous_handler) -----


def _value_to_json(item: RegValue) -> dict[str, Any]:
    out: dict[str, Any] = {"name": item.name, "type": item.type}
    if isinstance(item.data, bytes):
        out["data_b64"] = base64.b64encode(item.data).decode("ascii")
    elif isinstance(item.data, tuple):
        out["data"] = list(item.data)
    else:
        out["data"] = item.data
    return out


def _key_to_json(key: RegKey) -> dict[str, Any]:
    return {
        "name": key.name,
        "values": [_value_to_json(v) for v in key.values],
        "subkeys": [_key_to_json(k) for k in key.subkeys],
    }


def _value_from_json(raw: object) -> RegValue:
    if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not isinstance(raw.get("type"), int):
        raise ValueError("bad value")
    kind = raw["type"]
    if "data_b64" in raw:
        if not isinstance(raw["data_b64"], str):
            raise ValueError("bad binary data")
        data: Any = base64.b64decode(raw["data_b64"].encode("ascii"), validate=True)
        if kind in _STRING_TYPES or kind in _INT_TYPES or kind == REG_MULTI_SZ:
            raise ValueError("binary data for a non-binary type")
    else:
        data = raw.get("data")
        if isinstance(data, list):
            data = tuple(data)
        if kind not in _STRING_TYPES and kind not in _INT_TYPES and kind != REG_MULTI_SZ and data is not None:
            raise ValueError("non-binary data for a binary type")
    item = RegValue(name=raw["name"], type=kind, data=data)
    _check_value(item)
    return item


def _key_from_json(raw: object, depth: int = 0) -> RegKey:
    if depth > _MAX_DEPTH or not isinstance(raw, dict) or not isinstance(raw.get("name"), str):
        raise ValueError("bad key")
    values, subkeys = raw.get("values", []), raw.get("subkeys", [])
    if not isinstance(values, list) or not isinstance(subkeys, list):
        raise ValueError("bad key")
    return RegKey(
        name=raw["name"],
        values=tuple(_value_from_json(v) for v in values),
        subkeys=tuple(_key_from_json(k, depth + 1) for k in subkeys),
    )


def dump_previous_handler(record: HandlerRecord | None) -> str:
    """JSON for ``Settings.nxm_previous_handler``. ``None`` (nothing was registered before) is stored too."""
    payload = {"format": _JSON_FORMAT, "previous": _key_to_json(record.tree) if record is not None else None}
    return json.dumps(payload, separators=(",", ":"))


def load_previous_handler(text: str) -> HandlerRecord | None:
    """Inverse of :func:`dump_previous_handler`; raises :class:`NxmError` for anything malformed."""
    try:
        raw = json.loads(text)
        if not isinstance(raw, dict) or raw.get("format") != _JSON_FORMAT or "previous" not in raw:
            raise ValueError("bad envelope")
        if raw["previous"] is None:
            return None
        tree = _key_from_json(raw["previous"])
        _check_tree(tree)
    except (ValueError, TypeError, binascii.Error, RecursionError, UnicodeEncodeError, NxmError) as exc:
        raise NxmError("The saved record of the previous nxm handler is damaged, so it cannot be restored.") from exc
    return HandlerRecord(tree=tree)


# ----- registry backend -----


class RegistryBackend(Protocol):
    """Reads and writes exactly one key tree: ``HKCU\\Software\\Classes\\nxm``. Nothing else is reachable."""

    def read_tree(self) -> RegKey | None:
        """The whole ``nxm`` tree, or None if the key does not exist."""

    def delete_tree(self) -> None:
        """Delete the ``nxm`` key and everything below it. A missing key is not an error."""

    def write_tree(self, tree: RegKey) -> None:
        """Create the ``nxm`` key (``tree.name`` is ignored) with ``tree``'s values and subkeys."""


class WinRegBackend:
    """The real registry through ``winreg``, fixed to ``HKEY_CURRENT_USER\\Software\\Classes\\nxm``."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise NxmError("Registering as the nxm link handler is only possible on Windows.")
        import winreg

        self._winreg = winreg

    def _read(self, handle: Any, name: str, depth: int, counts: dict[str, int]) -> RegKey:
        wr = self._winreg
        if depth > _MAX_DEPTH:
            raise NxmError("The existing nxm handler registration is too deeply nested to back up safely.")
        counts["keys"] += 1
        values: list[RegValue] = []
        index = 0
        while True:
            try:
                vname, data, vtype = wr.EnumValue(handle, index)
            except OSError:
                break
            index += 1
            counts["values"] += 1
            if counts["values"] > _MAX_VALUES:
                raise NxmError("The existing nxm handler registration is too large to back up safely.")
            if isinstance(data, list):
                data = tuple(data)
            values.append(RegValue(name=vname, type=vtype, data=data))
        subkeys: list[RegKey] = []
        index = 0
        while True:
            try:
                child = wr.EnumKey(handle, index)
            except OSError:
                break
            index += 1
            if counts["keys"] >= _MAX_KEYS:
                raise NxmError("The existing nxm handler registration is too large to back up safely.")
            with wr.OpenKey(handle, child, 0, wr.KEY_READ) as sub:
                subkeys.append(self._read(sub, child, depth + 1, counts))
        return RegKey(name=name, values=tuple(values), subkeys=tuple(subkeys))

    def read_tree(self) -> RegKey | None:
        wr = self._winreg
        try:
            handle = wr.OpenKey(wr.HKEY_CURRENT_USER, NXM_KEY_PATH, 0, wr.KEY_READ)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise NxmError(f"Could not read the nxm handler registration ({exc.strerror or exc}).") from exc
        try:
            with handle:
                return self._read(handle, "nxm", 0, {"keys": 0, "values": 0})
        except OSError as exc:
            raise NxmError(f"Could not read the nxm handler registration ({exc.strerror or exc}).") from exc

    def _delete(self, parent: Any, name: str) -> None:
        wr = self._winreg
        try:
            handle = wr.OpenKey(parent, name, 0, wr.KEY_READ | wr.KEY_WRITE)
        except FileNotFoundError:
            return
        with handle:
            while True:
                try:
                    child = wr.EnumKey(handle, 0)
                except OSError:
                    break
                self._delete(handle, child)
        wr.DeleteKey(parent, name)

    def delete_tree(self) -> None:
        wr = self._winreg
        parent_path, leaf = NXM_KEY_PATH.rsplit("\\", 1)
        try:
            with wr.OpenKey(wr.HKEY_CURRENT_USER, parent_path, 0, wr.KEY_READ | wr.KEY_WRITE) as parent:
                self._delete(parent, leaf)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise NxmError(f"Could not remove the nxm handler registration ({exc.strerror or exc}).") from exc

    def _write(self, handle: Any, key: RegKey) -> None:
        wr = self._winreg
        for item in key.values:
            data = list(item.data) if isinstance(item.data, tuple) else item.data
            wr.SetValueEx(handle, item.name, 0, item.type, data)
        for child in key.subkeys:
            with wr.CreateKeyEx(handle, child.name, 0, wr.KEY_READ | wr.KEY_WRITE) as sub:
                self._write(sub, child)

    def write_tree(self, tree: RegKey) -> None:
        wr = self._winreg
        try:
            with wr.CreateKeyEx(wr.HKEY_CURRENT_USER, NXM_KEY_PATH, 0, wr.KEY_READ | wr.KEY_WRITE) as handle:
                self._write(handle, tree)
        except OSError as exc:
            raise NxmError(f"Could not write the nxm handler registration ({exc.strerror or exc}).") from exc


def default_backend() -> RegistryBackend:
    return WinRegBackend()


# ----- registration -----


def _quote_arg(arg: str, what: str) -> str:
    if '"' in arg or "\x00" in arg or "\n" in arg or "\r" in arg:
        raise NxmError(f"The {what} may not contain quotes or line breaks.")
    return f'"{arg}"'


def handler_tree(exe_path: str | Path, extra_args: Sequence[str] = ()) -> RegKey:
    """The ``nxm`` tree this app writes: ``"<exe>" [args] "%1"`` with the exe's first icon."""
    exe = str(exe_path)
    if not ntpath.isabs(exe) and not os.path.isabs(exe):
        raise NxmError("The program registered for nxm links must be given as an absolute path.")
    exe_q = _quote_arg(exe, "program path")
    args = " ".join(_quote_arg(a, "program argument") for a in extra_args)
    command = f"{exe_q} {args} \"%1\"" if args else f"{exe_q} \"%1\""
    return RegKey(
        name="nxm",
        values=(RegValue("", REG_SZ, URL_PROTOCOL_DESCRIPTION), RegValue("URL Protocol", REG_SZ, "")),
        subkeys=(
            RegKey(name="DefaultIcon", values=(RegValue("", REG_SZ, f"{exe_q},0"),)),
            RegKey(name="shell", subkeys=(
                RegKey(name="open", subkeys=(
                    RegKey(name="command", values=(RegValue("", REG_SZ, command),)),
                )),
            )),
        ),
    )


def read_handler(*, backend: RegistryBackend | None = None) -> HandlerRecord | None:
    """The current per-user ``nxm`` registration (HKCU only), or None if there is none."""
    tree = (backend or default_backend()).read_tree()
    if tree is None:
        return None
    _check_tree(tree)
    return HandlerRecord(tree=tree)


def is_registered_to(exe_path: str | Path, *, backend: RegistryBackend | None = None) -> bool:
    """True if HKCU's ``nxm`` handler is a URL protocol whose command starts ``exe_path``."""
    record = read_handler(backend=backend)
    return record is not None and record.has_url_protocol and record.points_to(exe_path)


def register_handler(
    exe_path: str | Path,
    *,
    extra_args: Sequence[str] = (),
    backend: RegistryBackend | None = None,
    before_write: Callable[[HandlerRecord | None], None] | None = None,
) -> HandlerRecord | None:
    """Make ``exe_path`` the nxm handler for the current user; return what was registered before.

    ``before_write(previous)`` runs after the old tree has been captured and before anything is
    changed, so the caller can persist :func:`dump_previous_handler` first (crash-safe); if it raises,
    nothing is written. If the old tree already points at ``exe_path`` the returned record is that
    (our own) registration: keep the previously saved record in that case. A failed write is rolled
    back to the old tree on a best-effort basis and raised as :class:`NxmError`.
    """
    new_tree = handler_tree(exe_path, extra_args)
    if not Path(exe_path).is_file():
        raise NxmError(f"The program to register for nxm links does not exist: {exe_path}")
    backend = backend or default_backend()
    old_tree = backend.read_tree()
    if old_tree is not None:
        _check_tree(old_tree)
    previous = HandlerRecord(tree=old_tree) if old_tree is not None else None
    if before_write is not None:
        before_write(previous)
    try:
        backend.delete_tree()
        backend.write_tree(new_tree)
    except Exception as exc:
        _best_effort_put_back(backend, old_tree)
        if isinstance(exc, NxmError):
            raise
        raise NxmError(f"Could not register as the nxm link handler ({type(exc).__name__}).") from exc
    return previous


def _best_effort_put_back(backend: RegistryBackend, tree: RegKey | None) -> None:
    try:
        backend.delete_tree()
        if tree is not None:
            backend.write_tree(tree)
    except Exception:  # the original error is the one worth reporting
        pass


def restore_handler(
    previous: HandlerRecord | None,
    *,
    backend: RegistryBackend | None = None,
    expected_exe: str | Path | None = None,
) -> bool:
    """Put back exactly the ``nxm`` tree that :func:`register_handler` replaced, or remove ours if there was none.

    With ``expected_exe``, nothing is changed if another program's handler is registered now (another
    app may have taken nxm links over since); returns False in that case, True once restored. If no
    handler is registered at all, the previous one is put back.
    """
    backend = backend or default_backend()
    if expected_exe is not None:
        current = backend.read_tree()
        if current is not None and not HandlerRecord(tree=current).points_to(expected_exe):
            return False
    if previous is not None:
        _check_tree(previous.tree)
    try:
        backend.delete_tree()
        if previous is not None:
            backend.write_tree(previous.tree)
    except NxmError:
        raise
    except Exception as exc:
        raise NxmError(f"Could not restore the previous nxm link handler ({type(exc).__name__}).") from exc
    return True


# ----- forwarding links for other games -----


def build_forward_command(previous_command: str, url: str) -> str:
    """The command line that hands ``url`` to the previously registered nxm handler.

    ``url`` must pass :func:`parse_nxm` (any game). ``%1`` / ``%L`` / ``%*`` placeholders are
    replaced by the URL; outside quotes it is wrapped in quotes so no shell can split it, and if the
    command has no placeholder the quoted URL is appended. The result is meant for
    ``subprocess.Popen(command)`` without a shell. REG_EXPAND_SZ commands must be expanded first.
    """
    parse_nxm(url)  # strict: no quotes, spaces, %, ^, & outside the query, ...
    if not isinstance(previous_command, str) or not previous_command.strip():
        raise NxmError("There is no previous nxm handler command to pass the link to.")
    if len(previous_command) > _MAX_COMMAND_LENGTH or any(ch in previous_command for ch in "\x00\r\n"):
        raise NxmError("The previous nxm handler command is not usable.")
    out: list[str] = []
    in_quotes = False
    found = False
    index = 0
    command = previous_command.strip()
    while index < len(command):
        ch = command[index]
        if ch == '"':
            in_quotes = not in_quotes
            out.append(ch)
            index += 1
            continue
        if _PLACEHOLDER_RE.match(command, index):
            out.append(url if in_quotes else f'"{url}"')
            found = True
            index += 2
            continue
        out.append(ch)
        index += 1
    result = "".join(out)
    return result if found else f'{result} "{url}"'
