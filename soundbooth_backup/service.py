"""Coordinate fixed backup stages; only this thread mutates shared storage."""

from __future__ import annotations
from concurrent.futures import Future, ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import dataclass, field, replace
from contextlib import nullcontext
from pathlib import Path
import hashlib
import os
import threading
import uuid
from typing import Callable

from .audio import AudioTools
from .errors import (
    AuthenticationRequired,
    BackupError,
    BlockedCapacity,
    Cancelled,
    IntegrityFailure,
    PersistentNetworkFailure,
    ProviderSchemaChanged,
    StorageFailure,
    InvalidMedia,
)
from .jobs import BudgetSettings, Job, Kind, Ledger, Resources
from .models import Asset, AudioEvidence, AudioSettings, Book, Chapter, LibraryEntry
from .provider import RemoteBook, SoundboothProvider
from .previews import PreviewCache
from .synopsis import preserve_description
from .storage import Store
from .manifests import resolve_audio, read_manifest, verify_files, verify_audiobook, resolve_record
from .stages import STAGES, Lane, ProgressStatus, task_count
from .records import Manifest, build_fingerprint
from .checkpoints import Candidate
from .filesystem import check_file, hash_file, safe_path
from .maintenance import clear_book_cache


TASK_ACTIVITY = {
    Kind.CLEAR_CACHE: "Clearing cache",
    Kind.FETCH: "Fetching book details",
    Kind.DOWNLOAD: "Downloading audio",
    Kind.VERIFY: "Checking audio",
    Kind.COVER_DOWNLOAD: "Downloading cover",
    Kind.COVER_VERIFY: "Checking cover",
    Kind.BUILD: "Encoding audiobook",
    Kind.VALIDATE: "Checking audiobook",
    Kind.CHECK_EXISTING: "Checking existing download",
    Kind.PUBLISH: "Saving audiobook",
    Kind.CLEANUP: "Cleaning up",
}


def validate_source_duration(chapter: Chapter, evidence: AudioEvidence) -> str | None:
    """Compare provider estimates at sample precision; decoded frames drive output timing."""
    expected_frames = round(chapter.duration_seconds * 48000)
    difference = abs(evidence.frames - expected_frames)
    if difference <= 2 * 48000:
        return None
    message = (
        f"{chapter.title}: decoded duration {evidence.frames / 48000:.3f}s, "
        f"expected {chapter.duration_seconds:.3f}s (difference {difference / 48000:.3f}s)"
    )
    if difference >= 60 * 48000:
        raise InvalidMedia(message + "; duration difference reaches the 60s failure limit")
    return message + "; using decoded duration for audiobook timing"


@dataclass(frozen=True)
class Options:
    audio: AudioSettings = field(default_factory=AudioSettings)
    budget: BudgetSettings = field(default_factory=BudgetSettings)
    refresh_sources: bool = False
    no_cover: bool = False
    replace_backups: bool = False

    def to_dict(self) -> dict:
        return {"audio": self.audio.model_dump(mode="json"), "budget": self.budget.model_dump(mode="json")}

    @classmethod
    def from_dict(cls, value: dict) -> Options:
        return cls(
            audio=AudioSettings(**value["audio"]),
            budget=BudgetSettings(**value["budget"]),
        )


@dataclass(frozen=True)
class CompletedBackup:
    manifest_path: Path
    reused: bool = False


@dataclass(frozen=True)
class BookFailure:
    message: str
    cancelled: bool = False


@dataclass
class BookContext:
    entry: LibraryEntry
    book: Book | None = None
    remote: RemoteBook | None = None
    sources: dict[str, Asset] = field(default_factory=dict)
    cover: Asset | None = None
    candidates: dict[str, Path] = field(default_factory=dict)
    output: Path | None = None
    completed: CompletedBackup | None = None
    failure: BookFailure | None = None
    existing_manifest: Path | None = None

    @property
    def published(self) -> Path | None:
        return self.completed.manifest_path if self.completed else None

    @property
    def error(self) -> str | None:
        return self.failure.message if self.failure else None

    @property
    def cancelled(self) -> bool:
        return self.failure.cancelled if self.failure else False

    def complete(self, manifest_path: Path, *, reused: bool = False) -> None:
        self.completed = CompletedBackup(manifest_path, reused=reused)
        self.failure = None

    def fail(self, error: Exception | str) -> None:
        self.failure = BookFailure(str(error), cancelled=isinstance(error, Cancelled))


@dataclass(frozen=True)
class CandidateResult:
    path: Path
    candidate: Candidate
    remote: RemoteBook | None = None


@dataclass(frozen=True)
class CandidateRejected:
    """Saved scratch is absent, changed, or no longer matches this build."""


@dataclass(frozen=True)
class SourceResult:
    path: Path
    evidence: AudioEvidence
    cached: Asset | None
    warning: str | None = None


@dataclass(frozen=True)
class PathResult:
    path: Path


@dataclass(frozen=True)
class ExistingResult:
    path: Path
    manifest: Manifest | None


WorkerResult = RemoteBook | CandidateResult | CandidateRejected | SourceResult | PathResult | ExistingResult


@dataclass(frozen=True)
class Report:
    run_id: str
    outputs: tuple[Path, ...]
    failures: dict[str, str]
    cancelled: bool = False


@dataclass(frozen=True)
class BookProgress:
    book_id: str
    completed_steps: int = 0
    total_steps: int | None = None
    status: ProgressStatus = "queued"
    activity: str = "Waiting for metadata"
    active_steps: tuple[str, ...] = ()


@dataclass(frozen=True)
class RunningJob:
    job: Job
    lane: Lane


@dataclass
class RunSession:
    id: str
    contexts: dict[str, BookContext]
    ledger: Ledger
    resources: Resources
    pools: dict[Lane, ThreadPoolExecutor]
    active: dict[Future[WorkerResult], RunningJob] = field(default_factory=dict)
    deferred_capacity: dict[str, int] = field(default_factory=dict)
    network_stopped: str | None = None
    fatal: Exception | None = None


class BackupService:
    def __init__(
        self,
        store: Store,
        provider: SoundboothProvider,
        audio: AudioTools,
        options: Options | None = None,
        cancel: threading.Event | None = None,
        progress: Callable[[str], None] = print,
        on_progress: Callable[[tuple[BookProgress, ...]], None] | None = None,
        cache_mutation=None,
    ):
        self.store, self.provider, self.audio = store, provider, audio
        self.options = options or Options()
        self.cancel = cancel or threading.Event()
        self.progress = progress
        self.on_progress = on_progress
        self.cache_mutation = cache_mutation
        self._last_progress: tuple[BookProgress, ...] | None = None

    def _notify_progress(self, contexts: dict[str, BookContext], jobs: list[Job]):
        if self.on_progress is None:
            return
        by_book: dict[str, list[Job]] = {key: [] for key in contexts}
        for job in jobs:
            by_book[job.book_id].append(job)
        rows = []
        for book_id, context in contexts.items():
            work = by_book[book_id]
            total = task_count(context.book, {job.kind for job in work}) if context.book else None
            done = sum(job.state == "done" for job in work)
            active = tuple(sorted({job.kind.value for job in work if job.state == "running"}))
            status: ProgressStatus
            cleaned = any(job.kind == Kind.CLEANUP and job.state == "done" for job in work)
            if context.published and not cleaned and total is not None:
                done = total - 1  # The validated publication proves every stage before Cleanup is complete.
            if context.cancelled:
                status, activity = "cancelled", context.error or "Cancelled"
            elif context.error:
                status, activity = "failed", context.error
            elif context.published and cleaned:
                status, activity = (
                    ("reused", "Already downloaded and verified.")
                    if context.completed and context.completed.reused
                    else ("published", "Backup complete")
                )
                done = total or done
            elif self.cancel.is_set():
                status, activity = "cancelled", "Cancelled. Progress saved."
            else:
                status = "running" if active else "queued"
                activity = ", ".join(TASK_ACTIVITY[Kind(step)] for step in active) or (
                    "Waiting for metadata" if total is None else "Waiting"
                )
            rows.append(BookProgress(book_id, done, total, status, activity, active))
        snapshot = tuple(rows)
        if snapshot != self._last_progress:
            self.on_progress(snapshot)
            self._last_progress = snapshot

    def _prepare_run(
        self, entries: list[LibraryEntry], resume_id: str | None
    ) -> tuple[str, dict[str, BookContext], set[str]]:
        self._last_progress = None
        if not entries:
            raise ValueError("Select at least one title")
        if len({e.id for e in entries}) != len(entries):
            raise ValueError("Duplicate selected book IDs")
        contexts = {e.id: BookContext(e) for e in entries}
        completed_books: set[str] = set()
        if resume_id:
            saved = self.store.load_run(resume_id)
            if saved["status"] not in ("Active", "Resumable"):
                raise StorageFailure("Only resumable runs may be resumed")
            expected_entries = {e["id"] for e in saved["settings"]["entries"]}
            if set(contexts) != expected_entries:
                raise ValueError("Resume selection must match the saved run")
            self.options = replace(
                Options.from_dict(saved["settings"]["options"]), no_cover=self.options.no_cover
            )
            for value in saved["books"]:
                book = Book.model_validate(value)
                context = contexts[book.id]
                context.book = book
                try:
                    completed = self.store.completed_backup(resume_id, book.id)
                    if completed:
                        captured = self.store.verify_audiobook(completed)
                        if captured.book != book:
                            raise IntegrityFailure("Completed backup differs from the frozen run snapshot")
                        context.complete(completed, reused=captured.run_id != resume_id)
                        completed_books.add(book.id)
                        self.progress(f"Already published; retaining {book.title}")
                except IntegrityFailure as error:
                    context.fail(error)
            run_id = resume_id
            self.store.set_run_status(run_id, "Active")
        else:
            run_id = self.store.create_run(
                [],
                {"options": self.options.to_dict(), "entries": [e.model_dump(mode="json") for e in entries]},
            )
        return run_id, contexts, completed_books

    def run(self, entries: list[LibraryEntry], resume_id: str | None = None) -> Report:
        run_id, contexts, completed = self._prepare_run(entries, resume_id)
        self.progress(f"Run {run_id}: {len(entries)} selected title(s)")
        session = RunSession(
            id=run_id,
            contexts=contexts,
            ledger=Ledger(self.store.db_path),
            resources=Resources(self.store.root, self.options.budget),
            pools={
                "network": ThreadPoolExecutor(1, thread_name_prefix="download"),
                "verify": ThreadPoolExecutor(1, thread_name_prefix="verify"),
                "build": ThreadPoolExecutor(1, thread_name_prefix="build"),
            },
        )
        try:
            if resume_id:
                session.ledger.reset_for_resume(run_id, completed)
            for entry in entries:
                if entry.id not in completed:
                    clear = next(
                        (
                            job.id
                            for job in session.ledger.jobs(run_id)
                            if job.book_id == entry.id and job.kind == Kind.CLEAR_CACHE
                        ),
                        None,
                    )
                    if not resume_id and (self.options.refresh_sources or self.options.replace_backups):
                        clear = session.ledger.add(
                            run_id,
                            entry.id,
                            Kind.CLEAR_CACHE,
                            "replace" if self.options.replace_backups else "sources",
                        )
                    session.ledger.add(run_id, entry.id, Kind.FETCH, dependencies=(clear,) if clear else ())
                else:
                    cleanup = session.ledger.add(run_id, entry.id, Kind.CLEANUP)
                    session.ledger.state(cleanup, "pending")
            self._notify_progress(contexts, session.ledger.jobs(run_id))
            while self._advance(session):
                pass
            return self._finish_run(session)
        except BaseException:
            try:
                self.store.set_run_status(run_id, "Resumable")
            except Exception:
                self.progress("Run status could not be saved; restart to recover the resumable run.")
            raise
        finally:
            self._close_session(session)

    def _advance(self, session: RunSession) -> bool:
        if self.cancel.is_set():
            for job in session.ledger.jobs(session.id):
                if job.state == "pending":
                    session.ledger.state(job.id, "cancelled")
        self._collect_results(session)
        self._block_failed_dependencies(session)
        admitted = self._admit_ready(session)
        if session.fatal and not session.active:
            raise session.fatal
        states = session.ledger.jobs(session.id)
        self._notify_progress(session.contexts, states)
        pending = any(j.state in ("pending", "running") for j in states)
        if not session.active and not pending:
            return False
        if not session.active and not admitted:
            for job in session.ledger.ready(session.id):
                context = session.contexts[job.book_id]
                context.fail("BlockedCapacity: insufficient disk/backlog capacity; run can be resumed")
                session.ledger.state(job.id, "blocked", error=context.error)
            if not session.ledger.ready(session.id):
                # Blocked dependencies cannot become ready without an external action.
                for job in session.ledger.jobs(session.id):
                    if job.state == "pending":
                        session.ledger.state(job.id, "blocked", error="Dependency is incomplete")
                return False
        if session.active:
            wait(session.active, timeout=0.1, return_when=FIRST_COMPLETED)
            # Detect unexpected scratch growth while workers can still be cancelled.
            try:
                session.resources.status()
            except BlockedCapacity as error:
                session.fatal = error
                self.cancel.set()
        return True

    def _collect_results(self, session: RunSession) -> None:
        for future in list(session.active):
            if not future.done():
                continue
            job = session.active.pop(future).job
            session.resources.release(job.id)
            context = session.contexts[job.book_id]
            try:
                result = future.result()
                if session.fatal or (self.cancel.is_set() and job.kind == Kind.FETCH):
                    session.ledger.state(job.id, "cancelled")
                    continue
                # A worker returning normally has completed its contract. Retain
                # installable results even if cancellation arrived just afterwards.
                self._accept(
                    session.id, job, context, result, session.contexts, session.ledger, session.resources
                )
            except BlockedCapacity:
                session.deferred_capacity[job.id] = session.resources.capacity_version
                session.ledger.state(job.id, "pending")
            except StorageFailure as error:
                session.fatal = error
                self.cancel.set()
                context.fail(error)
                session.ledger.state(job.id, "failed", error=str(error))
            except (AuthenticationRequired, PersistentNetworkFailure, ProviderSchemaChanged) as error:
                # Artwork is public and independent of the authenticated provider.
                # Malformed metadata also belongs to its individual title.
                if isinstance(error, AuthenticationRequired) or (
                    isinstance(error, PersistentNetworkFailure) and job.kind != Kind.COVER_DOWNLOAD
                ):
                    session.network_stopped = str(error)
                context.fail(error)
                session.ledger.state(job.id, "failed", error=str(error))
            except (BackupError, OSError, ValueError) as error:
                context.fail(error)
                session.ledger.state(
                    job.id,
                    "cancelled" if isinstance(error, Cancelled) else "failed",
                    error=str(error),
                )
                self.progress(f"{context.entry.title}: {error}")

    def _block_failed_dependencies(self, session: RunSession) -> None:
        for failed_context in session.contexts.values():
            if failed_context.error:
                session.resources.drop_book(failed_context.entry.id)
        for job in session.ledger.jobs(session.id):
            if job.state == "pending" and session.contexts[job.book_id].error:
                session.ledger.state(job.id, "blocked", error=session.contexts[job.book_id].error)
            elif job.state == "pending" and session.network_stopped and STAGES[job.kind].lane == "network":
                session.contexts[job.book_id].fail(session.network_stopped)
                session.ledger.state(job.id, "blocked", error=session.network_stopped)

    def _admit_ready(self, session: RunSession) -> bool:
        version = session.resources.capacity_version
        session.deferred_capacity = {
            key: blocked_at for key, blocked_at in session.deferred_capacity.items() if blocked_at == version
        }
        running_lanes = {running.lane for running in session.active.values()}
        ready = session.ledger.ready(session.id)
        order = {book_id: i for i, book_id in enumerate(session.contexts)}
        # Retain output-finalization priority, then follow the submitted book order.
        # Stable sorting preserves chapter order within a book.
        ready.sort(key=lambda j: (STAGES[j.kind].scheduling_priority, order[j.book_id]))
        transfer_kinds = (Kind.FETCH, Kind.DOWNLOAD, Kind.COVER_DOWNLOAD)
        first_transfer = min(
            (
                order[j.book_id]
                for j in session.ledger.jobs(session.id)
                if j.kind in transfer_kinds
                and j.state in ("pending", "running")
                and j.id not in session.deferred_capacity
                and not session.contexts[j.book_id].error
            ),
            default=len(order),
        )
        admitted = False
        if not self.cancel.is_set():
            for job in ready:
                if job.kind in (Kind.DOWNLOAD, Kind.COVER_DOWNLOAD) and order[job.book_id] > first_transfer:
                    continue
                context = session.contexts[job.book_id]
                if context.error or job.id in session.deferred_capacity:
                    continue
                if job.kind == Kind.PUBLISH:
                    self._publish_ready(session, job, context)
                    admitted = True
                    continue
                if job.kind == Kind.CLEAR_CACHE:
                    session.ledger.state(job.id, "running")
                    self._notify_progress(session.contexts, session.ledger.jobs(session.id))
                    try:
                        with self.cache_mutation(context.entry.id) if self.cache_mutation else nullcontext():
                            count = self.store.prepare_fresh_backup(
                                context.entry, session.id, replace_backup=job.subject == "replace"
                            )
                        session.ledger.state(job.id, "done", {"cleared_items": count})
                        if count:
                            session.resources.capacity_changed()
                    except (BackupError, OSError) as error:
                        context.fail(f"Clearing cache failed: {error}")
                        session.ledger.state(job.id, "failed", error=context.error)
                    admitted = True
                    continue
                if job.kind == Kind.CLEANUP:
                    session.ledger.state(job.id, "running")
                    self._notify_progress(session.contexts, session.ledger.jobs(session.id))
                    try:
                        count = clear_book_cache(self.store.root, session.id, job.book_id)
                        count += self.store.reclaim_originals(job.book_id)
                        session.ledger.state(job.id, "done", {"temporary_files_removed": count})
                        if count:
                            session.resources.capacity_changed()
                        self.progress(f"{context.entry.title}: cleanup complete")
                    except (BackupError, OSError) as error:
                        context.fail(f"Cleanup failed: {error}")
                        session.ledger.state(job.id, "failed", error=context.error)
                    admitted = True
                    continue
                lane = "verify" if job.candidate else STAGES[job.kind].lane
                assert lane is not None
                if lane in running_lanes or (lane == "network" and session.network_stopped):
                    continue
                try:
                    cached = self._use_cached_input(session, job, context)
                except (IntegrityFailure, InvalidMedia, ValueError) as error:
                    context.fail(error)
                    session.ledger.state(job.id, "failed", error=str(error))
                    admitted = True
                    continue
                if cached:
                    admitted = True
                    continue
                if job.kind == Kind.DOWNLOAD and not session.resources.can_download():
                    continue
                work = self.store.stage(session.id, job.book_id) / f"{job.id}-{uuid.uuid4().hex}"
                reserve = 0 if job.candidate else self._scratch_bytes(job, context)
                if not session.resources.reserve(job.id, reserve, work):
                    session.deferred_capacity[job.id] = session.resources.capacity_version
                    admitted = True
                    continue
                session.ledger.state(job.id, "running")
                self.progress(
                    f"{context.entry.title}: {job.kind.value}" + (f" {job.subject}" if job.subject else "")
                )
                session.active[
                    session.pools[lane].submit(self._execute, job, context, work, session.resources)
                ] = RunningJob(job=job, lane=lane)
                running_lanes.add(lane)
                admitted = True
        return admitted

    def _publish_ready(self, session: RunSession, job: Job, context: BookContext) -> None:
        session.ledger.state(job.id, "running")
        self._notify_progress(session.contexts, session.ledger.jobs(session.id))
        try:
            assert context.output is not None
            self._publish(session.id, context)
            assert context.published is not None
            session.ledger.state(
                job.id,
                "done",
                {"manifest": str(context.published.relative_to(self.store.root))},
            )
        except BlockedCapacity:
            session.deferred_capacity[job.id] = session.resources.capacity_version
            session.ledger.state(job.id, "pending")
        except (BackupError, OSError, ValueError) as error:
            context.fail(error)
            session.ledger.state(job.id, "failed", error=str(error))
            if isinstance(error, (StorageFailure, OSError)):
                session.fatal = error
                self.cancel.set()

    def _use_cached_input(self, session: RunSession, job: Job, context: BookContext) -> bool:
        if job.kind == Kind.COVER_DOWNLOAD:
            captured = self.store.find_run_cover(session.id, job.book_id)
            if captured:
                context.cover = captured
                session.ledger.state(job.id, "done", {"cached": True})
                return True
        if job.kind == Kind.COVER_VERIFY and context.cover:
            session.ledger.state(job.id, "done")
            return True
        if job.kind == Kind.DOWNLOAD:
            chapter = self._chapter(context, job.subject)
            cached = self.store.find_run_source(session.id, job.book_id, chapter)
            if cached is None and not self._has_cache_clear(session.ledger, session.id, job.book_id):
                cached = self.store.find_source(job.book_id, chapter)
            if cached:
                context.sources[chapter.id] = cached
                self.store.capture_source(session.id, job.book_id, chapter, cached)
                if chapter.revision is None:
                    self.progress(
                        f"{context.entry.title}: reused {chapter.title}; upstream freshness unknown"
                    )
                session.ledger.state(job.id, "done", {"cached": True})
                return True
        return False

    def _finish_run(self, session: RunSession) -> Report:
        failures = {
            key: c.error or "Incomplete; resume this run"
            for key, c in session.contexts.items()
            if c.error or not c.published
        }
        complete = not failures and not self.cancel.is_set()
        self.store.set_run_status(session.id, "Published" if complete else "Resumable")
        return Report(
            session.id,
            tuple(c.published for c in session.contexts.values() if c.published),
            failures,
            self.cancel.is_set(),
        )

    def _close_session(self, session: RunSession) -> None:
        # Keep ownership until every worker/child is reaped.
        if session.active:
            self.cancel.set()
        for pool in session.pools.values():
            pool.shutdown(wait=True, cancel_futures=True)
        try:
            if self.cancel.is_set() or session.fatal:
                for job in session.ledger.jobs(session.id):
                    if job.state in ("pending", "running"):
                        session.ledger.state(job.id, "cancelled")
            self._notify_progress(session.contexts, session.ledger.jobs(session.id))
        finally:
            session.ledger.close()

    @staticmethod
    def _chapter(context: BookContext, chapter_id: str):
        assert context.book is not None
        return next(c for c in context.book.chapters if c.id == chapter_id)

    def _scratch_bytes(self, job: Job, context: BookContext) -> int:
        if job.kind == Kind.DOWNLOAD:
            # Acquire final known/unknown body capacity after headers, before any bytes.
            return min(8 * 1024**2, self.options.budget.max_asset_bytes)
        if job.kind in (Kind.COVER_DOWNLOAD, Kind.COVER_VERIFY):
            return 48 * 1024**2
        if job.kind == Kind.BUILD:
            assert context.book
            seconds = sum(a.frames or 0 for a in context.sources.values()) / 48000
            estimate = int(seconds * self.options.audio.bitrate_kbps * 1000 / 8)
            return estimate + max(estimate // 4, 64 * 1024**2)
        return 8 * 1024**2 if job.kind == Kind.FETCH else 0

    def _execute(self, job: Job, context: BookContext, work: Path, resources: Resources) -> WorkerResult:
        if self.cancel.is_set():
            raise Cancelled("Backup cancelled")
        if job.candidate:
            candidate = job.candidate
            if not candidate.path.startswith(f"staging/{job.run_id}/{job.book_id}/"):
                raise IntegrityFailure("Saved candidate is outside its run and book")
            path = safe_path(self.store.root, candidate.path)
            try:
                valid = hash_file(path) == (candidate.sha256, candidate.size)
            except (OSError, IntegrityFailure):
                valid = False
            if job.kind == Kind.BUILD:
                valid = valid and candidate.build_fingerprint == self._build_fingerprint(context)
            return CandidateResult(path, candidate) if valid else CandidateRejected()
        if job.kind == Kind.FETCH:
            if context.book:
                return self.provider.refresh(context.book, context.entry)
            return self.provider.book(context.entry.id, context.entry, no_cover=self.options.no_cover)
        assert context.book is not None
        if job.kind == Kind.CHECK_EXISTING:
            assert context.existing_manifest is not None
            try:
                manifest = verify_audiobook(context.existing_manifest, check=self.store.file_checks.check)
            except (IntegrityFailure, OSError):
                manifest = None
            return ExistingResult(context.existing_manifest, manifest)
        if job.kind == Kind.DOWNLOAD:
            assert context.remote
            remote = context.remote
            path = work / "source.mp3"

            def refresh_url():
                nonlocal remote
                assert context.book is not None
                remote = self.provider.refresh(context.book, context.entry)
                return remote.chapter_urls[job.subject]

            self.provider.client.download(
                remote.chapter_urls[job.subject],
                path,
                max_bytes=self.options.budget.max_asset_bytes,
                on_headers=lambda length: resources.admit_transfer(job.id, length),
                refresh_url=refresh_url,
            )
            return CandidateResult(path, self._candidate(path), remote)
        if job.kind == Kind.VERIFY:
            cached = context.sources.get(job.subject)
            path = self.store.asset_path(cached) if cached else context.candidates[job.subject]
            if cached and cached.frames and cached.normalization == self.audio.normalization:
                evidence = AudioEvidence(frames=cached.frames, normalization=cached.normalization)
            else:
                evidence = self.audio.inspect_source(path, cancel=self.cancel)
            chapter = self._chapter(context, job.subject)
            return SourceResult(path, evidence, cached, validate_source_duration(chapter, evidence))
        if job.kind == Kind.COVER_DOWNLOAD:
            assert context.remote and context.remote.cover_url
            path = work / "cover.download"
            self.provider.client.download(
                context.remote.cover_url,
                path,
                authenticated=False,
                expected_types=("image/jpeg", "image/png", "image/webp", "image/avif"),
                max_bytes=20 * 1024**2,
            )
            return CandidateResult(path, self._candidate(path))
        if job.kind == Kind.COVER_VERIFY:
            output = work / "cover.jpg"
            self.audio.normalize_cover(context.candidates["cover"], output, cancel=self.cancel)
            return PathResult(output)
        sources = [context.sources[c.id] for c in context.book.chapters]
        if job.kind == Kind.BUILD:
            output = work / "audiobook.m4b"
            self.audio.build(
                context.book,
                [self.store.asset_path(a) for a in sources],
                [_evidence(a) for a in sources],
                self.store.asset_path(context.cover) if context.cover else None,
                output,
                settings=self.options.audio,
                cancel=self.cancel,
            )
            return CandidateResult(output, self._candidate(output, self._build_fingerprint(context)))
        if job.kind == Kind.VALIDATE:
            assert context.output
            self.audio.validate_m4b(
                context.output,
                context.book,
                [_evidence(a).frames for a in sources],
                context.cover is not None,
                settings=self.options.audio,
                cancel=self.cancel,
            )
            return PathResult(context.output)
        raise IntegrityFailure("Unexpected worker job kind")

    def _accept(
        self,
        run_id: str,
        job: Job,
        context: BookContext,
        result: WorkerResult,
        contexts: dict[str, BookContext],
        ledger: Ledger,
        resources: Resources,
    ):
        saved_candidate = None
        if isinstance(result, CandidateRejected):
            ledger.state(job.id, "cancelled" if self.cancel.is_set() else "pending")
            return
        if job.kind == Kind.FETCH:
            assert isinstance(result, RemoteBook)
            if context.book is None and not result.book.description.strip():
                prior = PreviewCache(self.store.download_root).read(context.entry)
                previous_book = prior.book if prior else None
                if previous_book is None or not previous_book.description.strip():
                    path = self.store.manifest_path(context.entry.id)
                    if path is not None:
                        previous_book = read_manifest(path).book
                result = replace(result, book=preserve_description(result.book, previous_book))
            context.book, context.remote = result.book, result
            for synopsis_warning in result.warnings:
                self.progress(synopsis_warning)
            self.store.save_frozen_books(run_id, [c.book for c in contexts.values() if c.book])
            dependency = job.id
            if not self._has_cache_clear(ledger, run_id, job.book_id):
                current = self.store.manifest_path(job.book_id)
                if current is not None:
                    manifest = read_manifest(current)
                    if (
                        manifest.book == context.book
                        and manifest.settings == self.options.audio
                        and self.store.matches_run_captures(run_id, job.book_id, manifest)
                    ):
                        context.existing_manifest = current
                        dependency = ledger.add(
                            run_id, job.book_id, Kind.CHECK_EXISTING, dependencies=(job.id,)
                        )
            if dependency == job.id:
                for previous in ledger.jobs(run_id):
                    if previous.book_id == job.book_id and previous.kind == Kind.CHECK_EXISTING:
                        # The completed backup or tool settings can change while a run is stopped.
                        # Retire its former gate before reusing the normal source graph.
                        ledger.state(previous.id, "done", {"not_reused": True})
            verification = []
            for chapter in context.book.chapters:
                download = ledger.add(run_id, job.book_id, Kind.DOWNLOAD, chapter.id, (dependency,))
                ledger.require_dependency(download, dependency)
                verification.append(ledger.add(run_id, job.book_id, Kind.VERIFY, chapter.id, (download,)))
            if context.book.cover_required:
                cover_download = ledger.add(
                    run_id, job.book_id, Kind.COVER_DOWNLOAD, dependencies=(dependency,)
                )
                ledger.require_dependency(cover_download, dependency)
                verification.append(
                    ledger.add(run_id, job.book_id, Kind.COVER_VERIFY, dependencies=(cover_download,))
                )
            build = ledger.add(run_id, job.book_id, Kind.BUILD, dependencies=tuple(verification))
            validate = ledger.add(run_id, job.book_id, Kind.VALIDATE, dependencies=(build,))
            publish = ledger.add(run_id, job.book_id, Kind.PUBLISH, dependencies=(validate,))
            ledger.add(run_id, job.book_id, Kind.CLEANUP, dependencies=(publish,))
        elif job.kind == Kind.CHECK_EXISTING:
            assert isinstance(result, ExistingResult) and context.book
            if result.manifest is None:
                self.progress(
                    f"{context.entry.title}: finished file is unavailable or changed; creating a new backup"
                )
            else:
                for chapter, record in zip(context.book.chapters, result.manifest.sources, strict=True):
                    warning = validate_source_duration(chapter, _evidence(record))
                    if warning:
                        self.progress(f"Warning: {context.entry.title}: {warning}")
                self.store.record_backup_reuse(run_id, context.book, result.path, result.manifest)
                context.complete(result.path, reused=True)
                for pending in ledger.jobs(run_id):
                    if pending.book_id == job.book_id and pending.kind != Kind.CLEANUP:
                        ledger.state(pending.id, "done", {"reused_backup": result.manifest.build_fingerprint})
                self.progress(f"Reused verified completed backup: {context.book.title}")
        elif job.kind in (Kind.DOWNLOAD, Kind.COVER_DOWNLOAD):
            assert isinstance(result, CandidateResult)
            subject = job.subject if job.kind == Kind.DOWNLOAD else "cover"
            context.candidates[subject] = result.path
            saved_candidate = result.candidate
            if result.remote:
                context.remote = result.remote
            if job.kind == Kind.DOWNLOAD:
                resources.add_backlog(job.book_id, job.subject, result.path.stat().st_size)
        elif job.kind == Kind.VERIFY:
            assert isinstance(result, SourceResult)
            chapter = self._chapter(context, job.subject)
            asset = (
                self.store.update_evidence(result.cached, result.evidence)
                if result.cached
                else self.store.adopt(result.path, job.book_id, chapter, "source", result.evidence, run_id)
            )
            context.sources[job.subject] = asset
            if result.warning:
                self.progress(f"Warning: {context.entry.title}: {result.warning}")
            resources.remove_backlog(job.book_id, job.subject)
        elif job.kind == Kind.COVER_VERIFY:
            assert isinstance(result, PathResult)
            context.cover = self.store.adopt(result.path, job.book_id, None, "cover", None, run_id)
        elif job.kind == Kind.BUILD:
            assert isinstance(result, CandidateResult)
            context.output = result.path
            saved_candidate = result.candidate
        ledger.state(job.id, "done", candidate=saved_candidate)

    def _candidate(self, path: Path, build_key: str | None = None) -> Candidate:
        """Called only by workers; the coordinator records immutable evidence."""
        sha, size = hash_file(path)
        return Candidate(
            path=path.relative_to(self.store.root).as_posix(),
            sha256=sha,
            size=size,
            build_fingerprint=build_key,
        )

    def _build_fingerprint(self, context: BookContext) -> str:
        assert context.book is not None
        return build_fingerprint(
            context.book,
            [context.sources[c.id] for c in context.book.chapters],
            context.cover,
            self.options.audio,
            self.audio.normalization,
        )

    @staticmethod
    def _has_cache_clear(ledger: Ledger, run_id: str, book_id: str) -> bool:
        return any(job.kind == Kind.CLEAR_CACHE and job.book_id == book_id for job in ledger.jobs(run_id))

    def _publish(self, run_id: str, context: BookContext):
        assert context.book and context.output
        published = self.store.publish(
            context.book,
            [context.sources[c.id] for c in context.book.chapters],
            context.cover,
            context.output,
            self.options.audio,
            run_id,
            self.audio.normalization,
            tool_versions=self.audio.tool_versions,
        )
        context.complete(published)
        self.progress(f"Published {context.entry.title}: {published.parent}")


def _evidence(asset: Asset) -> AudioEvidence:
    if asset.frames is None or asset.normalization is None:
        raise IntegrityFailure("Source is missing normalized decoding evidence")
    return AudioEvidence(frames=asset.frames, normalization=asset.normalization)


def verify_completed_audiobook(
    path: Path, audio: AudioTools, cancel: threading.Event | None = None, *, audiobook: Path | None = None
) -> Manifest:
    """Deep-check the finished audiobook against its captured, previously validated timeline."""
    path = path / "manifest.json" if path.is_dir() else path
    manifest = verify_audiobook(path)
    target = audiobook if audiobook is not None else resolve_audio(path, manifest)
    if audiobook is not None:
        check_file(target, manifest.audio)
    audio.validate_m4b(
        target,
        manifest.book,
        [_evidence(record).frames for record in manifest.sources],
        manifest.cover is not None,
        settings=manifest.settings,
        cancel=cancel,
    )
    return manifest


def verify_backup(path: Path, audio: AudioTools, cancel: threading.Event | None = None) -> Manifest:
    path = path / "manifest.json" if path.is_dir() else path
    manifest = verify_files(path)
    book = manifest.book
    sources = manifest.sources
    for asset in sources:
        evidence = audio.inspect_source(resolve_record(path, manifest, asset), cancel=cancel)
        if asset.normalization == evidence.normalization and asset.frames != evidence.frames:
            raise IntegrityFailure("Source measurements disagree with saved evidence")
    # Validate the captured output against its captured timeline, not a newer decoder's derived timeline.
    audio.validate_m4b(
        resolve_audio(path, manifest),
        book,
        [_evidence(a).frames for a in sources],
        manifest.cover is not None,
        settings=manifest.settings,
        cancel=cancel,
    )
    return manifest


def _copy_checked(
    source: Path, target: Path, record: Asset, resources: Resources, cancel: threading.Event | None
) -> None:
    """Copy external input under a disk reservation and check the bytes actually imported."""
    key = uuid.uuid4().hex
    if not resources.reserve(key, record.size, target.parent):
        raise BlockedCapacity("Insufficient disk capacity to import a source asset")
    digest = hashlib.sha256()
    total = 0
    try:
        with source.open("rb") as incoming, target.open("xb") as outgoing:
            while block := incoming.read(256 * 1024):
                if cancel is not None and cancel.is_set():
                    raise Cancelled("Offline build cancelled")
                total += len(block)
                if total > record.size:
                    raise IntegrityFailure("Export asset changed while being imported")
                digest.update(block)
                outgoing.write(block)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        if total != record.size or digest.hexdigest() != record.sha256:
            raise IntegrityFailure("Export asset changed while being imported")
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    finally:
        resources.release(key)


def _build_with_monitor(
    audio: AudioTools,
    book: Book,
    sources: list[Asset],
    cover: Asset | None,
    output: Path,
    options: Options,
    resources: Resources,
    store: Store,
) -> None:
    """Bound synchronous/offline builds with the same polling policy as the online pipeline."""
    stop = threading.Event()
    with ThreadPoolExecutor(1, thread_name_prefix="offline-build") as worker:
        future = worker.submit(
            audio.build,
            book,
            [store.asset_path(a) for a in sources],
            [_evidence(a) for a in sources],
            store.asset_path(cover) if cover else None,
            output,
            options.audio,
            cancel=stop,
        )
        failure = None
        try:
            while not future.done():
                if audio.cancel is not None and audio.cancel.is_set():
                    stop.set()
                try:
                    resources.status()
                except BlockedCapacity as error:
                    failure = error
                    stop.set()
                wait([future], timeout=0.1)
            if failure:
                raise failure
            future.result()
            resources.status()
        finally:
            stop.set()


def rebuild(
    store: Store,
    path: Path,
    audio: AudioTools,
    options: Options | None = None,
    progress: Callable[[str], None] = print,
    resume_id: str | None = None,
) -> Path:
    """Verify/import offline inputs under resource limits and publish the completed backup."""
    options = options or Options(audio=audio.settings)
    if resume_id:
        saved = store.load_run(resume_id)
        if saved["status"] not in ("Active", "Resumable") or saved["settings"].get("mode") != "offline":
            raise StorageFailure("This run is not a resumable offline build")
        frozen = Book.model_validate(saved["books"][0])
        completed = store.completed_backup(resume_id, frozen.id)
        if completed:
            captured = store.verify_audiobook(completed)
            if captured.book != frozen:
                raise IntegrityFailure("Completed build differs from its frozen snapshot")
            store.set_run_status(resume_id, "Published")
            progress(f"Recovered completed offline build: {completed.parent}")
            return completed
        options = Options.from_dict(saved["settings"]["options"])
    path = path / "manifest.json" if path.is_dir() else path
    manifest = verify_backup(path, audio)
    book = manifest.book
    if resume_id:
        if (
            saved["books"] != [book.model_dump(mode="json")]
            or saved["settings"]["import_fingerprint"] != manifest.build_fingerprint
        ):
            raise IntegrityFailure("Offline inputs differ from the frozen import snapshot")
        run = resume_id
        store.set_run_status(run, "Active")
    else:
        run = store.create_run(
            [book],
            {
                "options": options.to_dict(),
                "entries": [],
                "mode": "offline",
                "source_manifest": str(path.absolute()),
                "import_fingerprint": manifest.build_fingerprint,
            },
        )
    resources = Resources(store.root, options.budget)
    sources: list[Asset] = []
    try:
        for chapter, record in zip(book.chapters, manifest.sources, strict=True):
            if record.size > options.budget.max_asset_bytes:
                raise BlockedCapacity("An imported source exceeds the configured asset-size limit")
            cached = store.find_run_source(run, book.id, chapter)
            if cached is None:
                cached = store.find_source(book.id, chapter)
            if cached is not None and cached.sha256 == record.sha256:
                if cached.normalization != audio.normalization:
                    cached = store.update_evidence(cached, audio.inspect_source(store.asset_path(cached)))
                store.capture_source(run, book.id, chapter, cached)
                sources.append(cached)
                continue
            directory = store.stage(run, book.id) / uuid.uuid4().hex
            target = directory / "source.mp3"
            _copy_checked(resolve_record(path, manifest, record), target, record, resources, audio.cancel)
            evidence = (
                _evidence(record)
                if record.normalization == audio.normalization
                else audio.inspect_source(target)
            )
            sources.append(store.adopt(target, book.id, chapter, "source", evidence, run))
        for chapter, asset in zip(book.chapters, sources, strict=True):
            warning = validate_source_duration(chapter, _evidence(asset))
            if warning:
                progress(f"Warning: {book.title}: {warning}")
        cover = store.find_run_cover(run, book.id)
        if manifest.cover and cover is None:
            directory = store.stage(run, book.id) / uuid.uuid4().hex
            target = directory / "cover.jpg"
            _copy_checked(
                resolve_record(path, manifest, manifest.cover),
                target,
                manifest.cover,
                resources,
                audio.cancel,
            )
            cover = store.adopt(target, book.id, None, "cover", None, run)
        build_dir = store.stage(run, book.id) / uuid.uuid4().hex
        output = build_dir / "audiobook.m4b"
        estimate = int(
            sum(_evidence(a).frames for a in sources) / 48000 * options.audio.bitrate_kbps * 1000 / 8
        )
        needed = estimate + max(estimate // 4, 64 * 1024**2)
        if not resources.reserve("build", needed, build_dir):
            raise BlockedCapacity("Insufficient disk capacity for the offline M4B build")
        try:
            _build_with_monitor(audio, book, sources, cover, output, options, resources, store)
            audio.validate_m4b(
                output, book, [_evidence(a).frames for a in sources], cover is not None, options.audio
            )
            result = store.publish(
                book,
                sources,
                cover,
                output,
                options.audio,
                run,
                audio.normalization,
                tool_versions=audio.tool_versions,
            )
        finally:
            resources.release("build")
        store.set_run_status(run, "Published")
        progress(f"Published rebuilt audiobook: {result.parent}")
        return result
    except BaseException:
        store.set_run_status(run, "Resumable")
        raise
