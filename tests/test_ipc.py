"""ds3modmanager.ipc and the single-instance hand-off in app.main.

The round-trip tests use a real QLocalServer / QLocalSocket in this process under a random server
name: the blocking client runs on a helper thread while the test pumps the GUI event loop in a
bounded loop. No network, no registry, no real API key.
"""
from __future__ import annotations

import threading
import time
import uuid
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from ds3modmanager import app as app_module  # noqa: E402
from ds3modmanager import ipc  # noqa: E402
from ds3modmanager.core.config import AppPaths  # noqa: E402
from ds3modmanager.ui import dialogs  # noqa: E402

KEY = "zzFYUa2yB3AoJ2a4fPx-hw"
LINK = f"nxm://darksouls3/mods/310/files/1116?key={KEY}&expires=1700000000&user_id=4242"


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


def pump(until, timeout: float = 10.0) -> None:
    """Process GUI events until ``until()`` is true or ``timeout`` passes."""
    deadline = time.monotonic() + timeout
    while not until() and time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.005)


def in_thread(func):
    """Run ``func`` on a helper thread while pumping events; return its result."""
    out: dict = {}
    thread = threading.Thread(target=lambda: out.setdefault("result", func()), daemon=True)
    thread.start()
    pump(lambda: not thread.is_alive())
    thread.join(1)
    assert not thread.is_alive(), "the client did not finish"
    return out.get("result")


@pytest.fixture
def server(qapp):
    srv = ipc.InstanceServer(f"DS3ModManager-test-{uuid.uuid4().hex}")
    assert srv.listen(remove_stale=True), srv.error_text()
    received: list[ipc.IpcMessage] = []
    srv.received.connect(received.append)
    srv.messages = received
    yield srv
    srv.close()


# ----- argv and naming -----


def test_find_nxm_arg_takes_the_first_link_case_insensitively_and_ignores_other_args() -> None:
    assert ipc.find_nxm_arg(["--flag", "C:\\x.txt", LINK, "nxm://other"]) == LINK
    assert ipc.find_nxm_arg(["NXM://DarkSouls3/mods/1/files/2?key=a&expires=1&user_id=1"]).startswith("NXM://")
    assert ipc.find_nxm_arg(["https://www.nexusmods.com", "nxm:/broken", ""]) is None
    assert ipc.find_nxm_arg([]) is None


def test_server_name_is_derived_from_the_data_dir(tmp_path: Path) -> None:
    a = ipc.server_name(tmp_path / "one" / "DS3ModManager")
    b = ipc.server_name(tmp_path / "two" / "DS3ModManager")
    assert a != b
    assert a.startswith("DS3ModManager-") and len(a) == len("DS3ModManager-") + 16
    assert a == ipc.server_name(tmp_path / "one" / "x" / ".." / "DS3ModManager")  # normalised
    assert ipc.server_name(str(tmp_path / "one" / "DS3ModManager").upper()) == a  # case-insensitive on Windows


def test_sandboxed_and_real_data_dirs_never_share_a_server(tmp_path: Path) -> None:
    real = AppPaths(appdata=Path(r"C:\Users\someone\AppData\Roaming"))
    sandbox = AppPaths(appdata=tmp_path)
    assert ipc.server_name(real.data_dir) != ipc.server_name(sandbox.data_dir)


# ----- message format -----


def test_messages_round_trip() -> None:
    assert ipc.parse_message(ipc.encode_message(ipc.SHOW)) == ipc.SHOW
    message = ipc.link_message(LINK)
    assert ipc.encode_message(message) == f"nxm {LINK}\n".encode()
    assert ipc.parse_message(ipc.encode_message(message)) == message


def test_the_link_is_not_in_the_repr() -> None:
    assert KEY not in repr(ipc.link_message(LINK))


@pytest.mark.parametrize("data", [
    b"", b"show", b"show\r\n", b"show\nshow\n", b"SHOW\n", b"hello\n", b"nxm\n", b"nxm \n",
    b"nxm https://evil.example/\n", b"nxm nxm://a b\n", b"nxm nxm://\x00x\n", b"\xff\xfe\n",
    ("nxm nxm://" + "a" * 2100 + "\n").encode(), b"x" * 5000 + b"\n", "nxm nxm://é\n".encode(),
])
def test_malformed_messages_are_refused(data: bytes) -> None:
    assert ipc.parse_message(data) is None


@pytest.mark.parametrize("url", ["", "https://x", "nxm://a b", "nxm://\u00e9", "nxm://" + "a" * 2100, None])
def test_link_message_refuses_text_that_is_not_a_bounded_nxm_link(url) -> None:
    with pytest.raises(ipc.IpcError):
        ipc.link_message(url)


def test_replies() -> None:
    assert ipc.parse_reply(b"ok") == ipc.Reply(ok=True)
    assert ipc.parse_reply(b"err invalid message") == ipc.Reply(ok=False, reason="invalid message")
    assert ipc.parse_reply(b"err \x01\x02") == ipc.Reply(ok=False, reason="refused")
    assert ipc.parse_reply(b"nope") is None
    assert ipc.parse_reply(None) is None
    assert ipc.error_reply("bad\nthing\x00") == b"err bad thing\n"


# ----- real round trips -----


def test_a_link_reaches_the_server_and_is_acknowledged(server) -> None:
    reply = in_thread(lambda: ipc.send_message(server.name, ipc.link_message(LINK)))
    pump(lambda: server.messages)
    assert reply == ipc.Reply(ok=True)
    assert server.messages == [ipc.IpcMessage("nxm", LINK)]


def test_show_reaches_the_server(server) -> None:
    assert in_thread(lambda: ipc.send_message(server.name, ipc.SHOW)) == ipc.Reply(ok=True)
    pump(lambda: server.messages)
    assert server.messages == [ipc.SHOW]


@pytest.mark.parametrize("payload, reason", [
    (b"x" * (ipc.MAX_MESSAGE_BYTES + 100), "message too long"),
    (b"bogus\n", "invalid message"),
    (b"nxm https://evil.example/\n", "invalid message"),
    (b"show\nshow\n", "only one line may be sent"),
])
def test_bad_messages_are_answered_with_an_error_and_dropped(server, payload: bytes, reason: str) -> None:
    reply = in_thread(lambda: ipc.parse_reply(ipc.exchange(server.name, payload)))
    pump(lambda: False, timeout=0.2)  # give a (wrong) delivery the chance to happen
    assert reply == ipc.Reply(ok=False, reason=reason)
    assert server.messages == []


def test_an_unreachable_server_gives_none_quickly(qapp) -> None:
    start = time.monotonic()
    assert ipc.send_message(f"DS3ModManager-nobody-{uuid.uuid4().hex}", ipc.SHOW, connect_timeout_ms=300) is None
    assert time.monotonic() - start < 3


# ----- app.main: a second launch hands over and exits -----


@pytest.fixture
def launch(qapp, monkeypatch, tmp_path: Path):
    """app.main with a fake %APPDATA%; records dialogs and messages sent to the 'running' instance."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData"))
    rec = {"errors": [], "sent": [], "reply": ipc.Reply(ok=True)}
    monkeypatch.setattr(dialogs, "show_error", lambda _p, title, text: rec["errors"].append((title, text)))

    def fake_send(name, message, **_):
        rec["sent"].append((name, message))
        return rec["reply"]

    monkeypatch.setattr(ipc, "send_message", fake_send)
    rec["paths"] = AppPaths(appdata=tmp_path / "AppData")
    return rec


def test_second_launch_forwards_its_link_and_exits_0(launch, monkeypatch) -> None:
    monkeypatch.setattr(app_module, "acquire_single_instance", lambda paths: None)
    assert app_module.main(["DS3ModManager.exe", "--x", LINK]) == 0
    assert launch["sent"] == [(ipc.server_name(launch["paths"].data_dir), ipc.IpcMessage("nxm", LINK))]
    assert launch["errors"] == []


def test_second_launch_without_a_link_asks_the_window_to_show_itself(launch, monkeypatch) -> None:
    monkeypatch.setattr(app_module, "acquire_single_instance", lambda paths: None)
    assert app_module.main(["DS3ModManager.exe"]) == 0
    assert [m for _n, m in launch["sent"]] == [ipc.SHOW]


def test_second_launch_shows_the_already_running_error_when_the_window_is_unreachable(launch, monkeypatch) -> None:
    monkeypatch.setattr(app_module, "acquire_single_instance", lambda paths: None)
    launch["reply"] = None
    assert app_module.main(["DS3ModManager.exe", LINK]) == 1
    assert launch["errors"] == [(app_module.ALREADY_RUNNING_TITLE, app_module.ALREADY_RUNNING_TEXT)]


def test_second_launch_reports_a_refusal(launch, monkeypatch) -> None:
    monkeypatch.setattr(app_module, "acquire_single_instance", lambda paths: None)
    launch["reply"] = ipc.Reply(ok=False, reason="invalid message")
    assert app_module.main(["DS3ModManager.exe", LINK]) == 1
    assert len(launch["errors"]) == 1 and "invalid message" in launch["errors"][0][1]


def test_second_launch_with_an_unusable_link_sends_nothing(launch, monkeypatch) -> None:
    monkeypatch.setattr(app_module, "acquire_single_instance", lambda paths: None)
    assert app_module.main(["DS3ModManager.exe", "nxm://has a space"]) == 1
    assert launch["sent"] == []
    assert len(launch["errors"]) == 1


def test_first_launch_listens_and_handles_its_own_link_after_the_window_is_up(launch, monkeypatch) -> None:
    from ds3modmanager import context
    from ds3modmanager.ui import main_window

    real_load = context.load_context
    monkeypatch.setattr(context, "load_context", lambda paths: real_load(paths, steam_roots=[]))
    handled: list[str] = []
    shown: list[bool] = []
    monkeypatch.setattr(main_window.MainWindow, "handle_link", lambda self, url: handled.append(url) or shown.append(self.isVisible()))
    replies: list = []

    def event_loop(_app) -> int:
        pump(lambda: handled, timeout=5)
        name = ipc.server_name(launch["paths"].data_dir)
        replies.append(in_thread(lambda: ipc.exchange(name, b"show\n")))  # the server is up while the app runs
        return 0

    monkeypatch.setattr(app_module, "run_event_loop", event_loop)
    assert app_module.main(["DS3ModManager.exe", LINK]) == 0
    assert handled == [LINK] and shown == [True]
    assert replies == [b"ok"]
    assert launch["sent"] == [] and launch["errors"] == []
    # the lock was released and the server closed
    lock = app_module.acquire_single_instance(launch["paths"])
    assert lock is not None
    lock.unlock()
