"""core.nxm: strict link parsing, key masking, expiry, handler registration with a FAKE registry, forwarding.

No test touches the real registry: every registration test passes a FakeRegistry, and the autouse
``no_registry_writes`` fixture would fail any test that called a winreg write function.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ds3modmanager.core import nxm
from ds3modmanager.core.nxm import (
    REG_BINARY,
    REG_DWORD,
    REG_EXPAND_SZ,
    REG_MULTI_SZ,
    REG_SZ,
    HandlerRecord,
    NxmError,
    NxmLink,
    RegKey,
    RegValue,
    build_forward_command,
    dump_previous_handler,
    handler_tree,
    is_registered_to,
    load_previous_handler,
    parse_nxm,
    read_handler,
    register_handler,
    restore_handler,
)

KEY = "zzFYUa2yB3AoJ2a4fPx-hw"
GOOD = f"nxm://darksouls3/mods/310/files/1116?key={KEY}&expires=1700000000&user_id=4242"


# ---------- parsing ----------


def test_parses_a_ds3_mod_file_link() -> None:
    link = parse_nxm(GOOD)
    assert link == NxmLink(game="darksouls3", mod_id=310, file_id=1116, key=KEY, expires=1700000000, user_id=4242)
    assert link.is_ds3


def test_game_is_compared_case_insensitively_and_stored_lower_case() -> None:
    link = parse_nxm(GOOD.replace("darksouls3", "DarkSouls3").replace("nxm://", "NXM://"))
    assert link.game == "darksouls3" and link.is_ds3


def test_other_games_parse_but_are_not_ds3() -> None:
    link = parse_nxm(f"nxm://skyrimspecialedition/mods/266/files/2347?key={KEY}&expires=1610226468&user_id=1")
    assert link.game == "skyrimspecialedition" and not link.is_ds3


def test_extra_simple_parameters_are_ignored_and_trailing_slash_allowed() -> None:
    link = parse_nxm(f"nxm://darksouls3/mods/310/files/1116/?key={KEY}&expires=1700000000&user_id=4242&view=1&placement=x")
    assert (link.mod_id, link.file_id) == (310, 1116)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "nxm://darksouls3/mods/310/files/1116",  # no query at all
        f"http://darksouls3/mods/310/files/1116?key={KEY}&expires=1&user_id=1",
        f"nxm:darksouls3/mods/310/files/1116?key={KEY}&expires=1&user_id=1",
        f"nxm://darksouls3/collections/abcdef/revisions/3?key={KEY}&expires=1&user_id=1",
        "nxm://oauth/callback?code=abc&state=def",
        "nxm://premium",
        f"nxm://darksouls3/mods/310/files/1116/extra?key={KEY}&expires=1&user_id=1",
        f"nxm://darksouls3/x/mods/310/files/1116?key={KEY}&expires=1&user_id=1",  # unanchored match would accept this
        f"nxm://darksouls3//mods/310/files/1116?key={KEY}&expires=1&user_id=1",
        f"nxm://darksouls3/mods/0/files/1116?key={KEY}&expires=1&user_id=1",
        f"nxm://darksouls3/mods/310/files/0?key={KEY}&expires=1&user_id=1",
        f"nxm://darksouls3/mods/-1/files/1116?key={KEY}&expires=1&user_id=1",
        f"nxm://darksouls3/mods/310/files/1116?key={KEY}&expires=1",  # no user_id
        f"nxm://darksouls3/mods/310/files/1116?expires=1&user_id=1",  # no key
        f"nxm://darksouls3/mods/310/files/1116?key={KEY}&user_id=1",  # no expires
        f"nxm://darksouls3/mods/310/files/1116?key={KEY}&key={KEY}&expires=1&user_id=1",
        f"nxm://darksouls3/mods/310/files/1116?key={KEY}&expires=0&user_id=1",
        f"nxm://darksouls3/mods/310/files/1116?key={KEY}&expires=-5&user_id=1",
        f"nxm://darksouls3/mods/310/files/1116?key={KEY}&expires=1&user_id=abc",
        "nxm://darksouls3/mods/310/files/1116?key=a+b&expires=1&user_id=1",
        "nxm://darksouls3/mods/310/files/1116?key=a%22b&expires=1&user_id=1",  # no percent escapes at all
        'nxm://darksouls3/mods/310/files/1116?key=a"b&expires=1&user_id=1',
        "nxm://darksouls3/mods/310/files/1116?key=a b&expires=1&user_id=1",
        "nxm://darksouls3/mods/310/files/1116?key=ab&expires=1&user_id=1\n",
        "nxm://darksouls3/mods/310/files/1116?key=ab&expires=1&user_id=1&x=a^b",
        "nxm://darksouls3/mods/310/files/1116?key=ab&expires=1&user_id=1&x=a|b",
        "nxm://user@darksouls3/mods/310/files/1116?key=ab&expires=1&user_id=1",
        "nxm://darksouls3:80/mods/310/files/1116?key=ab&expires=1&user_id=1",
        "nxm://dark.souls3/mods/310/files/1116?key=ab&expires=1&user_id=1",
        "nxm://darksouls3/mods/310/files/1116?key=" + "a" * 513 + "&expires=1&user_id=1",
        "nxm://darksouls3/mods/310/files/1116?key=ab&expires=1&user_id=1&" + "&".join(f"p{i}=1" for i in range(17)),
        "nxm://darksouls3/mods/310/files/1116?key=ab&expires=1&user_id=1&" + "x" * 2048,
        "nxm://darks\u00f6uls3/mods/310/files/1116?key=ab&expires=1&user_id=1",
        "nxm://darksouls3/mods/310/files/1116?key=ab&expires=1&user_id=1&novalue",
    ],
)
def test_bad_links_are_rejected(url: str) -> None:
    with pytest.raises(NxmError):
        parse_nxm(url)


def test_non_text_is_rejected() -> None:
    with pytest.raises(NxmError):
        parse_nxm(None)  # type: ignore[arg-type]


def test_error_message_names_the_game_segment_received() -> None:
    with pytest.raises(NxmError, match="'skyrim'"):
        parse_nxm(f"nxm://skyrim/collections/abc/revisions/1?key={KEY}&expires=1&user_id=1")


def test_error_messages_never_contain_the_key() -> None:
    with pytest.raises(NxmError) as info:
        parse_nxm(f"nxm://darksouls3/mods/310/files/1116?key={KEY}&expires=bad&user_id=1")
    assert KEY not in str(info.value)


def test_repr_and_str_mask_the_key() -> None:
    link = parse_nxm(GOOD)
    for text in (repr(link), str(link), f"{link}", repr([link])):
        assert KEY not in text and "***" in text


# ---------- expiry ----------


def test_expiry_in_seconds() -> None:
    link = parse_nxm(GOOD)
    assert not link.is_expired(1_699_999_999.0)
    assert link.is_expired(1_700_000_000.0)
    assert link.is_expired(1_800_000_000.0)


def test_expiry_values_above_1e12_are_milliseconds() -> None:
    link = parse_nxm(GOOD.replace("expires=1700000000", "expires=1700000000000"))
    assert link.expires_at == 1_700_000_000.0
    assert not link.is_expired(1_699_999_000.0)
    assert link.is_expired(1_700_000_001.0)


def test_nan_clock_counts_as_expired() -> None:
    assert parse_nxm(GOOD).is_expired(float("nan"))


# ---------- fake registry ----------


class FakeRegistry:
    """Holds one nxm tree in memory, like HKCU\\Software\\Classes\\nxm. Can be told to fail a write."""

    def __init__(self, tree: RegKey | None = None, *, fail_write: int | None = None) -> None:
        self.tree = tree
        self.calls: list[str] = []
        self.fail_write = fail_write  # fail the Nth write_tree call (1-based)
        self.writes = 0

    def read_tree(self) -> RegKey | None:
        self.calls.append("read")
        return self.tree

    def delete_tree(self) -> None:
        self.calls.append("delete")
        self.tree = None

    def write_tree(self, tree: RegKey) -> None:
        self.calls.append("write")
        self.writes += 1
        if self.fail_write == self.writes:
            raise OSError("access denied")
        self.tree = RegKey(name="nxm", values=tree.values, subkeys=tree.subkeys)


def s1mm_tree() -> RegKey:
    """Shaped like the handler another mod manager (D:\\S1MM\\S1ModManager.exe) registered, plus oddities."""
    exe = r"D:\S1MM\S1ModManager.exe"
    return RegKey(
        name="nxm",
        values=(
            RegValue("", REG_SZ, "URL:NXM Protocol"),
            RegValue("URL Protocol", REG_SZ, ""),
            RegValue("EditFlags", REG_DWORD, 2),
            RegValue("Blob", REG_BINARY, b"\x00\x01\xff"),
            RegValue("Multi", REG_MULTI_SZ, ("a", "b")),
        ),
        subkeys=(
            RegKey(name="DefaultIcon", values=(RegValue("", REG_SZ, f'"{exe}",0'),)),
            RegKey(name="shell", values=(RegValue("", REG_SZ, "open"),), subkeys=(
                RegKey(name="open", subkeys=(
                    RegKey(name="command", values=(RegValue("", REG_SZ, f'"{exe}" "%1"'),)),
                    RegKey(name="ddeexec", values=(RegValue("", REG_SZ, "[open]"),)),
                )),
            )),
        ),
    )


@pytest.fixture
def exe(tmp_path: Path) -> Path:
    path = tmp_path / "DS3 Mod Manager" / "DS3ModManager.exe"
    path.parent.mkdir()
    path.write_bytes(b"MZ")
    return path


# ---------- read / register / restore ----------


def test_read_handler_none_when_absent() -> None:
    assert read_handler(backend=FakeRegistry()) is None


def test_read_handler_exposes_the_interesting_parts() -> None:
    record = read_handler(backend=FakeRegistry(s1mm_tree()))
    assert record is not None
    assert record.description == "URL:NXM Protocol"
    assert record.has_url_protocol
    assert record.command == r'"D:\S1MM\S1ModManager.exe" "%1"'
    assert record.icon == r'"D:\S1MM\S1ModManager.exe",0'
    assert record.program == r"D:\S1MM\S1ModManager.exe"
    assert record.points_to(r"d:\s1mm\S1MODMANAGER.EXE")


def test_register_writes_exactly_our_handler(exe: Path) -> None:
    reg = FakeRegistry()
    previous = register_handler(exe, backend=reg)
    assert previous is None
    tree = reg.tree
    assert tree is not None
    assert tree.value("").data == "URL:NXM Protocol"
    assert tree.value("URL Protocol").data == ""
    assert tree.subkey("DefaultIcon").value("").data == f'"{exe}",0'
    assert tree.subkey("shell", "open", "command").value("").data == f'"{exe}" "%1"'
    assert is_registered_to(exe, backend=reg)
    assert not is_registered_to(r"D:\S1MM\S1ModManager.exe", backend=reg)


def test_register_supports_extra_arguments(exe: Path) -> None:
    reg = FakeRegistry()
    register_handler(exe, extra_args=["-m", "ds3modmanager.app"], backend=reg)
    assert reg.tree.subkey("shell", "open", "command").value("").data == f'"{exe}" "-m" "ds3modmanager.app" "%1"'


def test_register_returns_previous_s1mm_handler_and_replaces_its_whole_tree(exe: Path) -> None:
    reg = FakeRegistry(s1mm_tree())
    previous = register_handler(exe, backend=reg)
    assert previous == HandlerRecord(tree=s1mm_tree())
    assert reg.tree.subkey("shell", "open", "ddeexec") is None  # stale DDE settings must not survive
    assert reg.tree.value("EditFlags") is None
    assert reg.calls == ["read", "delete", "write"]


def test_round_trip_register_then_restore_s1mm_through_settings_json(exe: Path) -> None:
    reg = FakeRegistry(s1mm_tree())
    saved: list[str] = []
    register_handler(exe, backend=reg, before_write=lambda prev: saved.append(dump_previous_handler(prev)))
    assert len(saved) == 1
    text = json.loads(json.dumps({"nxm_previous_handler": saved[0]}))["nxm_previous_handler"]  # as settings.json would
    previous = load_previous_handler(text)
    assert restore_handler(previous, backend=reg, expected_exe=exe) is True
    assert reg.tree == s1mm_tree()  # exactly what was there, binary/multi/dword values and the DDE key included


def test_round_trip_with_no_previous_handler_removes_our_key(exe: Path) -> None:
    reg = FakeRegistry()
    saved: list[str] = []
    register_handler(exe, backend=reg, before_write=lambda prev: saved.append(dump_previous_handler(prev)))
    assert load_previous_handler(saved[0]) is None
    assert restore_handler(load_previous_handler(saved[0]), backend=reg, expected_exe=exe) is True
    assert reg.tree is None


def test_before_write_failure_writes_nothing(exe: Path) -> None:
    reg = FakeRegistry(s1mm_tree())

    def refuse(_prev):
        raise OSError("settings.json is read-only")

    with pytest.raises(OSError):
        register_handler(exe, backend=reg, before_write=refuse)
    assert reg.tree == s1mm_tree()
    assert reg.calls == ["read"]


def test_failed_write_puts_the_old_tree_back(exe: Path) -> None:
    reg = FakeRegistry(s1mm_tree(), fail_write=1)
    with pytest.raises(NxmError):
        register_handler(exe, backend=reg)
    assert reg.tree == s1mm_tree()


def test_register_refuses_relative_quoted_or_missing_programs(tmp_path: Path, exe: Path) -> None:
    reg = FakeRegistry(s1mm_tree())
    for bad in ("DS3ModManager.exe", str(tmp_path / "missing.exe"), str(exe) + '" "evil'):
        with pytest.raises(NxmError):
            register_handler(bad, backend=reg)
    with pytest.raises(NxmError):
        register_handler(exe, extra_args=['a"b'], backend=reg)
    assert reg.tree == s1mm_tree() and "write" not in reg.calls


def test_restore_leaves_a_handler_of_another_app_alone(exe: Path) -> None:
    reg = FakeRegistry(s1mm_tree())
    previous = register_handler(exe, backend=reg)
    other = RegKey(name="nxm", values=(RegValue("URL Protocol", REG_SZ, ""),), subkeys=(
        RegKey(name="shell", subkeys=(RegKey(name="open", subkeys=(
            RegKey(name="command", values=(RegValue("", REG_SZ, r'"C:\Vortex\Vortex.exe" -d "%1"'),)),)),)),))
    reg.tree = other  # Vortex took over nxm links after us
    assert restore_handler(previous, backend=reg, expected_exe=exe) is False
    assert reg.tree == other


def test_restore_puts_the_previous_handler_back_when_the_key_is_gone(exe: Path) -> None:
    reg = FakeRegistry(s1mm_tree())
    previous = register_handler(exe, backend=reg)
    reg.tree = None  # the user removed our registration by hand
    assert restore_handler(previous, backend=reg, expected_exe=exe) is True
    assert reg.tree == s1mm_tree()


def test_registering_twice_reports_our_own_record_as_previous(exe: Path) -> None:
    reg = FakeRegistry(s1mm_tree())
    register_handler(exe, backend=reg)
    again = register_handler(exe, backend=reg)
    assert again is not None and again.points_to(exe)  # the caller must keep the S1MM record it saved before


def test_too_large_existing_tree_is_refused_before_any_change(exe: Path) -> None:
    big = RegKey(name="nxm", subkeys=tuple(RegKey(name=f"k{i}") for i in range(100)))
    reg = FakeRegistry(big)
    with pytest.raises(NxmError, match="too large"):
        register_handler(exe, backend=reg)
    assert reg.tree == big and reg.calls == ["read"]


@pytest.mark.parametrize(
    "text",
    ["", "{}", "null", "[]", '{"format": 2, "previous": null}', '{"format": 1}',
     '{"format": 1, "previous": {"name": "nxm", "values": [{"name": "", "type": 1, "data": 5}]}}',
     '{"format": 1, "previous": {"name": "nxm", "values": [{"name": "", "type": 3, "data_b64": "@@@"}]}}',
     '{"format": 1, "previous": {"name": "nxm", "subkeys": [{"name": "a\\\\b"}]}}',
     '{"format": 1, "previous": {"name": "nxm", "values": [{"name": "", "type": 4, "data": -1}]}}'],
)
def test_damaged_previous_handler_json_is_rejected(text: str) -> None:
    with pytest.raises(NxmError):
        load_previous_handler(text)


def test_handler_tree_matches_what_register_writes(exe: Path) -> None:
    reg = FakeRegistry()
    register_handler(exe, backend=reg)
    assert reg.tree == handler_tree(exe)


def test_winreg_writes_are_blocked_in_tests(no_registry_writes) -> None:
    winreg = pytest.importorskip("winreg")
    # Identity checks only: calling them would be the very thing this guards against if the guard were missing.
    for name in ("SetValueEx", "CreateKeyEx", "DeleteKey"):
        assert getattr(winreg, name).__name__ == "blocked"


def test_win_reg_backend_is_fixed_to_the_hkcu_nxm_key() -> None:
    assert nxm.NXM_KEY_PATH == r"Software\Classes\nxm"
    source = Path(nxm.__file__).read_text(encoding="utf-8")
    assert "HKEY_LOCAL_MACHINE" not in source and "HKEY_CLASSES_ROOT" not in source


# ---------- forwarding ----------

OTHER = f"nxm://skyrimspecialedition/mods/266/files/2347?key={KEY}&expires=1610226468&user_id=1"


def test_forward_substitutes_a_quoted_placeholder() -> None:
    cmd = build_forward_command(r'"D:\S1MM\S1ModManager.exe" "%1"', OTHER)
    assert cmd == rf'"D:\S1MM\S1ModManager.exe" "{OTHER}"'


def test_forward_quotes_a_bare_placeholder() -> None:
    assert build_forward_command(r"D:\x.exe %1", OTHER) == rf'D:\x.exe "{OTHER}"'


def test_forward_keeps_placeholders_inside_an_existing_quoted_argument() -> None:
    cmd = build_forward_command(r'"C:\Vortex\Vortex.exe" -d "--url=%L"', OTHER)
    assert cmd == rf'"C:\Vortex\Vortex.exe" -d "--url={OTHER}"'


def test_forward_appends_the_quoted_url_without_a_placeholder() -> None:
    assert build_forward_command(r'"D:\x.exe"', OTHER) == rf'"D:\x.exe" "{OTHER}"'


def _windows_argv(command: str) -> list[str]:
    """Split a command line exactly as a Windows program's C runtime would (CommandLineToArgvW)."""
    import ctypes
    from ctypes import wintypes

    shell32 = ctypes.WinDLL("shell32")
    kernel32 = ctypes.WinDLL("kernel32")
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    count = ctypes.c_int()
    argv = shell32.CommandLineToArgvW(command, ctypes.byref(count))
    try:
        return [argv[i] for i in range(count.value)]
    finally:
        kernel32.LocalFree(ctypes.cast(argv, ctypes.c_void_p))


@pytest.mark.skipif(os.name != "nt", reason="Windows command-line splitting")
def test_forward_command_splits_into_exactly_one_url_argument() -> None:
    cmd = build_forward_command(r'"C:\Program Files\Tool\tool.exe" --handle "%1" --flag', OTHER)
    assert _windows_argv(cmd) == [r"C:\Program Files\Tool\tool.exe", "--handle", OTHER, "--flag"]
    bare = build_forward_command(r"C:\Tool\tool.exe %1", OTHER)
    assert _windows_argv(bare) == [r"C:\Tool\tool.exe", OTHER]


@pytest.mark.parametrize(
    "url",
    [
        'nxm://skyrim/mods/1/files/2?key=a" & calc & "&expires=1&user_id=1',
        "nxm://skyrim/mods/1/files/2?key=a&expires=1&user_id=1&x=%COMSPEC%",
        "nxm://skyrim/mods/1/files/2?key=a&expires=1&user_id=1&x=^&calc",
        "nxm://skyrim/mods/1/files/2?key=a&expires=1&user_id=1 & calc",
        "nxm://skyrim/mods/1/files/2?key=a&expires=1&user_id=1|calc",
        "nxm://skyrim/mods/1/files/2?key=a&expires=1&user_id=1`calc`",
        "nxm://skyrim/mods/1/files/2?key=a&expires=1&user_id=1$(calc)",
        "nxm://skyrim/mods/1/files/2?key=a&expires=1&user_id=1\r\ncalc",
        "nxm://skyrim/collections/abc/revisions/1?key=a&expires=1&user_id=1",
    ],
)
def test_forward_rejects_injection_like_urls(url: str) -> None:
    with pytest.raises(NxmError):
        build_forward_command(r'"D:\x.exe" "%1"', url)


@pytest.mark.parametrize("command", ["", "   ", 'x.exe "%1"\nmore', "x.exe\x00"])
def test_forward_rejects_unusable_previous_commands(command: str) -> None:
    with pytest.raises(NxmError):
        build_forward_command(command, OTHER)


def test_record_forward_command_expands_reg_expand_sz(monkeypatch) -> None:
    monkeypatch.setenv("DS3MM_TEST_ROOT", r"C:\Tools")
    tree = RegKey(name="nxm", values=(RegValue("URL Protocol", REG_SZ, ""),), subkeys=(
        RegKey(name="shell", subkeys=(RegKey(name="open", subkeys=(
            RegKey(name="command", values=(RegValue("", REG_EXPAND_SZ, r'"%DS3MM_TEST_ROOT%\h.exe" "%1"'),)),)),)),))
    record = HandlerRecord(tree=tree)
    assert record.command_is_expandable
    assert record.forward_command(OTHER) == rf'"C:\Tools\h.exe" "{OTHER}"'
