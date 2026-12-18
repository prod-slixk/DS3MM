"""A sequential, Qt-free queue that turns ``nxm://`` links into installed mods.

One daemon worker thread processes one job at a time: check the API key and account, resolve the
file and its CDN URLs, download, identify, extract, analyse and install. Jobs report their state
through ``on_change(JobSnapshot)``, called from the worker thread (and, for queue changes, from the
caller's thread): the UI must marshal it to its own thread. Every dependency (Nexus client, transport,
downloader, extractor, analyser, installer, clock, disk-space check, API key source) is injectable.

Downloaded archives are deleted only after a successful install; on failure the archive is kept and
its path is in the message. Installers (``.exe``) are moved to ``.ds3mm/installers`` and never run.
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any

from . import library
from ._fs import remove_tree_no_follow, sanitize_component
from .archive import ArchiveCancelled, ArchiveError, ArchiveFormat, detect_format, extract_archive
from .config import AppPaths, ConfigError, Settings, validate_mods_dir
from .downloads import DownloadCancelled, DownloadError, download_to_file
from .library import InstalledMod, Layout, LibraryError, ModMeta
from .nexus import EXPIRED_LINK_MESSAGE, NexusAccount, NexusAccountClient, NexusError
from .nxm import NxmError, NxmLink, parse_nxm
from .secrets import SecretError

NO_KEY_MESSAGE = "No Nexus API key is saved. Add your personal API key in Settings, then try the download again."
BAD_SAVED_KEY_MESSAGE = (
    "The saved Nexus API key could not be read (it may have been saved by another Windows user). "
    "Enter it again in Settings."
)
WRONG_ACCOUNT_MESSAGE = (
    "This download link was made for a different Nexus Mods account than the one whose API key is saved in Settings."
)
_PROGRESS_INTERVAL = 0.25


class JobState(str, Enum):
    QUEUED = "queued"
    RESOLVING = "resolving"
    DOWNLOADING = "downloading"
    EXTRACTING = "extracting"
    NEEDS_CHOICE = "needs_choice"
    INSTALLING = "installing"
    INSTALLED = "installed"
    INSTALLER_SAVED = "installer_saved"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_finished(self) -> bool:
        return self in _FINISHED


_FINISHED = frozenset({JobState.INSTALLED, JobState.INSTALLER_SAVED, JobState.FAILED, JobState.CANCELLED})


class DownloadManagerError(Exception):
    """A request to the download manager was refused (unknown job, wrong state, bad choice)."""


@dataclass(frozen=True)
class JobSnapshot:
    """An immutable view of one job for the UI. ``bytes_total`` is None when the size is unknown."""

    job_id: int
    mod_id: int
    file_id: int
    state: JobState
    title: str
    bytes_done: int = 0
    bytes_total: int | None = None
    candidates: tuple[str, ...] = ()
    message: str = ""
    notes: tuple[str, ...] = ()
    installed: InstalledMod | None = None
    installer_path: Path | None = None
    archive_path: Path | None = None


@dataclass(frozen=True)
class Submission:
    """What :meth:`DownloadManager.submit_link` decided: a queued job, or a link to forward to another app.

    ``forward_url`` (set only for non-DS3 links) contains the download key and is left out of ``repr``.
    """

    game: str
    job_id: int | None = None
    forward_url: str | None = field(default=None, repr=False)

    @property
    def forwarded(self) -> bool:
        return self.forward_url is not None


class _Cancelled(Exception):
    """Internal: the current job was cancelled."""


class _Failed(Exception):
    """Internal: the current job failed with a message meant for the user."""


@dataclass
class _Job:
    snapshot: JobSnapshot
    link: NxmLink
    cancel: threading.Event = field(default_factory=threading.Event)
    staging: Path | None = None
    layout: Layout | None = None
    meta: ModMeta | None = None
    mods_dir: Path | None = None
    chosen_root: str | None = None


def _key_fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def _unique_path(folder: Path, name: str) -> Path:
    candidate = folder / name
    stem, suffix = os.path.splitext(name)
    n = 2
    while os.path.lexists(candidate) or os.path.lexists(candidate.with_name(candidate.name + ".part")):
        candidate = folder / f"{stem} ({n}){suffix}"
        n += 1
    return candidate


class DownloadManager:
    """Queue of nxm download jobs with one worker thread. All public methods are thread-safe.

    ``get_api_key()`` returns the decrypted key or None (it may raise
    :class:`~ds3modmanager.core.secrets.SecretError`); it is called once per job, on the worker
    thread. ``client_factory(api_key)`` builds the v1 client. The other callables default to the real
    implementations: ``download`` (:func:`~ds3modmanager.core.downloads.download_to_file`),
    ``extract`` (:func:`~ds3modmanager.core.archive.extract_archive`), ``analyze`` and ``install``
    (:mod:`~ds3modmanager.core.library`). ``transport`` and ``disk_free`` are passed through to them.
    """

    def __init__(
        self,
        paths: AppPaths,
        settings: Settings,
        *,
        get_api_key: Callable[[], str | None],
        client_factory: Callable[[str], Any] = NexusAccountClient,
        transport: Callable[..., Any] | None = None,
        download: Callable[..., Any] = download_to_file,
        extract: Callable[..., Any] = extract_archive,
        analyze: Callable[[Path], Layout] = library.analyze,
        install: Callable[..., InstalledMod] = library.install,
        clock: Callable[[], float] = time.time,
        disk_free: Callable[[Path], int] | None = None,
        on_change: Callable[[JobSnapshot], None] | None = None,
    ) -> None:
        self._paths = paths
        self._settings = settings
        self._get_api_key = get_api_key
        self._client_factory = client_factory
        self._transport = transport
        self._download = download
        self._extract = extract
        self._analyze = analyze
        self._install = install
        self._clock = clock
        self._disk_free = disk_free
        self._on_change = on_change
        self._cond = threading.Condition()
        self._jobs: dict[int, _Job] = {}
        self._queue: deque[tuple[int, str]] = deque()
        self._active: int | None = None
        self._next_id = 1
        self._stopping = False
        self._thread: threading.Thread | None = None
        self._account_cache: tuple[str, NexusAccount] | None = None

    # ----- public API -----

    def submit_link(self, url: str) -> Submission:
        """Parse ``url`` strictly; queue a DS3 link, or return a forward decision for another game's link.

        Raises :class:`~ds3modmanager.core.nxm.NxmError` for invalid links. Submitting a file that is
        already queued or in progress returns that job instead of adding a second one.
        """
        link = parse_nxm(url)
        if not link.is_ds3:
            return Submission(game=link.game, forward_url=url)
        with self._cond:
            if self._stopping:
                raise DownloadManagerError("The download manager has been shut down.")
            for job in self._jobs.values():
                snap = job.snapshot
                if snap.mod_id == link.mod_id and snap.file_id == link.file_id and not snap.state.is_finished:
                    return Submission(game=link.game, job_id=snap.job_id)
            job_id = self._next_id
            self._next_id += 1
            job = _Job(
                snapshot=JobSnapshot(job_id=job_id, mod_id=link.mod_id, file_id=link.file_id, state=JobState.QUEUED,
                                     title=f"Mod {link.mod_id}, file {link.file_id}", message="Waiting to start."),
                link=link,
            )
            self._jobs[job_id] = job
            self._queue.append((job_id, "run"))
            snapshot = job.snapshot
            self._ensure_worker()
            self._cond.notify_all()
        self._emit(snapshot)
        return Submission(game=link.game, job_id=job_id)

    def choose(self, job_id: int, root: str) -> None:
        """Pick which candidate mod folder of a ``needs_choice`` job to install; the job is queued again."""
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None:
                raise DownloadManagerError(f"There is no download job {job_id}.")
            if job.snapshot.state is not JobState.NEEDS_CHOICE:
                raise DownloadManagerError("This download is not waiting for a choice.")
            if root not in job.snapshot.candidates:
                raise DownloadManagerError("That folder is not one of the choices for this download.")
            job.chosen_root = root
            job.snapshot = replace(job.snapshot, state=JobState.QUEUED, message="Waiting to install.")
            self._queue.append((job_id, "install"))
            snapshot = job.snapshot
            self._ensure_worker()
            self._cond.notify_all()
        self._emit(snapshot)

    def cancel(self, job_id: int) -> bool:
        """Cancel a job. Returns False if it does not exist or has already finished.

        A queued or waiting job is cancelled at once; a running one stops at its next check (the
        partial download or extraction is removed). A fully downloaded archive is kept.
        """
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None or job.snapshot.state.is_finished:
                return False
            job.cancel.set()
            if self._active == job_id:
                return True
            self._queue = deque(item for item in self._queue if item[0] != job_id)
            job.snapshot = replace(job.snapshot, state=JobState.CANCELLED, message=self._cancel_message(job))
            if job.staging is not None:
                self._queue.append((job_id, "discard"))
                self._ensure_worker()
                self._cond.notify_all()
            snapshot = job.snapshot
        self._emit(snapshot)
        return True

    def job(self, job_id: int) -> JobSnapshot | None:
        with self._cond:
            job = self._jobs.get(job_id)
            return job.snapshot if job is not None else None

    def jobs(self) -> list[JobSnapshot]:
        with self._cond:
            return [job.snapshot for job in self._jobs.values()]

    def forget_finished(self) -> None:
        """Drop finished jobs from :meth:`jobs` (their files are not touched)."""
        with self._cond:
            for job_id in [i for i, j in self._jobs.items() if j.snapshot.state.is_finished and i != self._active]:
                if not any(item[0] == job_id for item in self._queue):
                    del self._jobs[job_id]

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Block until no job is queued or running (jobs waiting for a choice count as idle)."""
        with self._cond:
            return self._cond.wait_for(lambda: not self._queue and self._active is None, timeout)

    def shutdown(self, timeout: float | None = 5.0) -> None:
        """Stop the worker: the running job is cancelled, queued jobs are left as they are."""
        with self._cond:
            self._stopping = True
            if self._active is not None:
                self._jobs[self._active].cancel.set()
            self._cond.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join(timeout)

    # ----- worker -----

    def _ensure_worker(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._worker, name="ds3mm-downloads", daemon=True)
            self._thread.start()

    def _worker(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._stopping:
                    self._cond.wait()
                if self._stopping:
                    self._cond.notify_all()
                    return
                job_id, stage = self._queue.popleft()
                job = self._jobs.get(job_id)
                if job is None or (stage != "discard" and job.snapshot.state.is_finished):
                    self._cond.notify_all()
                    continue
                self._active = job_id
            try:
                self._run_stage(job, stage)
            finally:
                with self._cond:
                    self._active = None
                    self._cond.notify_all()

    def _run_stage(self, job: _Job, stage: str) -> None:
        if stage == "discard":
            self._discard_staging(job)
            return
        try:
            if job.cancel.is_set():
                raise _Cancelled()
            if stage == "run":
                self._run(job)
            else:
                self._install_step(job, job.chosen_root)
        except _Cancelled:
            self._discard_staging(job)
            self._update(job, state=JobState.CANCELLED, message=self._cancel_message(job))
        except _Failed as exc:
            self._discard_staging(job)
            self._update(job, state=JobState.FAILED, message=self._failure_message(job, str(exc)))
        except Exception as exc:  # last resort: a job must never kill the worker thread
            self._discard_staging(job)
            self._update(job, state=JobState.FAILED, message=self._failure_message(job, _describe(exc)))

    def _check_cancel(self, job: _Job) -> None:
        if job.cancel.is_set():
            raise _Cancelled()

    def _run(self, job: _Job) -> None:
        link = job.link
        self._update(job, state=JobState.RESOLVING, message="Checking your Nexus Mods account...")
        api_key = self._api_key()
        if link.is_expired(self._clock()):
            raise _Failed(EXPIRED_LINK_MESSAGE)
        mods_dir = self._mods_dir()
        existing = library.find_installed(mods_dir, link.mod_id, link.file_id)
        if existing is not None:
            raise _Failed(f"This file is already installed in the mod library ({existing.path.name}). "
                          "To download it again, remove it in the Mods tab first.")
        try:
            client = self._client_factory(api_key)
            account = self._account(client, api_key)
            if account.user_id != link.user_id:
                raise _Failed(WRONG_ACCOUNT_MESSAGE)
            self._check_cancel(job)
            info = client.file_info(link.mod_id, link.file_id)
            try:
                mod_name = client.mod_info(link.mod_id).name
            except NexusError:
                mod_name = ""
            meta = ModMeta(
                mod_id=link.mod_id, file_id=link.file_id, name=mod_name or info.name or f"Mod {link.mod_id}",
                version=info.version, file_name=info.file_name, category=info.category,
            )
            self._update(job, title=" ".join(p for p in (meta.name, meta.version) if p), bytes_total=info.size_bytes,
                         message="Asking Nexus Mods for a download link...")
            self._check_cancel(job)
            urls = client.download_urls(link)
        except NexusError as exc:
            raise _Failed(str(exc)) from None
        self._check_cancel(job)

        archive = self._fetch(job, urls, mods_dir, meta, info.size_bytes)
        fmt = detect_format(archive)
        if fmt is ArchiveFormat.EXE:
            self._save_installer(job, archive, mods_dir)
            return
        if fmt is ArchiveFormat.UNKNOWN:
            raise _Failed("The downloaded file is not a ZIP, 7z or RAR archive, so it was not unpacked.")

        self._update(job, state=JobState.EXTRACTING, message="Unpacking...")
        staging = library.staging_root(mods_dir) / f"job-{uuid.uuid4().hex}"
        job.staging, job.mods_dir, job.meta = staging, mods_dir, meta
        try:
            staging.parent.mkdir(parents=True, exist_ok=True)
            self._extract(archive, staging, cancel_event=job.cancel, disk_free=self._disk_free)
        except ArchiveCancelled:
            raise _Cancelled() from None
        except ArchiveError as exc:
            raise _Failed(str(exc)) from None
        self._check_cancel(job)
        layout = self._analyze(staging)
        job.layout = layout
        if layout.kind == "loose" and len(layout.roots) > 1:
            self._update(job, state=JobState.NEEDS_CHOICE, candidates=layout.roots, notes=layout.notes,
                         message="This archive contains several mod folders. Choose one to install.")
            return
        root = layout.roots[0] if layout.kind == "loose" else None
        self._install_step(job, root)

    def _api_key(self) -> str:
        try:
            key = self._get_api_key()
        except SecretError:
            raise _Failed(BAD_SAVED_KEY_MESSAGE) from None
        if not key:
            raise _Failed(NO_KEY_MESSAGE)
        return key

    def _account(self, client: Any, api_key: str) -> NexusAccount:
        fingerprint = _key_fingerprint(api_key)
        cached = self._account_cache
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
        account = client.validate_key()
        self._account_cache = (fingerprint, account)
        return account

    def _mods_dir(self) -> Path:
        value = str(self._settings.effective_mods_dir(self._paths))
        try:
            return validate_mods_dir(self._paths, self._settings, value)
        except ConfigError as exc:
            raise _Failed(f"The mod library folder is not usable: {exc}") from None

    def _fetch(self, job: _Job, urls: list[str], mods_dir: Path, meta: ModMeta, expected: int | None) -> Path:
        folder = library.downloads_dir(mods_dir)
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise _Failed(f"Could not create the download folder {folder}: {exc.strerror or exc}") from None
        name = sanitize_component(meta.file_name or f"{meta.mod_id}-{meta.file_id}", fallback="download", max_length=120)
        self._update(job, state=JobState.DOWNLOADING, bytes_done=0, message="Downloading...")
        last_emit = [0.0]

        def progress(done: int, total: int | None) -> None:
            now = time.monotonic()
            if now - last_emit[0] >= _PROGRESS_INTERVAL or (total is not None and done >= total):
                last_emit[0] = now
                self._update(job, bytes_done=done, bytes_total=total)

        last_error: DownloadError | None = None
        for url in urls:
            dest = _unique_path(folder, name)
            try:
                result = self._download(url, dest, expected_size=expected, progress=progress, cancel_event=job.cancel,
                                        transport=self._transport, disk_free=self._disk_free)
            except DownloadCancelled:
                raise _Cancelled() from None
            except DownloadError as exc:
                last_error = exc
                if exc.retryable:
                    continue
                break
            path = Path(getattr(result, "path", dest))
            self._update(job, bytes_done=getattr(result, "size", job.snapshot.bytes_done), archive_path=path)
            return path
        raise _Failed(str(last_error) if last_error is not None else "Nexus Mods did not offer a download location.")

    def _save_installer(self, job: _Job, archive: Path, mods_dir: Path) -> None:
        folder = library.installers_dir(mods_dir)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            target = _unique_path(folder, archive.name if archive.suffix.casefold() == ".exe" else archive.name + ".exe")
            os.replace(archive, target)
        except OSError as exc:
            raise _Failed(f"The download is an installer program, but it could not be moved aside: {exc.strerror or exc}") from None
        self._update(
            job, state=JobState.INSTALLER_SAVED, installer_path=target, archive_path=None,
            message=(f"This download is an installer program. It was saved to {target} and was NOT run. "
                     "Run it yourself only if you trust it."),
        )

    def _install_step(self, job: _Job, root: str | None) -> None:
        if job.staging is None or job.layout is None or job.meta is None or job.mods_dir is None:
            raise _Failed("This download has nothing to install.")
        self._check_cancel(job)
        self._update(job, state=JobState.INSTALLING, message="Installing...")
        try:
            installed = self._install(job.staging, job.layout, root, job.mods_dir, job.meta,
                                      paths=self._paths, settings=self._settings)
        except LibraryError as exc:
            raise _Failed(str(exc)) from None
        self._discard_staging(job)
        archive = job.snapshot.archive_path
        message = f"Installed to {installed.path}."
        if archive is not None:
            try:
                archive.unlink(missing_ok=True)
                archive = None
            except OSError:
                message += f" The downloaded file could not be deleted: {archive}"
        self._update(job, state=JobState.INSTALLED, installed=installed, archive_path=archive,
                     candidates=(), message=message)

    def _discard_staging(self, job: _Job) -> None:
        staging = job.staging
        if staging is None:
            return
        for path in (staging, staging.parent / f"{staging.name}.install"):
            try:
                remove_tree_no_follow(path)
            except OSError:
                pass  # cleanup_stale() removes it next time
        job.staging = None

    # ----- state -----

    @staticmethod
    def _cancel_message(job: _Job) -> str:
        archive = job.snapshot.archive_path
        if archive is not None and archive.exists():
            return f"Cancelled. The downloaded file was kept: {archive}"
        return "Cancelled."

    @staticmethod
    def _failure_message(job: _Job, message: str) -> str:
        archive = job.snapshot.archive_path
        if archive is not None and archive.exists():
            return f"{message} The downloaded file was kept: {archive}"
        return message

    def _update(self, job: _Job, **changes: Any) -> None:
        with self._cond:
            job.snapshot = replace(job.snapshot, **changes)
            snapshot = job.snapshot
        self._emit(snapshot)

    def _emit(self, snapshot: JobSnapshot) -> None:
        callback = self._on_change
        if callback is None:
            return
        try:
            callback(snapshot)
        except Exception:  # a UI callback error must not break the queue
            pass


def _describe(exc: BaseException) -> str:
    if isinstance(exc, (NexusError, DownloadError, ArchiveError, LibraryError, NxmError)):
        return str(exc)
    if isinstance(exc, ConfigError):
        return f"The mod library folder is not usable: {exc}"
    if isinstance(exc, OSError):
        return f"A file operation failed: {exc.strerror or type(exc).__name__}"
    return f"Something went wrong ({type(exc).__name__})."
