"""Reconcile saved files and unfinished work for the library view."""

from dataclasses import dataclass
from pathlib import Path

from .errors import BackupError
from .jobs import Ledger
from .models import Book, LibraryEntry
from .service import BookProgress
from .stages import Kind, ProgressStatus, task_count
from .storage import Store
from .manifests import read_manifest


@dataclass(frozen=True)
class LocalBackup:
    entry: LibraryEntry
    manifest: Path | None = None
    audiobook: Path | None = None
    run_id: str | None = None
    completed_steps: int = 0
    total_steps: int | None = None
    status: ProgressStatus = "unfinished"
    message: str = "Unfinished backup"
    offline: bool = False
    duration_seconds: float | None = None
    size_bytes: int | None = None

    @property
    def progress(self) -> BookProgress:
        return BookProgress(
            book_id=self.entry.id,
            completed_steps=self.completed_steps,
            total_steps=self.total_steps,
            status=self.status,
            activity=self.message,
        )


def read_inventory(store: Store) -> tuple[LocalBackup, ...]:
    """The caller owns the root; only the latest selected run drives recovery actions."""
    latest: dict[str, tuple[dict, LibraryEntry]] = {}
    for run in reversed(store.list_runs()):
        entries = {value["id"]: LibraryEntry(**value) for value in run["settings"].get("entries", [])}
        for value in run["books"]:
            frozen_book = Book.model_validate(value)
            entries.setdefault(
                frozen_book.id,
                LibraryEntry(
                    id=frozen_book.id,
                    title=frozen_book.title,
                    author=frozen_book.author,
                    series=frozen_book.series,
                    season=frozen_book.season,
                    ordinal=frozen_book.ordinal,
                ),
            )
        for entry in entries.values():
            latest.setdefault(entry.id, (run, entry))
    book_ids = set(latest)
    book_ids.update(path.name for path in (store.root / "books").iterdir() if path.is_dir())
    results: list[LocalBackup] = []
    with Ledger(store.db_path) as ledger:
        for book_id in sorted(book_ids):
            manifest_path = None
            audiobook = None
            book: Book | None = None
            inventory_error = None
            try:
                manifest_path = store.current_manifest_path(book_id)
                if manifest_path:
                    manifest = read_manifest(manifest_path)
                    book = manifest.book
                    audiobook = store.visible_audiobook(manifest_path, verify=False)
            except (BackupError, OSError, ValueError, KeyError) as exc:
                inventory_error = str(exc)
            duration = sum(chapter.duration_seconds for chapter in book.chapters) if book else None
            try:
                size = audiobook.stat().st_size if audiobook else None
            except OSError:
                size = None
            saved = latest.get(book_id)
            if saved:
                entry = saved[1]
            elif book:
                entry = LibraryEntry(
                    id=book_id,
                    title=book.title,
                    author=book.author,
                    series=book.series,
                    season=book.season,
                    ordinal=book.ordinal,
                )
            else:
                continue
            run_id, error = None, None
            completed, total = 0, None
            if saved:
                run = saved[0]
                jobs = [job for job in ledger.jobs(run["id"]) if job.book_id == book_id]
                completed = sum(job.state == "done" for job in jobs)
                frozen = next(
                    (Book.model_validate(value) for value in run["books"] if value["id"] == book_id), None
                )
                if frozen:
                    total = task_count(frozen, {job.kind for job in jobs})
                if run["status"] in ("Active", "Resumable"):
                    try:
                        finished = (
                            store.completed_generation(run["id"], book_id, verify=False)
                            if not inventory_error
                            else None
                        )
                    except (BackupError, OSError, ValueError, KeyError) as exc:
                        inventory_error = str(exc)
                        finished = None
                    cleanup_pending = any(job.kind == Kind.CLEANUP and job.state != "done" for job in jobs)
                    if finished is None or cleanup_pending:
                        run_id = run["id"]
                        if finished and cleanup_pending and total is not None:
                            completed = total - 1
                        error = next(
                            (job.error for job in jobs if job.state in ("failed", "blocked") and job.error),
                            None,
                        )
            if inventory_error:
                results.append(
                    LocalBackup(
                        entry=entry,
                        manifest=manifest_path,
                        run_id=run_id,
                        status="failed",
                        message=inventory_error,
                        duration_seconds=duration,
                    )
                )
            elif run_id:
                results.append(
                    LocalBackup(
                        entry=entry,
                        manifest=manifest_path,
                        audiobook=audiobook,
                        run_id=run_id,
                        completed_steps=completed,
                        total_steps=total,
                        status="failed" if error else "unfinished",
                        message=error or "Unfinished backup; continue to finish",
                        offline=run["settings"].get("mode") == "offline",
                        duration_seconds=duration,
                        size_bytes=size,
                    )
                )
            elif manifest_path and book:
                if audiobook is None:
                    continue
                total = task_count(book, set())
                results.append(
                    LocalBackup(
                        entry=entry,
                        manifest=manifest_path,
                        audiobook=audiobook,
                        completed_steps=total,
                        total_steps=total,
                        status="downloaded",
                        message=f"Downloaded: {audiobook.name}",
                        duration_seconds=duration,
                        size_bytes=size,
                    )
                )
    return tuple(results)
