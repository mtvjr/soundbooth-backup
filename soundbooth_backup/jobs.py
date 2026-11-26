"""A concrete persistent dependency ledger and bounded local resource accounting."""

from __future__ import annotations
from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import sqlite3
import stat
import threading
from typing import Annotated, Any

from pydantic import Field

from .errors import BlockedCapacity, IntegrityFailure
from .checkpoints import Candidate
from .models import DomainValue, PositiveInt, fingerprint
from .stages import JobState, Kind


@dataclass(frozen=True)
class Job:
    id: str
    run_id: str
    book_id: str
    kind: Kind
    subject: str
    state: JobState
    dependencies: tuple[str, ...]
    result: dict[str, Any] | None = None
    error: str | None = None
    candidate: Candidate | None = None


class Ledger:
    """Coordinator-thread only. Workers receive values, never this connection."""

    def __init__(self, path: Path):
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=FULL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("""CREATE TABLE IF NOT EXISTS work_jobs (
          id TEXT PRIMARY KEY, run_id TEXT NOT NULL, book_id TEXT NOT NULL,
          kind TEXT NOT NULL, subject TEXT NOT NULL, state TEXT NOT NULL,
          dependencies TEXT NOT NULL, result TEXT, error TEXT,
          attempts INTEGER NOT NULL DEFAULT 0, ordinal INTEGER NOT NULL)""")
        self.connection.commit()

    def close(self):
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    def require_dependency(self, key: str, dependency: str):
        """Gate pending jobs from an older resumable graph behind a new check."""
        with self.connection:
            row = self.connection.execute(
                "SELECT dependencies,state FROM work_jobs WHERE id=?", (key,)
            ).fetchone()
            if row is None:
                raise IntegrityFailure("Unknown job dependency target")
            dependencies = json.loads(row["dependencies"])
            if row["state"] != "pending":
                raise IntegrityFailure("Cannot change dependencies of admitted work")
            if dependency not in dependencies:
                self.connection.execute(
                    "UPDATE work_jobs SET dependencies=? WHERE id=?",
                    (json.dumps([*dependencies, dependency]), key),
                )

    @staticmethod
    def key(run_id: str, book_id: str, kind: Kind, subject: str = "") -> str:
        return fingerprint((run_id, book_id, kind.value, subject))[:32]

    def add(
        self, run_id: str, book_id: str, kind: Kind, subject: str = "", dependencies: tuple[str, ...] = ()
    ) -> str:
        key = self.key(run_id, book_id, kind, subject)
        with self.connection:
            self.connection.execute(
                """INSERT OR IGNORE INTO work_jobs
                (id,run_id,book_id,kind,subject,state,dependencies,ordinal)
                VALUES (?,?,?,?,?,'pending',?,(SELECT COALESCE(MAX(ordinal),0)+1 FROM work_jobs))""",
                (key, run_id, book_id, kind.value, subject, json.dumps(dependencies)),
            )
        return key

    def jobs(self, run_id: str) -> list[Job]:
        rows = self.connection.execute(
            """SELECT id,run_id,book_id,kind,subject,state,
             dependencies,result,error FROM work_jobs WHERE run_id=? ORDER BY ordinal""",
            (run_id,),
        ).fetchall()
        result = []
        for row in rows:
            dependencies = json.loads(row["dependencies"])
            evidence = json.loads(row["result"]) if row["result"] else None
            if (
                not isinstance(dependencies, list)
                or any(not isinstance(key, str) for key in dependencies)
                or (evidence is not None and not isinstance(evidence, dict))
            ):
                raise IntegrityFailure("Malformed persistent job evidence")
            try:
                candidate_data = evidence.pop("candidate", None) if evidence else None
                candidate = Candidate.model_validate(candidate_data) if candidate_data is not None else None
            except ValueError:
                raise IntegrityFailure("Malformed persistent candidate evidence") from None
            result.append(
                Job(
                    id=row["id"],
                    run_id=row["run_id"],
                    book_id=row["book_id"],
                    kind=Kind(row["kind"]),
                    subject=row["subject"],
                    state=row["state"],
                    dependencies=tuple(dependencies),
                    result=evidence or None,
                    error=row["error"],
                    candidate=candidate,
                )
            )
        return result

    def state(
        self,
        key: str,
        state: JobState,
        result: dict | None = None,
        error: str | None = None,
        *,
        candidate: Candidate | None = None,
    ):
        if state not in {"pending", "running", "done", "failed", "blocked", "cancelled"}:
            raise ValueError("Invalid job state")
        if candidate is not None:
            result = {**(result or {}), "candidate": candidate.model_dump(mode="json")}
        with self.connection:
            self.connection.execute(
                """UPDATE work_jobs SET state=?,result=?,error=?,
                attempts=attempts+? WHERE id=?""",
                (
                    state,
                    json.dumps(result) if result is not None else None,
                    error,
                    int(state == "running"),
                    key,
                ),
            )

    def reset_for_resume(self, run_id: str, completed_books: set[str] | None = None):
        # Rehydrate transient locations and re-evaluate all evidence from disk.
        # Original assets remain in the store; no source is trusted because SQL says done.
        completed = completed_books or set()
        with self.connection:
            for job in self.jobs(run_id):
                if job.kind == Kind.CLEAR_CACHE and job.state == "done":
                    continue  # A completed destructive preflight must never run again during recovery.
                if job.book_id not in completed:
                    candidate = (
                        {"candidate": job.candidate.model_dump(mode="json")} if job.candidate else None
                    )
                    self.connection.execute(
                        "UPDATE work_jobs SET state='pending',result=?,error=NULL WHERE id=?",
                        (json.dumps(candidate) if candidate is not None else None, job.id),
                    )
                else:
                    self.connection.execute("UPDATE work_jobs SET state='done' WHERE id=?", (job.id,))

    def ready(self, run_id: str) -> list[Job]:
        jobs = self.jobs(run_id)
        done = {j.id for j in jobs if j.state == "done"}
        return [j for j in jobs if j.state == "pending" and set(j.dependencies) <= done]


class BudgetSettings(DomainValue):
    safety_bytes: Annotated[int, Field(ge=0)] = 1024**3
    max_asset_bytes: PositiveInt = 2 * 1024**3
    backlog_bytes: PositiveInt = 512 * 1024**2
    backlog_count: PositiveInt = 4


@dataclass
class Reservation:
    maximum: int
    directory: Path

    @property
    def remaining(self) -> int:
        actual = 0
        seen = set()
        for path in self.directory.rglob("*"):
            try:
                value = path.stat(follow_symlinks=False)
            except FileNotFoundError:
                # FFmpeg installs and removes sibling scratch files while being monitored.
                continue
            key = (value.st_dev, value.st_ino)
            if stat.S_ISREG(value.st_mode) and key not in seen:
                actual += value.st_size
                seen.add(key)
        if actual > self.maximum:
            raise BlockedCapacity("A worker exceeded its reserved scratch-space limit")
        return max(0, self.maximum - actual)


class Resources:
    def __init__(self, root: Path, settings: BudgetSettings, disk_usage=shutil.disk_usage):
        self.root, self.settings, self.disk_usage = root, settings, disk_usage
        self.reservations: dict[str, Reservation] = {}
        self._backlog: dict[str, int] = {}
        self._lock = threading.RLock()
        self._capacity_version = 0

    @property
    def capacity_version(self) -> int:
        with self._lock:
            return self._capacity_version

    def capacity_changed(self):
        """Notify the scheduler after deleting working files outside reservations."""
        with self._lock:
            self._capacity_version += 1

    @property
    def backlog(self) -> dict[str, int]:
        with self._lock:
            return dict(self._backlog)

    def add_backlog(self, book_id: str, chapter_id: str, size: int):
        with self._lock:
            self._backlog[f"{book_id}:{chapter_id}"] = size

    def remove_backlog(self, book_id: str, chapter_id: str):
        with self._lock:
            if self._backlog.pop(f"{book_id}:{chapter_id}", None) is not None:
                self._capacity_version += 1

    def drop_book(self, book_id: str):
        # Failed work remains on disk/resumable, but no longer starves the live verification queue.
        with self._lock:
            before = len(self._backlog)
            self._backlog = {
                key: size for key, size in self._backlog.items() if not key.startswith(book_id + ":")
            }
            if len(self._backlog) < before:
                self._capacity_version += 1

    def admit_body(self, length: int | None):
        with self._lock:
            sizes = tuple(self._backlog.values())
            expected = length if length is not None else self.settings.max_asset_bytes
            if sizes and (
                len(sizes) >= self.settings.backlog_count
                or sum(sizes) + expected > self.settings.backlog_bytes
            ):
                raise BlockedCapacity("Verification backlog has no capacity for this transfer")

    def can_download(self) -> bool:
        sizes = tuple(self.backlog.values())
        return len(sizes) < self.settings.backlog_count and sum(sizes) < self.settings.backlog_bytes

    def reserve(self, key: str, maximum: int, directory: Path) -> bool:
        with self._lock:
            if key in self.reservations:
                raise IntegrityFailure("Duplicate worker reservation")
            remaining = sum(r.remaining for r in self.reservations.values())
            available = self.disk_usage(self.root).free - self.settings.safety_bytes - remaining
            if maximum > available:
                return False
            directory.mkdir(parents=True, exist_ok=True)
            self.reservations[key] = Reservation(maximum, directory)
            return True

    def admit_transfer(self, key: str, length: int | None):
        """Reserve known bytes after headers, before body; never wait in the network worker."""
        with self._lock:
            self.admit_body(length)
            requested = self.settings.max_asset_bytes if length is None else length
            if requested > self.settings.max_asset_bytes:
                raise BlockedCapacity("Transfer exceeds the hard source-asset limit")
            reservation = self.reservations[key]
            actual = reservation.maximum - reservation.remaining
            others = sum(r.remaining for k, r in self.reservations.items() if k != key)
            available = self.disk_usage(self.root).free - self.settings.safety_bytes - others
            if max(0, requested - actual) > available:
                raise BlockedCapacity("Insufficient disk capacity for the declared transfer size")
            reservation.maximum = requested

    def release(self, key: str):
        with self._lock:
            reservation = self.reservations.pop(key, None)
            if reservation is not None:
                try:
                    freed = reservation.remaining > 0
                except BlockedCapacity:
                    freed = False  # Releasing ownership must never mask the worker's failure.
                if freed:
                    self._capacity_version += 1

    def status(self) -> dict[str, int]:
        with self._lock:
            free = self.disk_usage(self.root).free
            remaining = sum(r.remaining for r in self.reservations.values())
            if free < self.settings.safety_bytes + remaining:
                raise BlockedCapacity("Disk capacity changed below the admitted worker reservations")
            return {
                "free_bytes": free,
                "safety_bytes": self.settings.safety_bytes,
                "reserved_remaining_bytes": remaining,
                "unverified_bytes": sum(self._backlog.values()),
            }
