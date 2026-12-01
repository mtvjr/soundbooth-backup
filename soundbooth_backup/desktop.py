"""Qt-independent desktop use cases; one background coordinator owns each operation."""

from __future__ import annotations
from collections import OrderedDict, deque
from contextlib import contextmanager
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
import hashlib
import json
import threading
from typing import Callable

from .audio import AudioTools
from .errors import (
    BackupError,
    Cancelled,
    OwnershipError,
    AuthenticationRequired,
    PersistentNetworkFailure,
    describe_error,
)
from .locations import manifest_ownership
from .models import Book, LibraryEntry
from .network import NetworkClient, NetworkSettings
from .provider import SoundboothProvider
from .service import BackupService, BookProgress, Options, Report, rebuild, verify_completed_audiobook
from .storage import Store
from .diagnostics import unexpected_failure
from .inventory import LocalBackup, read_inventory
from .manifests import read_manifest, resolve_record
from .filesystem import write_json, safe_path
from .library_order import ordered_library
from .previews import Preview, PreviewCache, MAX_COVER_BYTES
from .synopsis import preserve_description
from .transfers import TransferQueue


@dataclass(frozen=True)
class DesktopState:
    busy: bool
    phase: str
    message: str
    entries: tuple[LibraryEntry, ...]
    outputs: tuple[str, ...]
    logs: tuple[str, ...]
    error: str | None
    detail_id: str = ""
    detail_book: Book | None = None
    detail_cover: bytes = b""
    cover_versions: tuple[tuple[str, str], ...] = ()
    detail_error: str = ""
    book_progress: tuple[BookProgress, ...] = ()
    local_backups: tuple[LocalBackup, ...] = ()
    preview_scanning: bool = False
    preview_message: str = ""
    durations: tuple[tuple[str, float], ...] = ()
    authentication_failure: str | None = None
    authentication_verified: str | None = None
    download_rate: float = 0.0
    library_loaded: bool = False


class DesktopController:
    """No Qt objects, credentials in snapshots, UI-thread I/O, or concurrent root owners."""

    def __init__(self, root: Path, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe"):
        self.root = Path(root).expanduser().absolute()
        self.ffmpeg, self.ffprobe = ffmpeg, ffprobe
        self._lock = threading.RLock()
        self._executor = ThreadPoolExecutor(1, thread_name_prefix="desktop-coordinator")
        self._preview_executor = ThreadPoolExecutor(1, thread_name_prefix="library-previews")
        self._preview_future: Future | None = None
        self._preview_cancel = threading.Event()
        self._preview_pause = threading.Event()
        self._refresh_synopses = False
        self._preview_key: tuple | None = None
        self._preview_selected = ""
        self._preview_scanning = False
        self._preview_message = ""
        self._preview_errors: dict[str, str] = {}
        self._transfers = TransferQueue()
        self._cancel = threading.Event()
        self._busy = False
        self._closed = False
        self._phase = "idle"
        self._message = "Refresh Library to fetch your purchases."
        self._error: str | None = None
        self._entries: tuple[LibraryEntry, ...] = ()
        self._outputs: tuple[str, ...] = ()
        self._logs: deque[str] = deque(maxlen=500)
        self._library_loaded = False
        self._catalog_session: str | None = None
        self._secret = ""
        self._detail_id = ""
        self._detail_book: Book | None = None
        self._detail_cover = b""
        self._detail_error = ""
        self._detail_cache: OrderedDict[str, tuple[Book, bytes]] = OrderedDict()
        self._durations: dict[str, float] = {}
        self._cover_versions: dict[str, str] = {}
        self._authentication_failure: str | None = None
        self._authentication_verified: str | None = None
        self._book_progress: tuple[BookProgress, ...] = ()
        self._local_backups: tuple[LocalBackup, ...] = ()

    def snapshot(self) -> DesktopState:
        with self._lock:
            return DesktopState(
                library_loaded=self._library_loaded,
                busy=self._busy,
                phase=self._phase,
                message=self._message,
                entries=self._entries,
                outputs=self._outputs,
                logs=tuple(self._logs),
                error=self._error,
                detail_id=self._detail_id,
                detail_book=self._detail_book,
                detail_cover=self._detail_cover,
                cover_versions=tuple(self._cover_versions.items()),
                detail_error=self._detail_error,
                book_progress=self._book_progress,
                local_backups=self._local_backups,
                preview_scanning=self._preview_scanning,
                preview_message=self._preview_message,
                durations=tuple(self._durations.items()),
                authentication_failure=self._authentication_failure,
                authentication_verified=self._authentication_verified,
                download_rate=self._transfers.download_rate(),
            )

    @staticmethod
    def _token(value: str) -> str:
        if not isinstance(value, str):
            raise ValueError("Paste only the session-token value")
        value = value.strip()
        if not value or any(c in value for c in "\r\n;"):
            raise ValueError("Paste only the session-token value, without other cookies")
        return value

    def _safe(self, message: str) -> str:
        return message.replace(self._secret, "[session token]") if self._secret else message

    def _emit(self, message: str):
        with self._lock:
            self._logs.append(self._safe(str(message)))

    def _start(self, phase: str, operation: Callable[[], str], secret: str = "", book_progress=None):
        with self._lock:
            if self._closed:
                raise RuntimeError("The desktop controller is closed")
            if self._busy:
                raise OwnershipError("Wait for the active operation, or cancel it first")
            self._secret = secret
            if book_progress is not None:
                self._book_progress = book_progress
            self._cancel = threading.Event()
            self._busy, self._phase, self._message, self._error = True, phase, "Working…", None
            self._logs.append(f"Started: {phase}")
            try:
                self._executor.submit(self._work, operation)
            except BaseException:
                self._busy = False
                self._secret = ""
                raise

    def _work(self, operation: Callable[[], str]):
        try:
            message = operation()
            phase = "cancelled" if self._cancel.is_set() else "complete"
            error = None
        except Cancelled:
            message, phase, error = "Cancelled. Completed backups are preserved.", "cancelled", None
        except AuthenticationRequired as exc:
            self._record_session_rejection(self._secret)
            message, phase, error = str(exc), "failed", str(exc)
        except (BackupError, ValueError, OSError, KeyError) as exc:
            message, phase, error = describe_error(exc), "failed", describe_error(exc)
        except Exception as exc:
            message = error = unexpected_failure(exc, "background operation")
            phase = "failed"
        with self._lock:
            if error is None and phase == "complete" and self._phase == "loading library":
                self._authentication_failure = None
                self._authentication_verified = hashlib.sha256(self._secret.encode()).hexdigest()
            self._message, self._phase = self._safe(message), phase
            self._error = self._safe(error) if error else None
            self._logs.append(self._message)
            self._secret, self._busy = "", False

    def _record_session_rejection(self, token):
        with self._lock:
            self._authentication_failure = hashlib.sha256(token.encode()).hexdigest()
            if self._authentication_verified == self._authentication_failure:
                self._authentication_verified = None

    def _tools(self, options: Options | None = None) -> AudioTools:
        return AudioTools(self.ffmpeg, self.ffprobe, (options or Options()).audio, self._cancel)

    def _warnings(self, store: Store):
        for warning in store.warnings:
            self._emit(f"Notice: {warning}")

    def load_library(self, token: str, network: NetworkSettings | None = None, root: Path | None = None):
        token = self._token(token)
        settings = network or NetworkSettings()
        root = Path(root or self.root).expanduser().absolute()
        self.change_root(root)
        with self._lock:
            if self._busy:
                raise OwnershipError("Another operation is active")

        def operation():
            with NetworkClient(token, settings, cancel=self._cancel, coordinator=self._transfers) as client:
                entries = SoundboothProvider(client).library()
            session = hashlib.sha256(token.encode()).hexdigest()
            with Store(root).lock() as store:
                write_json(
                    safe_path(store.root, "library.json"),
                    {
                        "session_fingerprint": session,
                        "entries": [entry.model_dump(mode="json") for entry in entries],
                    },
                )
                local = read_inventory(store)
            with self._lock:
                self._set_inventory(local)
                self._entries = tuple(entries)
                self._catalog_session = session
                self._library_loaded = session is not None
                self._preview_key = None
                self._refresh_synopses = True
                self._preview_errors.clear()
                self._detail_cache.clear()
                self._cover_versions.clear()
                self._detail_id, self._detail_book, self._detail_cover = "", None, b""
                self._detail_error = ""
            return f"Loaded {len(entries)} titles. Library completeness is unknown; check your selection."

        self._start("loading library", operation, token, ())

    def _update_progress(self, rows: tuple[BookProgress, ...]):
        with self._lock:
            self._book_progress = tuple(replace(row, activity=self._safe(row.activity)) for row in rows)

    def show_cached_details(self, book_id: str) -> bool:
        """Allow local browsing while the backup owns the single network lane."""
        with self._lock:
            cached = self._detail_cache.get(book_id)
            if cached is None:
                return False
            self._detail_id = book_id
            self._detail_book, self._detail_cover = cached
            self._detail_error = self._preview_errors.get(book_id, "")
            self._detail_cache.move_to_end(book_id)
            return True

    def cached_details(self, book_id: str):
        """Read immutable cached details without changing selection or starting work."""
        with self._lock:
            cached = self._detail_cache.get(book_id)
            error = self._preview_errors.get(book_id, "")
            if cached is None:
                return (None, b"", error) if error else None
            return (*cached, error)

    def prioritize_details(self, book_id: str):
        with self._lock:
            if book_id != self._preview_selected:
                self._preview_selected = book_id
                if book_id not in self._detail_cache:
                    entry = next((entry for entry in self._entries if entry.id == book_id), None)
                    if entry is not None:
                        self._preview_executor.submit(self._load_cached_preview, self.root, entry)
            self.show_cached_details(book_id)
            if book_id in self._preview_errors and book_id not in self._detail_cache:
                self._detail_id, self._detail_book, self._detail_cover = book_id, None, b""
                self._detail_error = self._preview_errors[book_id]
        self._transfers.wake()

    def _load_cached_preview(self, root, entry):
        preview = PreviewCache(root).read(entry)
        if preview is not None:
            with self._lock:
                if self.root == root and entry in self._entries:
                    self._cache_preview(entry.id, preview.book, preview.cover)
                    if self._preview_selected == entry.id:
                        self.show_cached_details(entry.id)

    def prefetch_library(self, token: str = "", network: NetworkSettings | None = None):
        """Scan all purchases without occupying the foreground-operation slot."""
        token = token.strip()
        with self._lock:
            if self._closed or not self._entries or self._preview_pause.is_set():
                return
            if self._preview_future is not None and not self._preview_future.done():
                return
            fingerprint = hashlib.sha256(token.encode()).hexdigest() if token else None
            authorized = (
                bool(fingerprint)
                and fingerprint == self._catalog_session
                and fingerprint != self._authentication_failure
            )
            local = {row.entry.id: row.manifest for row in self._local_backups if row.manifest}
            key = (
                self.root,
                self._entries,
                self._catalog_session if authorized else None,
                tuple(local.items()),
            )
            if key == self._preview_key:
                return
            self._preview_key = key
            self._preview_scanning = True
            self._preview_future = self._preview_executor.submit(
                self._scan_previews,
                self.root,
                self._entries,
                local,
                token if authorized else "",
                network or NetworkSettings(),
                self._refresh_synopses,
            )
            self._refresh_synopses = False

    def _scan_previews(self, root, entries, local, token, settings, refresh_synopses=False):
        cache = PreviewCache(root)
        pending = list(ordered_library(entries))
        completed: set[str] = set()

        active_entry = None

        def priority():
            # Selection can change while a request is queued. Finish the current
            # metadata task, then select the highlighted pending book next.
            selected = self._preview_selected
            return (
                0
                if (active_entry and active_entry.id == selected)
                or any(entry.id == selected for entry in pending)
                else 20
            )

        def next_entry():
            nonlocal active_entry
            selected = next((entry for entry in pending if entry.id == self._preview_selected), pending[0])
            pending.remove(selected)
            active_entry = selected
            return selected

        def accept(entry, preview):
            with self._lock:
                if self.root != root or self._entries != entries:
                    return
                self._cache_preview(entry.id, preview.book, preview.cover)
                if self._preview_selected == entry.id:
                    self.show_cached_details(entry.id)
                completed.add(entry.id)
                self._preview_message = f"Library details: {len(completed)}/{len(entries)} loaded"

        try:
            missing = []
            while pending and not self._preview_cancel.is_set() and not self._preview_pause.is_set():
                if self.root != root or self._entries != entries:
                    return
                entry = next_entry()
                preview = cache.read(entry, backup=local.get(entry.id))
                if preview is None and entry.id in local:
                    try:
                        path = local[entry.id]
                        with manifest_ownership(path):
                            value = read_manifest(path)
                            cover = value.cover
                            prior = cache.read(entry)
                            artwork = (
                                resolve_record(path, value, cover).read_bytes()
                                if cover and cover.size <= MAX_COVER_BYTES
                                else prior.cover
                                if prior
                                else b""
                            )
                            book = preserve_description(value.book, prior.book if prior else None)
                            preview = Preview(book, artwork)
                        cache.save(entry, preview, backup=path)
                    except (BackupError, OSError, ValueError):
                        pass
                if (
                    preview is None
                    or preview.cover_pending
                    or (
                        not preview.book.description.strip()
                        and (refresh_synopses or preview.synopsis_state == "unattempted")
                    )
                ):
                    missing.append(entry)
                if preview is not None:
                    accept(entry, preview)
            pending = missing
            if not token or not pending or self._preview_cancel.is_set():
                return
            with NetworkClient(
                token, settings, cancel=self._preview_cancel, coordinator=self._transfers
            ) as client:
                provider = SoundboothProvider(client)
                client.priority = priority
                while pending and not self._preview_cancel.is_set() and not self._preview_pause.is_set():
                    if self.root != root or self._entries != entries:
                        return
                    active_entry = None
                    with client.task(priority):
                        if self._preview_pause.is_set():
                            return
                        entry = next_entry()
                        try:
                            prior = cache.read(entry, backup=local.get(entry.id))
                            remote = provider.book(entry.id, entry=entry)
                            book = preserve_description(remote.book, prior.book if prior else None)
                            if prior is not None and entry.id in local:
                                # Enrich the completed snapshot without changing its other labels.
                                book = prior.book.model_copy(update={"description": book.description})
                            artwork = prior.cover if prior else b""
                            cover_pending = prior.cover_pending if prior else False
                            warning = ""
                            if prior is None or prior.cover_pending:
                                if remote.cover_url:
                                    try:
                                        artwork = client.bytes(
                                            remote.cover_url,
                                            authenticated=False,
                                            expected_types=("image/jpeg", "image/png", "image/webp"),
                                            max_bytes=MAX_COVER_BYTES,
                                        )
                                        cover_pending = False
                                    except Cancelled:
                                        raise
                                    except BackupError:
                                        cover_pending = True
                                elif book.cover_required:
                                    cover_pending = True
                                if cover_pending:
                                    warning = "Cover unavailable; book metadata has been saved."
                            preview = Preview(book, artwork, cover_pending, remote.synopsis_state)
                            for message in remote.warnings:
                                self._emit(message)
                            cache.save(entry, preview, backup=local.get(entry.id))
                            with self._lock:
                                self._preview_errors.pop(entry.id, None)
                                if warning:
                                    self._preview_errors[entry.id] = warning
                            accept(entry, preview)
                        except (AuthenticationRequired, PersistentNetworkFailure) as exc:
                            if isinstance(exc, AuthenticationRequired):
                                self._record_session_rejection(token)
                            self._emit(
                                "Automatic library details paused; refresh your session or try again later."
                            )
                            break
                        except Cancelled:
                            break
                        except (BackupError, OSError, ValueError):
                            with self._lock:
                                self._preview_errors[entry.id] = (
                                    "Metadata unavailable; refresh the library to retry."
                                )
                            self._emit(
                                f"Library details unavailable for {entry.title}; other titles will continue."
                            )
        except Cancelled:
            pass
        except Exception as error:
            self._emit(unexpected_failure(error, "automatic library previews"))
        finally:
            with self._lock:
                self._preview_scanning = False

    def _cache_preview(self, book_id: str, book: Book, artwork: bytes) -> None:
        """Called under the controller lock after successful local or online loading."""
        self._detail_cache[book_id] = (book, artwork)
        self._cover_versions[book_id] = hashlib.sha256(artwork).hexdigest() if artwork else ""
        self._durations[book_id] = sum(chapter.duration_seconds for chapter in book.chapters)
        self._detail_cache.move_to_end(book_id)
        while (
            len(self._detail_cache) > 16
            or sum(len(item[1]) for item in self._detail_cache.values()) > 32 * 1024**2
        ):
            oldest = next(key for key in self._detail_cache if key != self._preview_selected)
            del self._detail_cache[oldest]

    def _report(self, report: Report) -> str:
        with self._lock:
            self._outputs = tuple(str(p) for p in report.outputs)
        self._emit(f"Run ID: {report.run_id}")
        for book, error in report.failures.items():
            self._emit(f"{book}: {error}")
        if report.cancelled:
            return "Cancelled. Check unfinished books and choose Back up selected to continue."
        if report.failures:
            # Retain usable completed outputs while showing incomplete work as a failure.
            raise BackupError(
                f"Finished with failures: {len(report.outputs)} completed; {len(report.failures)} failed. "
                "Check unfinished books and choose Back up selected."
            )
        return f"Finished: {len(report.outputs)} book(s) backed up."

    def backup(
        self,
        token: str,
        selected_ids: list[str],
        root: Path,
        options: Options | None = None,
        network: NetworkSettings | None = None,
    ):
        token = self._token(token)
        options = options or Options()
        settings = network or NetworkSettings()
        root = Path(root).expanduser().absolute()
        self.change_root(root)
        with self._lock:
            if hashlib.sha256(token.encode()).hexdigest() != self._catalog_session:
                raise ValueError("Your session changed. Refresh Library before selecting books.")
            known = {entry.id: entry for entry in self._entries}
            wanted = list(dict.fromkeys(selected_ids))
            if not wanted or not set(wanted) <= known.keys():
                raise ValueError("Select at least one title from the loaded library")
            entries = [known[book_id] for book_id in wanted]

        self._start(
            "backing up",
            lambda: self._backup_entries(token, entries, root, options, settings),
            token,
            tuple(BookProgress(e.id) for e in entries),
        )

    def _backup_entries(self, token, entries, root, options, settings, on_progress=None):
        with NetworkClient(token, settings, cancel=self._cancel, coordinator=self._transfers) as client:
            provider = SoundboothProvider(client)
            with Store(root).lock() as store:
                self._warnings(store)
                report = BackupService(
                    store,
                    provider,
                    self._tools(options),
                    options,
                    self._cancel,
                    self._emit,
                    on_progress=on_progress or self._update_progress,
                    cache_mutation=self._pause_previews,
                ).run(entries)
                local = read_inventory(store)
                with self._lock:
                    self._set_inventory(local)
        return self._report(report)

    def _set_inventory(self, local: tuple[LocalBackup, ...]) -> None:
        with self._lock:
            old = {row.entry.id: row.manifest for row in self._local_backups}
            for row in local:
                if old.get(row.entry.id) != row.manifest:
                    self._detail_cache.pop(row.entry.id, None)
                    self._durations.pop(row.entry.id, None)
            self._local_backups = local

    @contextmanager
    def _pause_previews(self, book_id: str):
        """Finish the current preview before removing the selected book's cached files."""
        with self._lock:
            self._preview_pause.set()
            future = self._preview_future
        try:
            if future:
                future.result()
            yield
        finally:
            with self._lock:
                self._detail_cache.pop(book_id, None)
                self._durations.pop(book_id, None)
                self._preview_errors.pop(book_id, None)
                self._preview_key = None
                if self._detail_id == book_id:
                    self._detail_book, self._detail_cover = None, b""
            self._preview_pause.clear()

    def _read_local(self, root: Path) -> tuple[LocalBackup, ...]:
        if not Store(root).root.exists():
            return ()
        with Store(root).lock() as store:
            return read_inventory(store)

    def refresh_local(self, root: Path):
        root = Path(root).expanduser().absolute()
        self.change_root(root)

        def operation():
            entries: tuple[LibraryEntry, ...] = ()
            session = None
            catalog = safe_path(Store(root).root, "library.json")
            try:
                value = json.loads(catalog.read_text(encoding="utf-8"))
                entries = tuple(LibraryEntry(**entry) for entry in value["entries"])
                session = value["session_fingerprint"]
                if not isinstance(session, str) or len(session) != 64:
                    raise ValueError("Invalid saved session fingerprint")
            except FileNotFoundError:
                pass
            except (ValueError, KeyError, TypeError):
                self._emit("Saved library could not be read; use Refresh Library to reload it.")
                entries, session = (), None
            # The purchase catalog is independent of backup verification. Show it
            # immediately, even if scanning large audiobooks is slow or fails.
            with self._lock:
                self._entries = entries
                self._catalog_session = session
                self._library_loaded = session is not None
            local = self._read_local(root)
            with self._lock:
                self._set_inventory(local)
                self._outputs = tuple(str(row.manifest) for row in local if row.manifest)
                by_id = {entry.id: entry for entry in entries}
                for row in local:
                    by_id.setdefault(row.entry.id, row.entry)
                self._entries = tuple(by_id.values())
                self._catalog_session = session
                self._library_loaded = session is not None
            message = (
                f"Loaded {len(by_id)} saved library titles; "
                f"{sum(row.audiobook is not None for row in local)} downloaded audiobook(s)."
            )
            if not entries:
                message += " Refresh Library to include purchases not yet backed up."
            return message

        self._start("checking local backups", operation, book_progress=())

    def change_root(self, root: Path) -> None:
        root = Path(root).expanduser().absolute()
        with self._lock:
            if self.root == root:
                return
            if self._busy:
                raise OwnershipError("Wait for the active operation before changing folders.")
            self.root = root
            self._library_loaded = False
            self._local_backups = ()
            self._book_progress = ()
            self._outputs = ()
            self._detail_cache.clear()
            self._durations.clear()
            self._cover_versions.clear()
            self._preview_errors.clear()
            self._preview_key = None
            self._preview_message = ""
            self._detail_id, self._detail_book, self._detail_cover = "", None, b""

    def _resume_run(
        self,
        token: str,
        run_id: str,
        root: Path,
        settings: NetworkSettings,
        on_progress=None,
        entry_order=None,
    ):
        with Store(root).lock(exclusive=False) as inspection:
            saved = inspection.load_run(run_id)
        options = Options.from_dict(saved["settings"]["options"])
        if saved["status"] not in ("Active", "Resumable"):
            raise ValueError("Select an active or resumable run")
        if saved["settings"].get("mode") == "offline":
            source = Path(saved["settings"]["source_manifest"])
            destination = Store(root)
            with destination.lock():
                if destination.completed_backup(run_id, saved["books"][0]["id"]):
                    result = rebuild(
                        destination, source, self._tools(options), options, self._emit, resume_id=run_id
                    )
                    with self._lock:
                        self._outputs = (str(result),)
                    return "Recovered the completed offline build."
            with manifest_ownership(source, destination.root), destination.lock() as store:
                result = rebuild(store, source, self._tools(options), options, self._emit, resume_id=run_id)
            with self._lock:
                self._outputs = (str(result),)
            return "Offline build completed."
        secret = self._token(token)
        with NetworkClient(secret, settings, cancel=self._cancel, coordinator=self._transfers) as client:
            with Store(root).lock() as store:
                self._warnings(store)
                entries = [LibraryEntry(**e) for e in saved["settings"]["entries"]]
                if entry_order is not None:
                    rank = {book_id: i for i, book_id in enumerate(entry_order)}
                    entries.sort(key=lambda entry: rank[entry.id])
                report = BackupService(
                    store,
                    SoundboothProvider(client),
                    self._tools(options),
                    options,
                    self._cancel,
                    self._emit,
                    on_progress=on_progress or self._update_progress,
                    cache_mutation=self._pause_previews,
                ).run(entries, run_id)
                local = read_inventory(store)
                with self._lock:
                    self._set_inventory(local)
        return self._report(report)

    def _selected_backups(self, selected_ids: list[str]) -> list[LocalBackup]:
        local = {row.entry.id: row for row in self.snapshot().local_backups}
        return [local[book_id] for book_id in dict.fromkeys(selected_ids) if book_id in local]

    def backup_selected(
        self,
        token: str,
        selected_ids: list[str],
        root: Path,
        options: Options | None = None,
        network: NetworkSettings | None = None,
    ):
        root = Path(root).expanduser().absolute()
        self.change_root(root)
        state = self.snapshot()
        replace_existing = bool(options and options.replace_backups)
        local = {row.entry.id: row for row in state.local_backups}
        known = {row.entry.id: row.entry for row in state.local_backups}
        known.update((entry.id, entry) for entry in state.entries)
        if not selected_ids or not set(selected_ids) <= known.keys():
            raise ValueError("Check books in the loaded library before backing up.")
        entries = [
            known[book_id]
            for book_id in dict.fromkeys(selected_ids)
            if replace_existing
            or book_id not in local
            or not local[book_id].audiobook
            or local[book_id].run_id
        ]
        if not entries:
            raise ValueError("The checked books are already downloaded.")
        rows = [
            local[entry.id]
            for entry in entries
            if not replace_existing and entry.id in local and local[entry.id].run_id
        ]
        resuming = {row.entry.id for row in rows}
        fresh = [entry for entry in entries if entry.id not in resuming]
        if fresh or any(not row.offline for row in rows):
            token = self._token(token)
        if fresh and hashlib.sha256(token.encode()).hexdigest() != self._catalog_session:
            raise ValueError("Your session changed. Refresh Library before starting new backups.")
        groups: list[tuple[str | None, list[LibraryEntry]]] = []
        for entry in entries:
            run_id = local[entry.id].run_id if entry.id in resuming else None
            if groups and groups[-1][0] == run_id:
                groups[-1][1].append(entry)
            else:
                groups.append((run_id, [entry]))
        progress = {entry.id: BookProgress(entry.id) for entry in entries}

        def observe(updates):
            progress.update((row.book_id, row) for row in updates)
            self._update_progress(tuple(progress.values()))

        def operation():
            failures: list[str] = []
            outputs: list[str] = []
            visited_runs: set[str] = set()
            for run_id, batch in groups:
                book_ids = [entry.id for entry in batch]
                if self._cancel.is_set():
                    break
                try:
                    with self._lock:
                        self._outputs = ()
                    if run_id is None:
                        message = self._backup_entries(
                            token, batch, root, options or Options(), network or NetworkSettings(), observe
                        )
                    else:
                        with Store(root).lock() as store:
                            current_run = run_id
                            if run_id in visited_runs:
                                # An earlier batch may have split this saved run. Find
                                # the remaining child's current identity without changing its inputs.
                                current_run = next(
                                    (
                                        run["id"]
                                        for run in reversed(store.list_runs())
                                        if run["status"] in ("Active", "Resumable")
                                        and set(book_ids)
                                        <= {
                                            entry["id"]
                                            for entry in run["settings"].get("entries", run["books"])
                                        }
                                    ),
                                    run_id,
                                )
                            selected_run = store.split_run(current_run, set(book_ids))
                            visited_runs.add(run_id)
                        message = self._resume_run(
                            token.strip(),
                            selected_run,
                            root,
                            network or NetworkSettings(),
                            observe,
                            entry_order=book_ids,
                        )
                    self._emit(message)
                    for book_id in book_ids:
                        if progress[book_id].status == "queued" and not self._cancel.is_set():
                            progress[book_id] = BookProgress(book_id, 1, 1, "published", "Backup complete")
                except Cancelled:
                    break
                except (BackupError, OSError, ValueError) as error:
                    failures.append(str(error))
                    self._emit(str(error))
                    for book_id in book_ids:
                        if progress[book_id].status in ("running", "queued"):
                            progress[book_id] = BookProgress(
                                book_id, status="failed", activity=self._safe(str(error))
                            )
                self._update_progress(tuple(progress.values()))
                outputs.extend(self.snapshot().outputs)
            local = self._read_local(root)
            with self._lock:
                self._set_inventory(local)
                self._outputs = tuple(dict.fromkeys(outputs))
            if self._cancel.is_set():
                self._update_progress(
                    tuple(
                        replace(row, status="cancelled", activity="Backup cancelled")
                        if row.status in ("queued", "running")
                        else row
                        for row in progress.values()
                    )
                )
                return "Cancelled backup. Check unfinished books and choose Back up selected to continue."
            if failures:
                raise BackupError(
                    f"Finished checked backups with {len(failures)} failed backup group(s). See the log for details."
                )
            return f"Finished: {len(entries)} checked book(s) backed up."

        self._start("backing up", operation, token.strip(), tuple(progress.values()))

    def verify_selected(self, selected_ids: list[str]):
        wanted = set(selected_ids)
        rows = [row for row in self._selected_backups(selected_ids) if row.manifest and row.audiobook]
        if not rows:
            raise ValueError("Check downloaded books to verify their audiobooks.")
        progress = {row.entry.id: BookProgress(row.entry.id, total_steps=1) for row in rows}

        def operation():
            passed = failed = 0
            for row in rows:
                if self._cancel.is_set():
                    break
                book_id = row.entry.id
                progress[book_id] = BookProgress(
                    book_id, 0, 1, "running", "Verifying audiobook", ("validate",)
                )
                self._update_progress(tuple(progress.values()))
                try:
                    assert row.manifest is not None
                    with manifest_ownership(row.manifest):
                        value = verify_completed_audiobook(
                            row.manifest, self._tools(), cancel=self._cancel, audiobook=row.audiobook
                        )
                    passed += 1
                    progress[book_id] = BookProgress(book_id, 1, 1, "published", "Verified audiobook")
                    self._emit(f"Verified: {value.book.title}")
                except Cancelled:
                    break
                except (BackupError, OSError, ValueError) as error:
                    failed += 1
                    progress[book_id] = BookProgress(book_id, 0, 1, "failed", self._safe(str(error)))
                    self._emit(f"Verification failed for {row.entry.title}: {error}")
                self._update_progress(tuple(progress.values()))
            if self._cancel.is_set():
                for book_id, status in progress.items():
                    if status.status in ("running", "queued"):
                        progress[book_id] = BookProgress(book_id, 0, 1, "cancelled", "Verification cancelled")
                self._update_progress(tuple(progress.values()))
                return f"Cancelled verification: {passed} book(s) verified."
            if failed:
                raise BackupError(
                    f"Verification finished: {passed} passed; {failed} failed. See the log for details."
                )
            skipped = len(wanted) - len(rows)
            return f"Verified {passed} checked audiobook(s)." + (
                f" Skipped {skipped} without downloads." if skipped else ""
            )

        self._start("verifying backups", operation, book_progress=tuple(progress.values()))

    def cancel(self):
        with self._lock:
            if self._busy:
                self._cancel.set()
                self._phase = "cancelling"
                self._message = "Stopping workers safely…"

    def clear_cache(self, root: Path):
        self._maintain(root, [])

    def delete_selected(self, selected_ids: list[str], root: Path):
        self.change_root(root)
        with self._lock:
            known = {entry.id: entry for entry in self._entries}
            wanted = list(dict.fromkeys(selected_ids))
            if not wanted or not set(wanted) <= known.keys():
                raise ValueError("Check books in the library before deleting downloads.")
            entries = [known[book_id] for book_id in wanted]
        self._maintain(root, entries)

    def _maintain(self, root: Path, entries: list[LibraryEntry]):
        root = Path(root).expanduser().absolute()
        self.change_root(root)
        with self._lock:
            if self._busy:
                raise OwnershipError("Wait for the active operation before removing files.")
            self._preview_pause.set()
            preview = self._preview_future

        def operation():
            try:
                if preview:
                    preview.result()  # Finish the current preview task; do not interrupt its transfer.
                with Store(root).lock() as store:
                    count = store.delete_selected(entries) if entries else store.clear_cache()
                    local = read_inventory(store)
                with self._lock:
                    self._set_inventory(local)
                    self._book_progress = ()
                    self._preview_key = None
                    self._preview_message = ""
                return (
                    f"Deleted backups for {count} book(s). Library metadata retained."
                    if entries
                    else f"Cleared {count} cached file(s). Library metadata and covers retained."
                )
            finally:
                self._preview_pause.clear()

        try:
            self._start("deleting selected backups" if entries else "clearing cache", operation)
        except BaseException:
            self._preview_pause.clear()
            raise

    def close(self):
        with self._lock:
            if self._busy:
                raise OwnershipError("Cancel and wait for workers before closing")
            self._closed = True
            self._preview_cancel.set()
            self._secret = ""
        self._executor.shutdown(wait=True, cancel_futures=True)
        self._preview_executor.shutdown(wait=True, cancel_futures=True)

    def shutdown(self):
        """Application-exit fallback: cancel and join, even if native Quit bypassed window close."""
        with self._lock:
            self._closed = True
            self._preview_cancel.set()
            self._cancel.set()
        self._executor.shutdown(wait=True, cancel_futures=False)
        self._preview_executor.shutdown(wait=True, cancel_futures=True)
        with self._lock:
            self._secret = ""
