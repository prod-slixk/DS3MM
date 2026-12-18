"""core.download_manager end to end with fakes for Nexus and the network; real ZIP extraction, analysis and
install into a temp mod library. No network, no real key, nothing downloaded is ever run."""
from __future__ import annotations

import io
import os
import subprocess
import threading
import zipfile
from pathlib import Path

import pytest

from ds3modmanager.core import library
from ds3modmanager.core.config import AppPaths, Settings
from ds3modmanager.core.download_manager import (
    BAD_SAVED_KEY_MESSAGE,
    NO_KEY_MESSAGE,
    WRONG_ACCOUNT_MESSAGE,
    DownloadManager,
    DownloadManagerError,
    JobSnapshot,
    JobState,
)
from ds3modmanager.core.downloads import DownloadCancelled, DownloadError, DownloadResult
from ds3modmanager.core.nexus import EXPIRED_LINK_MESSAGE, NexusAccount, NexusApiError, NexusFileInfo, NexusModInfo
from ds3modmanager.core.nxm import NxmError
from ds3modmanager.core.secrets import SecretError

API_KEY = "FAKE-api-key-not-real-0001"
NXM_KEY = "zzFYUa2yB3AoJ2a4fPx-hw"
EXPIRES = 1_700_000_000
NOW = EXPIRES - 3600
PLENTY = lambda _p: 10**15  # noqa: E731
WAIT = 10.0


def link(mod_id: int = 310, file_id: int = 1116, *, user_id: int = 4242, expires: int = EXPIRES, game: str = "darksouls3") -> str:
    return f"nxm://{game}/mods/{mod_id}/files/{file_id}?key={NXM_KEY}&expires={expires}&user_id={user_id}"


def zip_bytes(files: list[str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in files:
            zf.writestr(name, b"data:" + name.encode())
    return buf.getvalue()


CINDERS_ZIP = zip_bytes(["parts/am_m_1000.partsbnd.dcx", "msg/engus/item_dlc2.msgbnd.dcx", "Data0.bdt"])
MULTI_ZIP = zip_bytes(["Mod v1/parts/a.dcx", "Mod v2/parts/b.dcx", "Mod v2/sfx/c.ffx"])


class FakeClient:
    def __init__(self, world: "World", api_key: str) -> None:
        self.world = world
        world.keys_seen.append(api_key)

    def validate_key(self) -> NexusAccount:
        self.world.calls.append("validate_key")
        if self.world.validate_error is not None:
            raise self.world.validate_error
        return NexusAccount(user_id=self.world.account_id, name="Ashen One", is_premium=False)

    def file_info(self, mod_id: int, file_id: int) -> NexusFileInfo:
        self.world.calls.append("file_info")
        return NexusFileInfo(file_id=file_id, name="Cinders 1.73", version="1.73", file_name="Cinders-310-1-73.zip",
                             size_bytes=len(self.world.payload), category="MAIN")

    def mod_info(self, mod_id: int) -> NexusModInfo:
        self.world.calls.append("mod_info")
        return NexusModInfo(mod_id=mod_id, name="Cinders" if mod_id == 310 else f"Mod {mod_id}", version="1.73")

    def download_urls(self, nxm_link) -> list[str]:
        self.world.calls.append("download_urls")
        return list(self.world.urls)


class World:
    """Everything outside the manager: Nexus, the CDN and the clock."""

    def __init__(self) -> None:
        self.payload = CINDERS_ZIP
        self.account_id = 4242
        self.validate_error: Exception | None = None
        self.urls = ["https://cf-files.nexusmods.com/cdn/310/1116/Cinders.zip"]
        self.url_errors: dict[str, DownloadError] = {}
        self.calls: list[str] = []
        self.keys_seen: list[str] = []
        self.downloads: list[str] = []
        self.block: threading.Event | None = None  # downloads wait on this (or on cancel)
        self.started = threading.Event()

    def client(self, api_key: str) -> FakeClient:
        return FakeClient(self, api_key)

    def download(self, url, dest, *, expected_size=None, progress=None, cancel_event=None, transport=None, disk_free=None):
        self.downloads.append(url)
        assert disk_free is PLENTY
        if url in self.url_errors:
            raise self.url_errors[url]
        part = Path(str(dest) + ".part")
        part.write_bytes(self.payload[: len(self.payload) // 2])
        self.started.set()
        if self.block is not None:
            while not self.block.is_set():
                if cancel_event is not None and cancel_event.wait(0.01):
                    part.unlink()
                    raise DownloadCancelled("Download cancelled.")
        part.write_bytes(self.payload)
        if progress is not None:
            progress(len(self.payload), len(self.payload))
        os.replace(part, dest)
        return DownloadResult(path=Path(dest), size=len(self.payload))


class Recorder:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.snapshots: list[JobSnapshot] = []

    def __call__(self, snap: JobSnapshot) -> None:
        with self.lock:
            self.snapshots.append(snap)

    def states(self, job_id: int) -> list[JobState]:
        with self.lock:
            out: list[JobState] = []
            for s in self.snapshots:
                if s.job_id == job_id and (not out or out[-1] is not s.state):
                    out.append(s.state)
            return out


@pytest.fixture
def world() -> World:
    return World()


@pytest.fixture
def rec() -> Recorder:
    return Recorder()


@pytest.fixture
def settings() -> Settings:
    return Settings()


@pytest.fixture
def mods_dir(paths: AppPaths) -> Path:
    return paths.default_mods_dir


@pytest.fixture
def no_execution(monkeypatch):
    """Fail loudly if anything tries to start a program (downloaded installers must never run)."""

    def refuse(*args, **kwargs):
        raise AssertionError(f"a program was started: {args!r}")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    if hasattr(os, "startfile"):
        monkeypatch.setattr(os, "startfile", refuse)
    monkeypatch.setattr(os, "system", refuse)


@pytest.fixture
def make(paths: AppPaths, settings: Settings, world: World, rec: Recorder, no_execution):
    managers: list[DownloadManager] = []

    def factory(*, key: object = API_KEY, **overrides) -> DownloadManager:
        def get_key():
            if isinstance(key, BaseException):
                raise key
            return key

        kwargs = dict(get_api_key=get_key, client_factory=world.client, download=world.download, clock=lambda: NOW,
                      disk_free=PLENTY, on_change=rec)
        kwargs.update(overrides)
        m = DownloadManager(paths, settings, **kwargs)
        managers.append(m)
        return m

    yield factory
    for m in managers:
        if world.block is not None:
            world.block.set()
        m.shutdown(timeout=WAIT)


def run(manager: DownloadManager, url: str) -> JobSnapshot:
    sub = manager.submit_link(url)
    assert sub.job_id is not None
    assert manager.wait_idle(WAIT)
    snap = manager.job(sub.job_id)
    assert snap is not None
    return snap


def listing(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


# ---------- success ----------


def test_successful_download_installs_and_cleans_up(make, world: World, rec: Recorder, mods_dir: Path) -> None:
    m = make()
    snap = run(m, link())
    assert snap.state is JobState.INSTALLED, snap.message
    assert snap.title == "Cinders 1.73"
    target = mods_dir / "Cinders 1.73 (310-1116)"
    assert snap.installed is not None and snap.installed.path == target
    assert listing(target) == ["Data0.bdt", library.MANIFEST_NAME, "msg", "parts"]
    assert (target / "parts" / "am_m_1000.partsbnd.dcx").read_bytes() == b"data:parts/am_m_1000.partsbnd.dcx"
    assert snap.archive_path is None
    assert listing(library.downloads_dir(mods_dir)) == []  # archive deleted after install
    assert listing(library.staging_root(mods_dir)) == []
    assert rec.states(snap.job_id) == [JobState.QUEUED, JobState.RESOLVING, JobState.DOWNLOADING, JobState.EXTRACTING,
                                       JobState.INSTALLING, JobState.INSTALLED]
    assert snap.bytes_done == len(CINDERS_ZIP) and snap.bytes_total == len(CINDERS_ZIP)
    assert world.keys_seen == [API_KEY]
    assert world.calls == ["validate_key", "file_info", "mod_info", "download_urls"]
    assert library.list_installed(mods_dir) == [snap.installed]


def test_secrets_never_appear_in_snapshots(make, rec: Recorder) -> None:
    m = make()
    run(m, link())
    run(m, link(file_id=999, user_id=1))  # a failure path too
    text = repr(rec.snapshots) + repr(m.jobs())
    assert API_KEY not in text and NXM_KEY not in text


def test_account_is_validated_once_per_key(make, world: World) -> None:
    m = make()
    assert run(m, link()).state is JobState.INSTALLED
    world.payload = zip_bytes(["Other/parts/x.dcx"])
    assert run(m, link(file_id=2000)).state is JobState.INSTALLED
    assert world.calls.count("validate_key") == 1


def test_mod_info_failure_falls_back_to_the_file_name(make, world: World, monkeypatch) -> None:
    def broken(self, mod_id):
        raise NexusApiError("nope", status=500)

    monkeypatch.setattr(FakeClient, "mod_info", broken)
    snap = run(make(), link())
    assert snap.state is JobState.INSTALLED
    assert snap.installed.name == "Cinders 1.73"


# ---------- choices ----------


def test_several_mod_folders_wait_for_a_choice(make, world: World, rec: Recorder, mods_dir: Path) -> None:
    world.payload = MULTI_ZIP
    m = make()
    snap = run(m, link())
    assert snap.state is JobState.NEEDS_CHOICE
    assert snap.candidates == ("Mod v1", "Mod v2")
    with pytest.raises(DownloadManagerError):
        m.choose(snap.job_id, "../Mod v1")
    with pytest.raises(DownloadManagerError):
        m.choose(999, "Mod v1")
    m.choose(snap.job_id, "Mod v2")
    assert m.wait_idle(WAIT)
    done = m.job(snap.job_id)
    assert done.state is JobState.INSTALLED, done.message
    assert listing(done.installed.path) == [library.MANIFEST_NAME, "parts", "sfx"]
    assert done.installed.root == "Mod v2"
    assert listing(library.staging_root(mods_dir)) == []
    with pytest.raises(DownloadManagerError):
        m.choose(snap.job_id, "Mod v1")  # no longer waiting


def test_cancelling_a_job_that_waits_for_a_choice_discards_its_files(make, world: World, mods_dir: Path) -> None:
    world.payload = MULTI_ZIP
    m = make()
    snap = run(m, link())
    assert listing(library.staging_root(mods_dir)) != []
    assert m.cancel(snap.job_id) is True
    assert m.wait_idle(WAIT)
    final = m.job(snap.job_id)
    assert final.state is JobState.CANCELLED
    assert "kept" in final.message and final.archive_path is not None and final.archive_path.exists()
    assert listing(library.staging_root(mods_dir)) == []
    assert m.cancel(snap.job_id) is False


# ---------- installers and odd files ----------


def test_an_installer_is_saved_and_never_run(make, world: World, mods_dir: Path) -> None:
    world.payload = b"MZ\x90\x00" + b"\0" * 100
    snap = run(make(), link())
    assert snap.state is JobState.INSTALLER_SAVED
    assert snap.installer_path is not None and snap.installer_path.parent == library.installers_dir(mods_dir)
    assert snap.installer_path.suffix == ".exe" and snap.installer_path.read_bytes() == world.payload
    assert "NOT run" in snap.message
    assert listing(library.downloads_dir(mods_dir)) == []
    assert library.list_installed(mods_dir) == []


def test_unknown_file_type_fails_and_keeps_the_file(make, world: World, mods_dir: Path) -> None:
    world.payload = b"\x89PNG\r\n\x1a\nnot an archive"
    snap = run(make(), link())
    assert snap.state is JobState.FAILED
    assert "not a ZIP, 7z or RAR" in snap.message
    assert "The downloaded file was kept" in snap.message
    assert snap.archive_path is not None and snap.archive_path.exists()


def test_extraction_failure_keeps_the_archive_and_removes_staging(make, world: World, mods_dir: Path) -> None:
    world.payload = zip_bytes(["parts/ok.dcx", "../../evil.dll"])
    snap = run(make(), link())
    assert snap.state is JobState.FAILED
    assert f"The downloaded file was kept: {snap.archive_path}" in snap.message
    assert snap.archive_path.exists()
    assert listing(library.staging_root(mods_dir)) == []
    assert not (mods_dir / "evil.dll").exists() and not (mods_dir.parent / "evil.dll").exists()


def test_damaged_archive_fails(make, world: World) -> None:
    world.payload = b"PK\x03\x04" + b"\x00garbage" * 20
    snap = run(make(), link())
    assert snap.state is JobState.FAILED and "damaged" in snap.message


# ---------- refusals ----------


def test_wrong_account_fails_before_downloading(make, world: World) -> None:
    world.account_id = 1
    snap = run(make(), link())
    assert snap.state is JobState.FAILED and snap.message == WRONG_ACCOUNT_MESSAGE
    assert world.downloads == [] and "download_urls" not in world.calls


def test_expired_link_fails_without_any_request(make, world: World) -> None:
    snap = run(make(clock=lambda: EXPIRES + 1), link())
    assert snap.state is JobState.FAILED and snap.message == EXPIRED_LINK_MESSAGE
    assert world.calls == [] and world.keys_seen == []


def test_expiry_in_milliseconds_is_understood(make, world: World) -> None:
    snap = run(make(), link(expires=EXPIRES * 1000))
    assert snap.state is JobState.INSTALLED


def test_missing_api_key(make, world: World) -> None:
    for key in (None, ""):
        snap = run(make(key=key), link())
        assert snap.state is JobState.FAILED and snap.message == NO_KEY_MESSAGE
    assert world.calls == []


def test_unreadable_saved_key(make, world: World) -> None:
    snap = run(make(key=SecretError("Windows could not process the protected data (error 13).")), link())
    assert snap.state is JobState.FAILED and snap.message == BAD_SAVED_KEY_MESSAGE
    assert world.calls == []


def test_rejected_api_key_message_is_passed_on(make, world: World) -> None:
    world.validate_error = NexusApiError("Nexus Mods did not accept your API key.", status=401)
    snap = run(make(), link())
    assert snap.state is JobState.FAILED and "did not accept your API key" in snap.message


def test_unusable_mod_library_fails(make, world: World, settings: Settings, paths: AppPaths) -> None:
    settings.mods_dir = str(paths.ds3_save_root / "mods")
    snap = run(make(), link())
    assert snap.state is JobState.FAILED and "not usable" in snap.message
    assert world.calls == [] and not (paths.ds3_save_root / "mods").exists()


def test_already_installed_file_is_refused_before_downloading(make, world: World) -> None:
    m = make()
    assert run(m, link()).state is JobState.INSTALLED
    world.downloads.clear()
    snap = run(m, link())
    assert snap.state is JobState.FAILED and "already installed" in snap.message
    assert world.downloads == []


def test_invalid_links_raise(make) -> None:
    m = make()
    for bad in ("https://www.nexusmods.com/darksouls3/mods/310", "nxm://darksouls3/mods/310", ""):
        with pytest.raises(NxmError):
            m.submit_link(bad)
    assert m.jobs() == []


def test_other_games_are_returned_for_forwarding(make, world: World) -> None:
    m = make()
    url = link(game="skyrimspecialedition")
    sub = m.submit_link(url)
    assert sub.forwarded and sub.game == "skyrimspecialedition" and sub.job_id is None and sub.forward_url == url
    assert NXM_KEY not in repr(sub)
    assert m.jobs() == [] and world.calls == []


# ---------- downloads ----------


def test_next_url_is_tried_after_a_retryable_error(make, world: World) -> None:
    world.urls = ["https://a.nexus-cdn.com/x.zip", "https://b.nexus-cdn.com/x.zip"]
    world.url_errors = {world.urls[0]: DownloadError("busy", retryable=True)}
    snap = run(make(), link())
    assert snap.state is JobState.INSTALLED
    assert world.downloads == world.urls


def test_a_non_retryable_error_stops(make, world: World) -> None:
    world.urls = ["https://a.nexus-cdn.com/x.zip", "https://b.nexus-cdn.com/x.zip"]
    world.url_errors = {world.urls[0]: DownloadError("The file is larger than expected.")}
    snap = run(make(), link())
    assert snap.state is JobState.FAILED and snap.message == "The file is larger than expected."
    assert world.downloads == world.urls[:1]


def test_download_names_do_not_overwrite_existing_files(make, world: World, mods_dir: Path) -> None:
    downloads = library.downloads_dir(mods_dir)
    downloads.mkdir(parents=True)
    (downloads / "Cinders-310-1-73.zip").write_bytes(b"older kept download")
    world.payload = b"\x89PNG unknown"
    snap = run(make(), link())
    assert snap.archive_path.name == "Cinders-310-1-73 (2).zip"
    assert (downloads / "Cinders-310-1-73.zip").read_bytes() == b"older kept download"


# ---------- queue, duplicates and cancel ----------


def test_duplicate_submission_returns_the_running_job(make, world: World) -> None:
    world.block = threading.Event()
    m = make()
    first = m.submit_link(link())
    assert world.started.wait(WAIT)
    again = m.submit_link(link())
    assert again.job_id == first.job_id
    assert len(m.jobs()) == 1
    world.block.set()
    assert m.wait_idle(WAIT)
    assert m.job(first.job_id).state is JobState.INSTALLED


def test_cancel_mid_download_removes_the_partial_file(make, world: World, mods_dir: Path) -> None:
    world.block = threading.Event()
    m = make()
    sub = m.submit_link(link())
    assert world.started.wait(WAIT)
    assert m.job(sub.job_id).state is JobState.DOWNLOADING
    assert m.cancel(sub.job_id) is True
    assert m.wait_idle(WAIT)
    snap = m.job(sub.job_id)
    assert snap.state is JobState.CANCELLED and snap.message == "Cancelled."
    assert listing(library.downloads_dir(mods_dir)) == []
    assert library.list_installed(mods_dir) == []


def test_jobs_run_one_at_a_time_and_a_queued_job_can_be_cancelled(make, world: World, rec: Recorder) -> None:
    world.block = threading.Event()
    m = make()
    first = m.submit_link(link())
    assert world.started.wait(WAIT)
    second = m.submit_link(link(file_id=2000))
    third = m.submit_link(link(file_id=3000))
    assert m.job(second.job_id).state is JobState.QUEUED
    assert m.cancel(second.job_id) is True
    assert m.job(second.job_id).state is JobState.CANCELLED  # at once, not at the worker's leisure
    world.payload = CINDERS_ZIP
    world.block.set()
    assert m.wait_idle(WAIT)
    assert m.job(first.job_id).state is JobState.INSTALLED
    assert m.job(third.job_id).state is JobState.INSTALLED
    assert JobState.RESOLVING not in rec.states(second.job_id)
    assert len(world.downloads) == 2  # first and third only


def test_forget_finished(make) -> None:
    m = make()
    run(m, link())
    assert len(m.jobs()) == 1
    m.forget_finished()
    assert m.jobs() == []


def test_a_failing_ui_callback_does_not_break_the_queue(make) -> None:
    def explode(_snap):
        raise RuntimeError("UI bug")

    snap = run(make(on_change=explode), link())
    assert snap.state is JobState.INSTALLED


def test_unexpected_errors_fail_the_job_but_not_the_worker(make, world: World) -> None:
    calls = {"n": 0}

    def flaky_analyze(staging):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("bug")
        return library.analyze(staging)

    m = make(analyze=flaky_analyze)
    snap = run(m, link())
    assert snap.state is JobState.FAILED and "RuntimeError" in snap.message
    world.payload = zip_bytes(["Other/parts/x.dcx"])
    assert run(m, link(file_id=2000)).state is JobState.INSTALLED


def test_shutdown_cancels_the_running_job_and_refuses_new_links(make, world: World) -> None:
    world.block = threading.Event()
    m = make()
    sub = m.submit_link(link())
    assert world.started.wait(WAIT)
    m.shutdown(timeout=WAIT)
    assert m.job(sub.job_id).state is JobState.CANCELLED
    with pytest.raises(DownloadManagerError):
        m.submit_link(link(file_id=5))
