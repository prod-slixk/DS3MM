"""Single-instance hand-off: a second launch passes its ``nxm://`` link (or "show") to the running window.

When the browser opens a Mod Manager Download link, Windows starts a new ``DS3ModManager.exe "nxm://..."``.
Only one instance may run (see :func:`ds3modmanager.app.acquire_single_instance`), so that new process
connects to the running one, hands the link over and exits.

Transport: a :class:`QLocalServer` (a named pipe on Windows) restricted to the current user
(``UserAccessOption``) and named after the data folder (:func:`server_name`), so an instance with a
different ``%APPDATA%`` (a test sandbox) never talks to the user's real one.

Protocol: the client sends exactly one UTF-8 line of at most :data:`MAX_MESSAGE_BYTES` bytes,
``nxm <url>`` or ``show``; the server answers ``ok`` or ``err <reason>`` (one line) and the client
closes the connection. Everything received is validated: oversized, multi-line, non-UTF-8 or unknown messages
are answered with an error and dropped. Here the URL is only checked to be a bounded, printable
``nxm://`` string; the window parses it strictly (:func:`ds3modmanager.core.nxm.parse_nxm`) and
reports a bad link in the Mods tab. The URL holds a per-user download key, so it is never logged and
is left out of ``repr``.
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import re
import time
import weakref
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

import shiboken6
from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from .core.nxm import MAX_URL_LENGTH

SERVER_PREFIX = "DS3ModManager-"
MAX_MESSAGE_BYTES = 4096
MAX_REPLY_BYTES = 512
CONNECT_TIMEOUT_MS = 3000
REPLY_TIMEOUT_MS = 3000
IDLE_TIMEOUT_MS = 5000  # a connection that sends no complete line in time is dropped
LINGER_MS = 5000  # after answering, the client has this long to read the answer and disconnect
_RETRY_SECONDS = 0.1
_WAIT_SLICE_MS = 25
_URL_TEXT_RE = re.compile(r"[\x21-\x7e]{1,%d}" % MAX_URL_LENGTH)  # printable ASCII, no spaces
_REASON_RE = re.compile(r"[\x20-\x7e]{1,200}")

OK_REPLY = b"ok\n"


class IpcError(Exception):
    """A message could not be built or was refused."""


@dataclass(frozen=True)
class IpcMessage:
    """``kind`` is ``"show"`` or ``"nxm"``; ``url`` (only for ``"nxm"``) contains the download key."""

    kind: str
    url: str | None = field(default=None, repr=False)


SHOW = IpcMessage("show")


@dataclass(frozen=True)
class Reply:
    ok: bool
    reason: str = ""


# ----- pure helpers -----


def find_nxm_arg(args: Iterable[object]) -> str | None:
    """The first argument that starts with ``nxm://`` (scheme compared case-insensitively); others are ignored."""
    for arg in args:
        if isinstance(arg, str) and arg[:6].lower() == "nxm://":
            return arg
    return None


def server_name(data_dir: str | Path) -> str:
    """``DS3ModManager-<16 hex>``: derived from the normalised absolute data folder, so each data folder has its own."""
    key = os.path.normcase(os.path.abspath(str(data_dir)))
    return SERVER_PREFIX + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _valid_url(url: object) -> bool:
    return isinstance(url, str) and _URL_TEXT_RE.fullmatch(url) is not None and url[:6].lower() == "nxm://"


def link_message(url: str) -> IpcMessage:
    """An ``nxm`` message; raises :class:`IpcError` if ``url`` is not a bounded, printable ``nxm://`` text."""
    if not _valid_url(url):
        raise IpcError("This is not a Nexus Mods download link this app can pass on.")
    return IpcMessage("nxm", url)


def encode_message(message: IpcMessage) -> bytes:
    if message.kind == "show" and message.url is None:
        line = "show"
    elif message.kind == "nxm" and _valid_url(message.url):
        line = f"nxm {message.url}"
    else:
        raise IpcError("This message cannot be sent.")
    data = (line + "\n").encode("utf-8")
    if len(data) > MAX_MESSAGE_BYTES:
        raise IpcError("This message is too long.")
    return data


def parse_message(data: bytes) -> IpcMessage | None:
    """The message in ``data`` (one line ending in ``\\n``), or None if it is malformed in any way."""
    if not isinstance(data, (bytes, bytearray)) or not 0 < len(data) <= MAX_MESSAGE_BYTES:
        return None
    if not data.endswith(b"\n"):
        return None
    body = bytes(data[:-1])
    if b"\n" in body or b"\r" in body or b"\x00" in body:
        return None
    try:
        text = body.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None
    if text == "show":
        return SHOW
    if text.startswith("nxm "):
        url = text[4:]
        if _valid_url(url):
            return IpcMessage("nxm", url)
    return None


def error_reply(reason: str) -> bytes:
    clean = "".join(ch if 0x20 <= ord(ch) < 0x7F else " " for ch in reason)[:200].strip() or "refused"
    return f"err {clean}\n".encode("ascii")


def parse_reply(line: bytes | None) -> Reply | None:
    """``ok`` or ``err <reason>`` (without the newline); None for anything else."""
    if line is None:
        return None
    try:
        text = bytes(line).decode("ascii")
    except UnicodeDecodeError:
        return None
    if text == "ok":
        return Reply(ok=True)
    if text.startswith("err "):
        reason = text[4:]
        return Reply(ok=False, reason=reason if _REASON_RE.fullmatch(reason) else "refused")
    return None


# ----- server (the running instance) -----


class _Connection(QObject):
    """One client connection: reads at most one bounded line, answers once, then closes.

    It is a child of the socket, so Qt destroys it with the socket. ``deliver`` must not hold the
    server strongly: a cycle through the server would leave the server's destruction to Python's
    garbage collector, which may run at any moment and on any thread (Qt objects must be destroyed
    on their own thread).
    """

    def __init__(self, socket: QLocalSocket, deliver: Callable[[IpcMessage], None]) -> None:
        super().__init__(socket)
        self._socket = socket
        self._deliver = deliver
        self._buffer = bytearray()
        self._done = False
        socket.setReadBufferSize(MAX_MESSAGE_BYTES + 1)
        socket.readyRead.connect(self._read)
        socket.disconnected.connect(socket.deleteLater)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._timed_out)
        self._timer.start(IDLE_TIMEOUT_MS)
        self._read()  # data may already be waiting

    def _timed_out(self) -> None:
        if self._done:
            self._drop()  # answered, but the client never closed the connection
        else:
            self._finish(error_reply("no complete message received in time"))

    def _read(self) -> None:
        if self._done:
            self._socket.readAll()  # discard anything after the answer
            return
        room = MAX_MESSAGE_BYTES + 1 - len(self._buffer)
        self._buffer += bytes(self._socket.read(room))
        newline = self._buffer.find(b"\n")
        if newline < 0:
            if len(self._buffer) > MAX_MESSAGE_BYTES:
                self._finish(error_reply("message too long"))
            return
        if newline != len(self._buffer) - 1 or self._socket.bytesAvailable() > 0:
            self._finish(error_reply("only one line may be sent"))
            return
        message = parse_message(bytes(self._buffer))
        if message is None:
            self._finish(error_reply("invalid message"))
            return
        self._finish(OK_REPLY)
        self._deliver(message)

    def _finish(self, reply: bytes) -> None:
        """Answer once. The client closes the connection after reading the answer: closing it here
        would discard the unread answer on Windows (``DisconnectNamedPipe``). A client that keeps the
        connection open is cut off after :data:`LINGER_MS`."""
        if self._done:
            return
        self._done = True
        self._buffer.clear()
        if self._socket.state() != QLocalSocket.LocalSocketState.ConnectedState:
            self._timer.stop()
            self._socket.deleteLater()
            return
        self._socket.write(reply)
        self._socket.flush()
        self._timer.start(LINGER_MS)

    def _drop(self) -> None:
        self._timer.stop()
        self._socket.abort()
        self._socket.deleteLater()


class InstanceServer(QObject):
    """Listens for :class:`IpcMessage` from later launches; emits ``received`` on the GUI thread.

    ``received`` is emitted from the event loop after the client has been answered, never from inside
    the socket's read handler. Nothing here keeps a strong reference to the server, so it is destroyed
    (on the GUI thread) as soon as its owner lets go of it; call :meth:`close` first.
    """

    received = Signal(object)
    _queued = Signal(object)  # re-emitted as ``received`` from the event loop

    def __init__(self, name: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.name = name
        self._queued.connect(self.received, Qt.ConnectionType.QueuedConnection)
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.newConnection.connect(self._accept)

    def listen(self, *, remove_stale: bool) -> bool:
        """Start listening. ``remove_stale`` clears a leftover endpoint; pass it only while holding the app lock."""
        if remove_stale:
            QLocalServer.removeServer(self.name)
        return self._server.listen(self.name)

    def is_listening(self) -> bool:
        return self._server.isListening()

    def error_text(self) -> str:
        return self._server.errorString()

    def close(self) -> None:
        self._server.close()

    def _accept(self) -> None:
        deliver = _weak_delivery(self)
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            if socket is None:
                break
            _Connection(socket, deliver)


def _weak_delivery(server: InstanceServer) -> Callable[[IpcMessage], None]:
    """A callback that queues ``message`` on ``server`` (if it still exists) without keeping it alive."""
    ref = weakref.ref(server)

    def deliver(message: IpcMessage) -> None:
        target = ref()
        if target is not None and shiboken6.isValid(target):
            target._queued.emit(message)

    return deliver


# ----- client (a later launch) -----


def _remaining_ms(deadline: float) -> int:
    return max(0, int((deadline - time.monotonic()) * 1000))


def _slice_ms(deadline: float) -> int:
    """Wait in short slices: PySide keeps the GIL during ``waitFor*``, which would starve an in-process server."""
    return max(1, min(_WAIT_SLICE_MS, _remaining_ms(deadline)))


def _allow_server_foreground(socket: QLocalSocket) -> None:
    """Let the running instance bring its window to the front (Windows only lets the foreground app do that).

    Best effort: the pipe's server process id is looked up and passed to ``AllowSetForegroundWindow``.
    """
    if os.name != "nt":
        return
    try:
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32.GetNamedPipeServerProcessId.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
        kernel32.GetNamedPipeServerProcessId.restype = wintypes.BOOL
        user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
        user32.AllowSetForegroundWindow.restype = wintypes.BOOL
        pid = wintypes.ULONG(0)
        handle = wintypes.HANDLE(int(socket.socketDescriptor()))
        if kernel32.GetNamedPipeServerProcessId(handle, ctypes.byref(pid)) and pid.value:
            user32.AllowSetForegroundWindow(pid.value)
    except Exception:  # only a convenience: the hand-off works without it
        pass


def exchange(
    name: str,
    payload: bytes,
    *,
    connect_timeout_ms: int = CONNECT_TIMEOUT_MS,
    reply_timeout_ms: int = REPLY_TIMEOUT_MS,
) -> bytes | None:
    """Send ``payload`` to the server ``name``; return its answer line (without ``\\n``) or None.

    None means the server could not be reached in ``connect_timeout_ms`` (connection attempts are
    retried, as a just-started instance may not be listening yet) or sent no complete answer in
    ``reply_timeout_ms``. Blocking; needs no event loop.
    """
    socket = QLocalSocket()
    connected = QLocalSocket.LocalSocketState.ConnectedState
    try:
        deadline = time.monotonic() + connect_timeout_ms / 1000
        while True:
            socket.connectToServer(name)
            while socket.state() != connected and _remaining_ms(deadline) > 0:
                if socket.state() == QLocalSocket.LocalSocketState.UnconnectedState:
                    break
                socket.waitForConnected(_slice_ms(deadline))
            if socket.state() == connected:
                break
            socket.abort()
            remaining = _remaining_ms(deadline)
            if remaining <= 0:
                return None
            time.sleep(min(_RETRY_SECONDS, remaining / 1000))
        _allow_server_foreground(socket)
        deadline = time.monotonic() + reply_timeout_ms / 1000
        socket.write(payload)
        socket.flush()
        while socket.bytesToWrite() > 0 and socket.state() == connected and _remaining_ms(deadline) > 0:
            socket.waitForBytesWritten(_slice_ms(deadline))
        reply = bytearray()
        while b"\n" not in reply and len(reply) <= MAX_REPLY_BYTES:
            if socket.bytesAvailable() > 0:
                reply += bytes(socket.read(MAX_REPLY_BYTES + 1 - len(reply)))
                continue
            if _remaining_ms(deadline) <= 0 or socket.state() != connected:
                break
            socket.waitForReadyRead(_slice_ms(deadline))
        if b"\n" not in reply:
            return None
        return bytes(reply.split(b"\n", 1)[0])
    finally:
        socket.abort()


def send_message(name: str, message: IpcMessage, **timeouts: int) -> Reply | None:
    """Send one message to the running instance; None if it is unreachable or did not answer properly."""
    return parse_reply(exchange(name, encode_message(message), **timeouts))
