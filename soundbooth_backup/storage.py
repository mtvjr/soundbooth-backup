"""Owned storage transactions, publication, recovery, and retention."""

from __future__ import annotations
from contextlib import contextmanager
from collections.abc import Iterator
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
import unicodedata
import uuid

from pathvalidate import sanitize_filename
from .platform import hide_directory, lock_fd, open_writer_lock
from .errors import BackupError, IntegrityFailure, OwnershipError, StorageFailure
from .models import Asset, AudioEvidence, AudioSettings, Book, LibraryEntry, identifier
from .checkpoints import DeletionIntent, DownloadRecord, FileEvidence, SplitIntent
from .previews import MAX_COVER_BYTES, Preview, PreviewCache
from .maintenance import clear_working_directory
from .layout import BackupLayout
from .records import AudioRecord, Manifest, build_fingerprint, check_contents
from .stages import Kind, RunStatus
from .jobs import Ledger
from .filesystem import (
    FileChecks,
    sync_file,
    sync_directory,
    ensure_directory,
    safe_path,
    hash_file,
    write_bytes,
    write_json,
    remove_file,
    copy_file,
    install_without_replacement,
)
from .manifests import read_manifest, verify_files, verify_audiobook, managed_root, resolve_record


class Store:
    def __init__(self, root: Path, fault_hook=None):
        self.layout = BackupLayout(root)
        self.download_root = self.layout.download_root
        self.root = self.layout.storage_root
        self.file_checks = FileChecks()
        self.db_path = self.root / "state.sqlite3"
        self._connection: sqlite3.Connection | None = None
        self._owned = False
        self._exclusive = False
        self.fault_hook = fault_hook or (lambda stage: None)
        self.warnings: list[str] = []

    @classmethod
    def from_storage(cls, storage_root: Path):
        return cls(BackupLayout.from_storage(storage_root).download_root)

    def verify(self, path: Path) -> Manifest:
        self._require(False)
        return verify_files(path, check=self.file_checks.check)

    def verify_audiobook(self, path: Path) -> Manifest:
        self._require(False)
        return verify_audiobook(path, check=self.file_checks.check)

    @property
    def visible_copy_directory(self) -> Path:
        return self.root / "staging" / "visible-copy"

    @property
    def db(self) -> sqlite3.Connection:
        """The writable connection exists only during exclusive root ownership."""
        self._require()
        if self._connection is None:
            raise OwnershipError("Storage database is not initialized")
        return self._connection

    @contextmanager
    def _read_database(self) -> Iterator[sqlite3.Connection]:
        self._require(False)
        if self._connection is not None:
            yield self._connection
            return
        connection = sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def lock(self, exclusive=True):
        if self._owned:
            raise OwnershipError("Root ownership is already held by this Store")
        self.file_checks.clear()
        safe_path(self.root.parent, self.root.name)
        if exclusive:
            ensure_directory(self.root)
        if not self.root.is_dir():
            raise OwnershipError("Backup root does not exist")
        lock_path = safe_path(self.root, ".lock")
        flags = os.O_RDWR | os.O_CREAT if exclusive else os.O_RDONLY
        fd = os.open(lock_path, flags, 0o600)
        try:
            try:
                lock_fd(fd, exclusive=exclusive)
            except BlockingIOError as exc:
                raise OwnershipError("Backup root is in use by another operation") from exc
            self._owned, self._exclusive = True, exclusive
            if exclusive:
                hide_directory(self.root)
                self.initialize()
            yield self
        finally:
            if self._connection is not None:
                self._connection.close()
                self._connection = None
            self._owned = self._exclusive = False
            self.file_checks.clear()
            os.close(fd)

    def _require(self, write=True):
        if not self._owned or (write and not self._exclusive):
            raise OwnershipError("Operation requires root ownership")

    def initialize(self):
        self._require()
        if self._connection is not None:
            return
        self._check_orphan_writers()
        prior_store = (self.root / ".initialized").exists() or any(
            any((self.root / name).iterdir()) if (self.root / name).is_dir() else False
            for name in ("books", "objects", "staging", "adoptions", "publications")
        )
        for name in (
            "books",
            "objects",
            "staging",
            "adoptions",
            "publications",
            "quarantine",
            "splits",
            "deletions",
        ):
            ensure_directory(safe_path(self.root, name))
        existed = self.db_path.exists()
        for suffix in ("", "-wal", "-shm"):
            safe_path(self.root, "state.sqlite3" + suffix)
        try:
            self._connection = sqlite3.connect(self.db_path)
            self._connection.row_factory = sqlite3.Row
            if self.db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("Database integrity check failed")
        except sqlite3.DatabaseError:
            if self._connection is not None:
                self._connection.close()
                self._connection = None
            for suffix in ("", "-wal", "-shm"):
                file = Path(str(self.db_path) + suffix)
                if file.exists():
                    os.rename(file, self.root / "quarantine" / (uuid.uuid4().hex + file.name))
            self._connection = sqlite3.connect(self.db_path)
            self._connection.row_factory = sqlite3.Row
            existed = False
            self.warnings.append("Corrupt database quarantined; inventory reconstructed")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS storage_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, status TEXT NOT NULL, snapshot TEXT NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS assets(sha TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS associations(book TEXT, source_key TEXT, sha TEXT, value TEXT NOT NULL, PRIMARY KEY(book,source_key));
            CREATE TABLE IF NOT EXISTS pins(run TEXT, sha TEXT, PRIMARY KEY(run,sha));
            CREATE TABLE IF NOT EXISTS run_covers(run TEXT, book TEXT, value TEXT NOT NULL, PRIMARY KEY(run,book));
            CREATE TABLE IF NOT EXISTS run_sources(run TEXT, book TEXT, source_key TEXT, value TEXT NOT NULL, PRIMARY KEY(run,book,source_key));
            CREATE TABLE IF NOT EXISTS generations(book TEXT, id TEXT, manifest TEXT NOT NULL, PRIMARY KEY(book,id));
            CREATE TABLE IF NOT EXISTS publication_intents(id TEXT PRIMARY KEY, value TEXT NOT NULL, status TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS run_generations(run TEXT, book TEXT, generation TEXT NOT NULL, PRIMARY KEY(run,book));
        """)
        version = self.db.execute("SELECT value FROM storage_meta WHERE key='schema'").fetchone()
        if version and version[0] != "3":
            raise StorageFailure("Unsupported storage database schema")
        # Older executables must not run cleanup without understanding reused
        # generation references, which can retain an otherwise old generation.
        self.db.execute("INSERT OR REPLACE INTO storage_meta VALUES('schema','3')")
        if (not existed or version is None) and prior_store:
            self.db.execute(
                "INSERT OR REPLACE INTO storage_meta VALUES('cleanup_disabled','lost run ledger')"
            )
            self.warnings.append("Database reconstructed; cleanup disabled because pending pins may be lost")
        self.db.commit()
        if not (self.root / ".initialized").exists():
            write_bytes(self.root / ".initialized", b"1\n")
        self.reconcile()

    def _check_orphan_writers(self):
        for path in (self.root / "staging").glob("**/.audio-writer.lock"):
            safe_path(self.root, path.relative_to(self.root).as_posix())
            try:
                fd = open_writer_lock(path)
            except BlockingIOError as exc:
                raise OwnershipError(
                    "An orphan audio writer is still active; root mutation is blocked"
                ) from exc
            else:
                os.close(fd)

    def create_run(self, books: list[Book], settings: dict, *, run_id: str | None = None) -> str:
        self._require()
        run = identifier(run_id) if run_id is not None else uuid.uuid4().hex
        snapshot = {"books": [b.model_dump(mode="json") for b in books], "settings": settings}
        with self.db:
            self.db.execute(
                "INSERT INTO runs VALUES(?,?,?,?)", (run, "Active", json.dumps(snapshot), time.time())
            )
        self.save_frozen_books(run, books)
        return run

    def split_run(self, run_id: str, selected_ids: set[str]) -> str:
        """Separate checked work from a frozen batch without losing either side's captures."""
        self._require()
        saved = self.load_run(run_id)
        if saved["status"] not in ("Active", "Resumable"):
            raise StorageFailure("Only unfinished runs can be continued")
        entries = saved["settings"].get("entries", saved["books"])
        all_ids = {entry["id"] for entry in entries}
        if not selected_ids or not selected_ids <= all_ids:
            raise ValueError("Checked books do not belong to the saved backup")
        if selected_ids == all_ids:
            return run_id
        intent = SplitIntent(
            run=run_id, selected=tuple(sorted(selected_ids)), children=(uuid.uuid4().hex, uuid.uuid4().hex)
        )
        write_json(self.root / "splits" / (run_id + ".json"), intent.model_dump(mode="json"))
        self.fault_hook("split_prepared")
        return self._finish_split(intent)

    def _finish_split(self, intent: SplitIntent) -> str:
        run_id = intent.run
        saved = self.load_run(run_id)
        entries = saved["settings"].get("entries", saved["books"])
        all_ids = {entry["id"] for entry in entries}
        selected_ids = set(intent.selected)
        if not selected_ids or not selected_ids < all_ids or len(intent.children) != 2:
            raise IntegrityFailure("Invalid split recovery plan")
        children = []
        for child_id, book_ids in zip(intent.children, (selected_ids, all_ids - selected_ids), strict=True):
            settings = dict(saved["settings"])
            settings["entries"] = [entry for entry in entries if entry["id"] in book_ids]
            books = [Book.model_validate(value) for value in saved["books"] if value["id"] in book_ids]
            child = identifier(child_id)
            if self.db.execute("SELECT 1 FROM runs WHERE id=?", (child,)).fetchone() is None:
                self.create_run(books, settings, run_id=child)
            children.append(child)
            self.fault_hook("split_child_created")
            with self.db:
                for book_id in book_ids:
                    for table, columns in (
                        ("run_sources", "book,source_key,value"),
                        ("run_covers", "book,value"),
                    ):
                        self.db.execute(
                            f"INSERT OR IGNORE INTO {table}(run,{columns}) SELECT ?,{columns} FROM {table} WHERE run=? AND book=?",
                            (child, run_id, book_id),
                        )
                        for row in self.db.execute(
                            f"SELECT value FROM {table} WHERE run=? AND book=?", (child, book_id)
                        ):
                            self.db.execute(
                                "INSERT OR IGNORE INTO pins VALUES(?,?)",
                                (child, json.loads(row["value"])["sha256"]),
                            )
                    clear = (
                        self.db.execute(
                            "SELECT subject,state,result,error FROM work_jobs WHERE run_id=? AND book_id=? AND kind=?",
                            (run_id, book_id, Kind.CLEAR_CACHE),
                        ).fetchone()
                        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='work_jobs'").fetchone()
                        else None
                    )
                    if clear:
                        self.db.execute(
                            """INSERT OR IGNORE INTO work_jobs
                            (id,run_id,book_id,kind,subject,state,dependencies,result,error,ordinal)
                            VALUES(?,?,?,?,?,?,'[]',?,?,(SELECT COALESCE(MAX(ordinal),0)+1 FROM work_jobs))""",
                            (
                                Ledger.key(child, book_id, Kind.CLEAR_CACHE, clear["subject"]),
                                child,
                                book_id,
                                Kind.CLEAR_CACHE,
                                clear["subject"],
                                clear["state"],
                                clear["result"],
                                clear["error"],
                            ),
                        )
                    completed = self.completed_generation(run_id, book_id)
                    if completed:
                        self.db.execute(
                            "INSERT OR REPLACE INTO run_generations VALUES(?,?,?)",
                            (child, book_id, completed.parent.name),
                        )
                        cleanup = (
                            self.db.execute(
                                "SELECT state,error FROM work_jobs WHERE run_id=? AND book_id=? AND kind=?",
                                (run_id, book_id, Kind.CLEANUP),
                            ).fetchone()
                            if self.db.execute(
                                "SELECT 1 FROM sqlite_master WHERE name='work_jobs'"
                            ).fetchone()
                            else None
                        )
                        if cleanup:
                            self.db.execute(
                                """INSERT OR IGNORE INTO work_jobs
                                (id,run_id,book_id,kind,subject,state,dependencies,error,ordinal)
                                VALUES(?,?,?,?,?,?,'[]',?,(SELECT COALESCE(MAX(ordinal),0)+1 FROM work_jobs))""",
                                (
                                    Ledger.key(child, book_id, Kind.CLEANUP),
                                    child,
                                    book_id,
                                    Kind.CLEANUP,
                                    "",
                                    cleanup["state"],
                                    cleanup["error"],
                                ),
                            )
            for book_id in book_ids:
                old_stage = safe_path(self.root, f"staging/{run_id}/{book_id}")
                if old_stage.exists():
                    new_stage = safe_path(self.root, f"staging/{child}/{book_id}")
                    ensure_directory(new_stage.parent)
                    install_without_replacement(old_stage, new_stage)
                    sync_directory(old_stage.parent)
                    sync_directory(new_stage.parent)
                    self.fault_hook("split_stage_moved")
            completed_child = all(
                self.completed_generation(child, book_id) is not None for book_id in book_ids
            )
            cleanup_pending = (
                self.db.execute(
                    "SELECT 1 FROM work_jobs WHERE run_id=? AND kind=? AND state!='done'",
                    (child, Kind.CLEANUP),
                ).fetchone()
                if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='work_jobs'").fetchone()
                else None
            )
            if completed_child and not cleanup_pending:
                self.set_run_status(child, "Published")
        self.abandon(run_id)
        self.fault_hook("split_parent_abandoned")
        remove_file(self.root / "splits" / (run_id + ".json"))
        return children[0]

    def save_frozen_books(self, run_id, books):
        """Save the entire frozen list and pin any already associated originals."""
        self._require()
        run = self.load_run(run_id)
        if run["status"] not in ("Active", "Resumable"):
            raise StorageFailure("Cannot change an ended run")
        old = {b["id"]: b for b in run["books"]}
        for book in books:
            if book.id in old and old[book.id] != book.model_dump(mode="json"):
                raise IntegrityFailure("Cannot modify a frozen book snapshot")
        if not set(old).issubset({b.id for b in books}):
            raise IntegrityFailure("Cannot discard a frozen book snapshot")
        snapshot = {"books": [b.model_dump(mode="json") for b in books], "settings": run["settings"]}
        with self.db:
            self.db.execute("UPDATE runs SET snapshot=? WHERE id=?", (json.dumps(snapshot), run_id))
            for book in books:
                for chapter in book.chapters:
                    row = self.db.execute(
                        "SELECT sha FROM associations WHERE book=? AND source_key=?",
                        (book.id, chapter.source_key),
                    ).fetchone()
                    if row:
                        self.db.execute("INSERT OR IGNORE INTO pins VALUES(?,?)", (run_id, row[0]))

    def pin_assets(self, run_id, assets):
        self._require()
        run = self.load_run(run_id)
        if run["status"] not in ("Active", "Resumable"):
            raise StorageFailure("Cannot pin assets for an ended run")
        for asset in assets:
            self.file_checks.check(self.asset_path(asset), asset)
        with self.db:
            self.db.executemany(
                "INSERT OR IGNORE INTO pins VALUES(?,?)", ((run_id, a.sha256) for a in assets)
            )

    def load_run(self, run_id) -> dict:
        self._require(False)
        identifier(run_id)
        with self._read_database() as connection:
            row = connection.execute(
                "SELECT status,snapshot,created FROM runs WHERE id=?", (run_id,)
            ).fetchone()
        if row is None:
            raise StorageFailure("Unknown run")
        return {
            "id": run_id,
            "status": row["status"],
            **json.loads(row["snapshot"]),
            "created": row["created"],
        }

    def set_run_status(self, run_id: str, status: RunStatus) -> None:
        self._require()
        if status not in ("Active", "Resumable", "Published", "Abandoned"):
            raise ValueError("Invalid run status")
        self.load_run(run_id)
        with self.db:
            self.db.execute("UPDATE runs SET status=? WHERE id=?", (status, run_id))

    def list_runs(self):
        self._require(False)
        with self._read_database() as connection:
            ids = connection.execute("SELECT id FROM runs ORDER BY created").fetchall()
        return [self.load_run(row["id"]) for row in ids]

    def run_statistics(self, run_id: str) -> dict:
        """Report unique recorded assets and effective resumability retention pins."""
        run = self.load_run(run_id)
        with self._read_database() as connection:
            rows = connection.execute(
                "SELECT DISTINCT a.sha,a.value FROM assets a JOIN pins p ON p.sha=a.sha WHERE p.run=?",
                (run_id,),
            ).fetchall()
        size = sum(Asset.model_validate(json.loads(raw)).size for _, raw in rows)
        pending = run["status"] in ("Active", "Resumable")
        return {
            "age_seconds": max(0.0, time.time() - run["created"]),
            "pinned_assets": len(rows) if pending else 0,
            "pinned_bytes": size if pending else 0,
            "referenced_assets": len(rows),
            "referenced_bytes": size,
        }

    def stage(self, run_id, book_id):
        self._require()
        self.load_run(run_id)
        path = safe_path(self.root, f"staging/{identifier(run_id)}/{identifier(book_id)}")
        ensure_directory(path)
        return path

    def asset_path(self, asset):
        expected = f"objects/{asset.sha256[:2]}/{asset.sha256}"
        if asset.relative_path != expected:
            raise IntegrityFailure("Asset path does not match checksum")
        return safe_path(self.root, expected)

    def find_source(self, book_id, chapter):
        self._require()
        row = self.db.execute(
            "SELECT value FROM associations WHERE book=? AND source_key=?",
            (identifier(book_id), chapter.source_key),
        ).fetchone()
        if row is None:
            return None
        asset = Asset.model_validate(json.loads(row["value"]))
        if not self.asset_path(asset).exists():
            return None
        self.file_checks.check(self.asset_path(asset), asset)
        return asset

    def find_run_cover(self, run_id, book_id):
        """Return the exact captured cover for this run and book, never a newer one."""
        self._require()
        self.load_run(run_id)
        row = self.db.execute(
            "SELECT value FROM run_covers WHERE run=? AND book=?", (identifier(run_id), identifier(book_id))
        ).fetchone()
        if row is None:
            return None
        asset = Asset.model_validate(json.loads(row["value"]))
        if not self.asset_path(asset).exists():
            return None
        self.file_checks.check(self.asset_path(asset), asset)
        return asset

    def find_run_source(self, run_id, book_id, chapter) -> Asset | None:
        """Return this run's captured source independently of newer associations."""
        self._require()
        self.load_run(run_id)
        row = self.db.execute(
            "SELECT value FROM run_sources WHERE run=? AND book=? AND source_key=?",
            (identifier(run_id), identifier(book_id), chapter.source_key),
        ).fetchone()
        if row is None:
            return None
        asset = Asset.model_validate(json.loads(row["value"]))
        if asset.kind != "source" or asset.source_key != chapter.source_key:
            raise IntegrityFailure("Captured source association mismatch")
        if not self.asset_path(asset).exists():
            return None
        self.file_checks.check(self.asset_path(asset), asset)
        return asset

    def _record_run_source(self, run_id, book_id, asset):
        row = self.db.execute(
            "SELECT value FROM run_sources WHERE run=? AND book=? AND source_key=?",
            (run_id, book_id, asset.source_key),
        ).fetchone()
        if row is not None and json.loads(row["value"])["sha256"] != asset.sha256:
            raise IntegrityFailure("Cannot replace a captured run source")
        self.db.execute(
            "INSERT OR REPLACE INTO run_sources VALUES(?,?,?,?)",
            (run_id, book_id, asset.source_key, json.dumps(asset.model_dump(mode="json"))),
        )

    def capture_source(self, run_id, book_id, chapter, asset) -> None:
        """Freeze and pin a verified original reused by this run."""
        self._require()
        run = self.load_run(run_id)
        if run["status"] not in ("Active", "Resumable"):
            raise StorageFailure("Cannot capture sources for an ended run")
        identifier(book_id)
        if asset.kind != "source" or asset.source_key != chapter.source_key:
            raise IntegrityFailure("Captured source association mismatch")
        self.file_checks.check(self.asset_path(asset), asset)
        with self.db:
            self._record_run_source(run_id, book_id, asset)
            self.db.execute("INSERT OR IGNORE INTO pins VALUES(?,?)", (run_id, asset.sha256))

    def adopt(self, path, book_id, chapter, kind, evidence, run_id, source_key=None):
        self._require()
        identifier(book_id)
        run = self.load_run(run_id)
        if run["status"] not in ("Active", "Resumable"):
            raise StorageFailure("Cannot adopt into an ended run")
        path = Path(path).absolute()
        expected = self.stage(run_id, book_id)
        try:
            relative = path.relative_to(expected)
        except ValueError as exc:
            raise IntegrityFailure("Candidate is outside its owned staging directory") from exc
        safe_path(expected, relative.as_posix())
        sha, size = hash_file(path)
        if path.stat().st_nlink != 1:
            raise IntegrityFailure("Adoption candidate must not alias another file")
        asset = Asset(
            sha256=sha,
            size=size,
            relative_path=f"objects/{sha[:2]}/{sha}",
            kind=kind,
            frames=evidence.frames if evidence else None,
            normalization=evidence.normalization if evidence else None,
            source_key=chapter.source_key if chapter else source_key,
        )
        if kind == "source" and (chapter is None or evidence is None):
            raise IntegrityFailure("Source adoption requires chapter and decode evidence")
        if kind == "source":
            captured = self.find_run_source(run_id, book_id, chapter)
            if captured is not None and captured.sha256 != asset.sha256:
                raise IntegrityFailure("Cannot replace a captured run source")
        if kind == "cover":
            captured = self.find_run_cover(run_id, book_id)
            if captured is not None and captured.sha256 != asset.sha256:
                raise IntegrityFailure("Cannot replace a frozen run cover")
        operation = uuid.uuid4().hex
        journal = {
            "id": operation,
            "book": book_id,
            "chapter": chapter.model_dump(mode="json") if chapter else None,
            "run": run_id,
            "asset": asset.model_dump(mode="json"),
            "scratch": path.relative_to(self.root).as_posix(),
        }
        with path.open("r+b") as stream:
            sync_file(stream.fileno())
        sync_directory(path.parent)
        write_json(self.root / "adoptions" / (operation + ".json"), journal)
        self.fault_hook("adoption_journal")
        self._finish_adoption(journal)
        return asset

    def _finish_adoption(self, journal):
        asset = Asset.model_validate(journal["asset"])
        scratch = safe_path(self.root, journal["scratch"])
        prefix = f"staging/{identifier(journal['run'])}/{identifier(journal['book'])}/"
        if not journal["scratch"].startswith(prefix):
            raise IntegrityFailure("Invalid journal scratch ownership")
        destination = self.asset_path(asset)
        if destination.exists():
            self.file_checks.check(destination, asset)
        elif scratch.exists():
            self.file_checks.check(scratch, asset)
            ensure_directory(destination.parent)
            # Move exclusively without allocating a second full asset. Journal
            # replay accepts either name if interrupted before the database commit.
            install_without_replacement(scratch, destination)
            sync_directory(destination.parent)
        else:
            remove_file(self.root / "adoptions" / (identifier(journal["id"]) + ".json"))
            self.warnings.append("Missing adoption candidate discarded; download can be retried")
            return
        self.fault_hook("adoption_object")
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO assets VALUES(?,?)",
                (asset.sha256, json.dumps(asset.model_dump(mode="json"))),
            )
            if asset.source_key:
                self.db.execute(
                    "INSERT OR REPLACE INTO associations VALUES(?,?,?,?)",
                    (
                        journal["book"],
                        asset.source_key,
                        asset.sha256,
                        json.dumps(asset.model_dump(mode="json")),
                    ),
                )
            self.db.execute("INSERT OR IGNORE INTO pins VALUES(?,?)", (journal["run"], asset.sha256))
            if asset.kind == "source":
                self._record_run_source(journal["run"], journal["book"], asset)
            if asset.kind == "cover":
                row = self.db.execute(
                    "SELECT value FROM run_covers WHERE run=? AND book=?", (journal["run"], journal["book"])
                ).fetchone()
                if row is not None and json.loads(row[0])["sha256"] != asset.sha256:
                    raise IntegrityFailure("Recovery would replace a frozen run cover")
                self.db.execute(
                    "INSERT OR IGNORE INTO run_covers VALUES(?,?,?)",
                    (journal["run"], journal["book"], json.dumps(asset.model_dump(mode="json"))),
                )
        self.fault_hook("adoption_database")
        remove_file(scratch)
        remove_file(self.root / "adoptions" / (identifier(journal["id"]) + ".json"))
        self.fault_hook("adoption_finished")

    def update_evidence(self, asset: Asset, evidence: AudioEvidence) -> Asset:
        self._require()
        self.file_checks.check(self.asset_path(asset), asset)
        updated = Asset.model_validate(
            {
                **asset.model_dump(),
                "frames": evidence.frames,
                "normalization": evidence.normalization,
            }
        )
        with self.db:
            self.db.execute(
                "UPDATE assets SET value=? WHERE sha=?",
                (json.dumps(updated.model_dump(mode="json")), asset.sha256),
            )
            rows = self.db.execute(
                "SELECT book,source_key,value FROM associations WHERE sha=?", (asset.sha256,)
            ).fetchall()
            for book, key, raw in rows:
                value = json.loads(raw)
                value.update(frames=evidence.frames, normalization=evidence.normalization)
                self.db.execute(
                    "UPDATE associations SET value=? WHERE book=? AND source_key=?",
                    (json.dumps(value), book, key),
                )
            rows = self.db.execute("SELECT run,book,source_key,value FROM run_sources").fetchall()
            for run, book, key, raw in rows:
                value = json.loads(raw)
                if value["sha256"] == asset.sha256:
                    value.update(frames=evidence.frames, normalization=evidence.normalization)
                    self.db.execute(
                        "UPDATE run_sources SET value=? WHERE run=? AND book=? AND source_key=?",
                        (json.dumps(value), run, book, key),
                    )
        return updated

    def generation(self, book_id, generation_id):
        self._require(False)
        return safe_path(
            self.root, f"books/{identifier(book_id)}/generations/{identifier(generation_id)}/manifest.json"
        )

    def current_manifest_path(self, book_id):
        """Resolve CURRENT without hashing; callers must verify before trusting its files."""
        self._require(False)
        pointer = safe_path(self.root, f"books/{identifier(book_id)}/CURRENT")
        if not pointer.exists():
            return None
        try:
            generation_id = identifier(pointer.read_text("ascii").strip())
        except (ValueError, OSError) as exc:
            raise IntegrityFailure("Malformed CURRENT; repair required") from exc
        path = self.generation(book_id, generation_id)
        return path

    def current(self, book_id):
        path = self.current_manifest_path(book_id)
        if path is None:
            return None
        self.verify_audiobook(path)
        return path

    def record_generation_reuse(self, run_id: str, book: Book, path: Path, manifest: Manifest):
        """Atomically retain a worker-verified immutable generation for another run."""
        self._require()
        saved = self.load_run(run_id)
        frozen = next((value for value in saved["books"] if value["id"] == book.id), None)
        generation = identifier(manifest.generation_id)
        if frozen != book.model_dump(mode="json") or manifest.book != book:
            raise IntegrityFailure("Reused generation differs from the frozen book")
        if path != self.generation(book.id, generation) or path != self.current_manifest_path(book.id):
            raise IntegrityFailure("Reused generation is not the current managed backup")
        if read_manifest(path) != manifest:
            raise IntegrityFailure("Reused manifest changed after verification")
        self.visible_audiobook(path)
        with self.db:
            prior = self.db.execute(
                "SELECT generation FROM run_generations WHERE run=? AND book=?", (run_id, book.id)
            ).fetchone()
            if prior and prior[0] != generation:
                raise IntegrityFailure("Run already captured a different completed generation")
            for record in manifest.assets:
                self.db.execute("INSERT OR IGNORE INTO pins VALUES(?,?)", (run_id, record.sha256))
                if record.kind == "source":
                    self._record_run_source(run_id, book.id, record)
                else:
                    previous = self.db.execute(
                        "SELECT value FROM run_covers WHERE run=? AND book=?", (run_id, book.id)
                    ).fetchone()
                    if previous and json.loads(previous[0])["sha256"] != record.sha256:
                        raise IntegrityFailure("Completed generation differs from this run's captured cover")
                    self.db.execute(
                        "INSERT OR REPLACE INTO run_covers VALUES(?,?,?)",
                        (run_id, book.id, record.model_dump_json()),
                    )
            self.db.execute(
                "INSERT OR REPLACE INTO run_generations VALUES(?,?,?)", (run_id, book.id, generation)
            )

    def matches_run_captures(self, run_id: str, book_id: str, manifest: Manifest) -> bool:
        """A completed generation may not substitute this run's frozen captures."""
        with self._read_database() as connection:
            captured = {
                key: json.loads(value)["sha256"]
                for key, value in connection.execute(
                    "SELECT source_key,value FROM run_sources WHERE run=? AND book=?", (run_id, book_id)
                )
            }
            cover = connection.execute(
                "SELECT value FROM run_covers WHERE run=? AND book=?", (run_id, book_id)
            ).fetchone()
        if any(
            record.source_key in captured and captured[record.source_key] != record.sha256
            for record in manifest.sources
        ):
            return False
        return not cover or (
            manifest.cover is not None and json.loads(cover[0])["sha256"] == manifest.cover.sha256
        )

    def completed_generation(self, run_id, book_id, *, verify: bool = True) -> Path | None:
        """Find one verified generation published or explicitly reused by this run.

        A later run may have advanced CURRENT. Retain the finalized publication
        evidence and cross-run reuse references so resume does not repeat
        completed work or rewind that pointer. Installed/available/conflicting candidates alone
        are insufficient evidence of completion.
        """
        self._require(False)
        identifier(run_id)
        identifier(book_id)
        with self._read_database() as connection:
            rows = connection.execute(
                "SELECT id,value FROM publication_intents WHERE status='Finalized'"
            ).fetchall()
            reuse = connection.execute(
                "SELECT generation FROM run_generations WHERE run=? AND book=?", (run_id, book_id)
            ).fetchone()
        candidates = set()
        if reuse:
            candidates.add(identifier(reuse[0]))
        for generation_id, raw in rows:
            value = json.loads(raw)
            if value["run"] == run_id and value["book"] == book_id:
                if value["id"] != generation_id:
                    raise IntegrityFailure("Publication completion identity mismatch")
                candidates.add(identifier(generation_id))
        current = self.current_manifest_path(book_id)
        if current is not None and read_manifest(current).run_id == run_id:
            candidates.add(current.parent.name)
        if len(candidates) > 1:
            raise IntegrityFailure("Multiple completed generations for one run and book")
        if not candidates:
            return None
        path = self.generation(book_id, candidates.pop())
        manifest = self.verify_audiobook(path) if verify else read_manifest(path)
        if manifest.book.id != book_id or (manifest.run_id != run_id and not reuse):
            raise IntegrityFailure("Completed generation does not match run and book")
        return path

    def publish(
        self,
        book: Book,
        sources: list[Asset],
        cover: Asset | None,
        output: Path,
        settings: AudioSettings,
        run_id: str,
        normalization: str,
        *,
        tool_versions: dict[str, str] | None = None,
    ) -> Path:
        self._require()
        self.load_run(run_id)
        for pending in (self.root / "publications").glob("*.json"):
            if json.loads(pending.read_text("utf-8"))["book"] == book.id:
                raise StorageFailure("Book has an unfinished publication; reconcile first")
        output = Path(output).absolute()
        try:
            rel = output.relative_to(self.stage(run_id, book.id))
        except ValueError as exc:
            raise IntegrityFailure("Audiobook candidate must be in owned staging") from exc
        safe_path(self.stage(run_id, book.id), rel.as_posix())
        # Reject invalid inputs before hashing and syncing the whole audiobook.
        try:
            check_contents(book, sources, cover, normalization)
        except ValueError as exc:
            raise IntegrityFailure("Cannot publish invalid audiobook metadata") from exc
        for asset in [*sources, *([cover] if cover else [])]:
            self.file_checks.check(self.asset_path(asset), asset)
        sha, size = hash_file(output)
        if output.stat().st_nlink != 1:
            raise IntegrityFailure("Audiobook candidate must not alias another file")
        with output.open("r+b") as stream:
            sync_file(stream.fileno())
        generation = uuid.uuid4().hex
        previous = self.current_manifest_path(book.id)
        previous_id = previous.parent.name if previous else None
        try:
            manifest = Manifest(
                schema=1,
                representation="managed",
                book=book,
                sources=tuple(sources),
                cover=cover,
                audio=AudioRecord(sha256=sha, size=size),
                settings=settings,
                normalization=normalization,
                tools=tool_versions or {},
                generation_id=generation,
                run_id=run_id,
                previous_generation=previous_id,
                build_fingerprint=build_fingerprint(book, sources, cover, settings, normalization),
            )
        except ValueError as exc:
            raise IntegrityFailure("Cannot publish invalid audiobook metadata") from exc
        staging = self.stage(run_id, book.id) / ("generation-" + generation)
        ensure_directory(staging)
        # Consume the owned candidate, preserving its allocation and keeping
        # published generations on distinct inodes. An interruption before the
        # intent leaves resumable scratch, never a partially current generation.
        install_without_replacement(output, staging / "audiobook.m4b")
        sync_directory(staging)
        sync_directory(output.parent)
        write_json(staging / "manifest.json", manifest.model_dump(mode="json"))
        sync_directory(staging)
        intent = {
            "id": generation,
            "book": book.id,
            "run": run_id,
            "previous": previous_id,
            "staging": staging.relative_to(self.root).as_posix(),
            "manifest_hash": hash_file(staging / "manifest.json")[0],
        }
        write_json(self.root / "publications" / (generation + ".json"), intent)
        with self.db:
            self.db.execute(
                "INSERT INTO publication_intents VALUES(?,?,?)", (generation, json.dumps(intent), "Prepared")
            )
        self.fault_hook("publication_prepared")
        self._finish_publication(intent)
        return self.generation(book.id, generation)

    def _finish_publication(self, intent):
        book, generation = identifier(intent["book"]), identifier(intent["id"])
        destination = self.generation(book, generation).parent
        staging = safe_path(self.root, intent["staging"])
        if not intent["staging"].startswith(f"staging/{identifier(intent['run'])}/{book}/"):
            raise IntegrityFailure("Invalid publication staging ownership")
        if not destination.exists():
            if not staging.exists():
                with self.db:
                    self.db.execute(
                        "UPDATE publication_intents SET status='Abandoned' WHERE id=?", (generation,)
                    )
                remove_file(self.root / "publications" / (generation + ".json"))
                self.warnings.append("Missing publication candidate discarded; build can be retried")
                return
            if hash_file(staging / "manifest.json")[0] != intent["manifest_hash"]:
                raise IntegrityFailure("Publication manifest differs from intent")
            ensure_directory(destination.parent)
            install_without_replacement(staging, destination)
            sync_directory(staging.parent)
            sync_directory(destination.parent)
        if hash_file(destination / "manifest.json")[0] != intent["manifest_hash"]:
            raise IntegrityFailure("Installed manifest differs from intent")
        manifest = self.verify(destination / "manifest.json")
        self.fault_hook("publication_installed")
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO generations VALUES(?,?,?)",
                (book, generation, manifest.model_dump_json()),
            )
            self.db.execute(
                "INSERT OR REPLACE INTO publication_intents VALUES(?,?,?)",
                (generation, json.dumps(intent), "Available"),
            )
        self.fault_hook("publication_available")
        current = self.current_manifest_path(book)
        current_id = current.parent.name if current else None
        if current_id not in (intent["previous"], generation):
            with self.db:
                self.db.execute("UPDATE publication_intents SET status='Conflict' WHERE id=?", (generation,))
            remove_file(self.root / "publications" / (generation + ".json"))
            self.warnings.append("Publication conflict: current generation preserved")
            return
        if current_id != generation:
            write_bytes(self.root / "books" / book / "CURRENT", (generation + "\n").encode())
        self.fault_hook("publication_current")
        self.expose_audiobook(destination / "manifest.json")
        with self.db:
            self.db.execute("UPDATE publication_intents SET status='Finalized' WHERE id=?", (generation,))
        remove_file(self.root / "publications" / (generation + ".json"))
        self.fault_hook("publication_finalized")

    def expose_audiobook(self, path: Path) -> Path:
        """Install a verified user copy; a checksum, never its name, proves identity.

        The immutable generation remains the recovery source. All bookkeeping
        and copy candidates live in hidden storage, never beside user media.
        """
        self._require()
        manifest = read_manifest(path)
        if managed_root(path, manifest) != self.root:
            raise IntegrityFailure("Cannot expose a generation from another backup")
        record = manifest.audio
        source = path.parent / record.path
        self.file_checks.check(source, record)
        links = self._download_links()
        book_id = manifest.book.id
        prior = links.get(book_id)

        def matches(candidate):
            if candidate.is_symlink() or not candidate.is_file() or candidate.stat().st_size != record.size:
                return False
            try:
                self.file_checks.check(candidate, record)
                return True
            except IntegrityFailure:
                return False

        obsolete = None
        if prior and prior.sha256 != record.sha256:
            old = self._visible_path(prior)
            if old.is_file() and hash_file(old) == (prior.sha256, prior.size):
                obsolete = old
        target = None
        if prior and prior.sha256 == record.sha256:
            candidate = self._visible_path(prior)
            if matches(candidate):
                target = candidate
        if target is None:
            for candidate in sorted(self.download_root.iterdir()):
                if candidate.suffix.lower() != ".m4b":
                    continue
                if matches(candidate):
                    target = candidate
                    break
        if target is None:
            book = manifest.book
            name = unicodedata.normalize("NFC", f"{book.author or 'Unknown author'} - {book.title}")
            # Leave room for the extension and a collision suffix.
            name = sanitize_filename(
                name.strip(" ."),
                replacement_text="_",
                platform="universal",
                max_len=200,
                fs_encoding="utf-8",
                validate_after_sanitize=True,
            )
            target = safe_path(self.download_root, name + ".m4b")
            number = 0
            while target.exists() or target.is_symlink():
                number += 1
                target = safe_path(self.download_root, f"{name} [{book_id[:12]}-{number}].m4b")
            candidate = self.visible_copy_directory / "audiobook.tmp"
            remove_file(candidate)
            if shutil.disk_usage(self.download_root).free < record.size:
                raise StorageFailure(
                    "Not enough free space for the visible audiobook copy; retry after freeing space"
                )
            try:
                copy_file(source, candidate)
            except OSError as exc:
                remove_file(candidate)
                raise StorageFailure(
                    "Could not copy the completed audiobook into the download folder"
                ) from exc
            self.file_checks.check(candidate, record)
            install_without_replacement(candidate, target)
            sync_directory(self.visible_copy_directory)
            sync_directory(self.download_root)
            self.fault_hook("visible_file_installed")
        if obsolete is not None and obsolete != target:
            assert prior is not None
            # Recheck ownership immediately before replacing a previous visible copy.
            if hash_file(obsolete) == (prior.sha256, prior.size):
                from .filesystem import replace_file

                replace_file(target, obsolete)
                sync_directory(self.download_root)
                target = obsolete
        links[book_id] = DownloadRecord(
            filename=target.name, generation_id=manifest.generation_id, sha256=record.sha256, size=record.size
        )
        self._save_download_links(links)
        return target

    def visible_audiobook(self, path: Path, *, verify: bool = True) -> Path:
        """Resolve a previously reconciled user copy without trusting its name."""
        self._require(False)
        manifest = read_manifest(path)
        links = self._download_links()
        record = links[manifest.book.id]
        if record.generation_id != manifest.generation_id:
            raise IntegrityFailure("Visible audiobook belongs to a different generation")
        target = self._visible_path(record)
        if verify:
            self.file_checks.check(target, manifest.audio)
        elif not target.is_file() or target.stat().st_size != manifest.audio.size:
            raise IntegrityFailure("Visible audiobook is missing or has changed size")
        return target

    def reconcile(self):
        self._require()
        if (self.root / ".cleanup.json").exists():
            self._finish_cleanup(json.loads((self.root / ".cleanup.json").read_text("utf-8")))
        for directory, finish in [
            ("adoptions", self._finish_adoption),
            ("publications", self._finish_publication),
        ]:
            for path in sorted((self.root / directory).glob("*.json")):
                safe_path(self.root, path.relative_to(self.root).as_posix())
                try:
                    value = json.loads(path.read_text("utf-8"))
                    required = (
                        ("id", "book", "run", "asset", "scratch")
                        if directory == "adoptions"
                        else ("id", "book", "run", "previous", "staging", "manifest_hash")
                    )
                    if (
                        not isinstance(value, dict)
                        or any(key not in value for key in required)
                        or path.stem != value["id"]
                    ):
                        raise ValueError("Malformed journal")
                    for key in ("id", "book", "run"):
                        identifier(value[key])
                    if directory == "adoptions":
                        Asset.model_validate(value["asset"])
                except (ValueError, TypeError, KeyError, UnicodeError):
                    target = self.root / "quarantine" / (uuid.uuid4().hex + "-" + path.name)
                    os.rename(path, target)
                    sync_directory(path.parent)
                    sync_directory(target.parent)
                    self.db.execute(
                        "INSERT OR REPLACE INTO storage_meta VALUES('cleanup_disabled','quarantined journal')"
                    )
                    self.db.commit()
                    self.warnings.append("Malformed recovery journal quarantined; cleanup disabled")
                    continue
                try:
                    finish(value)
                except (IntegrityFailure, StorageFailure, OSError, ValueError) as error:
                    self.warnings.append(f"Recovery deferred for {value['book']}: {error}")
        for path in sorted((self.root / "deletions").glob("*.json")):
            try:
                self._finish_deletion(path)
            except (IntegrityFailure, StorageFailure, OSError, ValueError, KeyError, TypeError) as error:
                self.warnings.append(f"Deletion remains pending: {error}")
        for path in sorted((self.root / "splits").glob("*.json")):
            try:
                safe_path(self.root, path.relative_to(self.root).as_posix())
                intent = SplitIntent.model_validate_json(path.read_bytes())
                if path.stem != intent.run:
                    raise IntegrityFailure("Split intent identity mismatch")
                self._finish_split(intent)
            except (IntegrityFailure, StorageFailure, OSError, ValueError, KeyError, TypeError) as error:
                self.warnings.append(f"Run split remains pending: {error}")
        for path in sorted((self.root / "books").glob("*/generations/*/manifest.json")):
            try:
                manifest = read_manifest(path)
            except (IntegrityFailure, OSError) as error:
                self.warnings.append(f"Generation metadata unavailable: {error}")
                continue
            book = manifest.book.id
            with self.db:
                self.db.execute(
                    "INSERT OR IGNORE INTO generations VALUES(?,?,?)",
                    (book, manifest.generation_id, manifest.model_dump_json()),
                )
                for record in manifest.assets:
                    self.db.execute(
                        "INSERT OR IGNORE INTO assets VALUES(?,?)", (record.sha256, record.model_dump_json())
                    )
                    if record.source_key:
                        self.db.execute(
                            "INSERT OR IGNORE INTO associations VALUES(?,?,?,?)",
                            (book, record.source_key, record.sha256, record.model_dump_json()),
                        )
        # Opening the root is not an integrity scan. Keep per-book damage
        # repairable and never infer CURRENT from timestamps.
        missing_current = False
        for bookdir in (self.root / "books").iterdir():
            if not bookdir.is_dir() or not any((bookdir / "generations").glob("*/manifest.json")):
                continue
            try:
                current = self.current_manifest_path(bookdir.name)
                if current is None:
                    missing_current = True
                    self.warnings.append("CURRENT missing; explicit repair required")
                    continue
                try:
                    self.visible_audiobook(current, verify=False)
                except (IntegrityFailure, OSError, ValueError, KeyError):
                    self.expose_audiobook(current)
            except (IntegrityFailure, StorageFailure, OSError, ValueError) as error:
                self.warnings.append(f"Book needs attention: {error}")
        if missing_current:
            self.db.execute("INSERT OR IGNORE INTO storage_meta VALUES('cleanup_disabled','missing CURRENT')")
        else:
            self.db.execute(
                "DELETE FROM storage_meta WHERE key='cleanup_disabled' AND value='missing CURRENT'"
            )
        with self.db:
            self.db.execute("UPDATE runs SET status='Resumable' WHERE status='Active'")

    def abandon(self, run_id):
        self.set_run_status(run_id, "Abandoned")
        for directory in ("adoptions", "publications"):
            for path in (self.root / directory).glob("*.json"):
                value = json.loads(path.read_text("utf-8"))
                if value["run"] == run_id:
                    remove_file(path)

    def _finish_cleanup(self, intent):
        """Replay only previously authorized deletions after a cleanup crash."""
        groups = {
            key: [safe_path(self.root, rel) for rel in intent[key]]
            for key in ("generations", "assets", "staging")
        }
        for path in groups["generations"]:
            parts = path.relative_to(self.root).parts
            if len(parts) != 4 or parts[0] != "books" or parts[2] != "generations":
                raise IntegrityFailure("Invalid cleanup generation intent")
            identifier(parts[1])
            identifier(parts[3])
        for path in groups["assets"]:
            parts = path.relative_to(self.root).parts
            if (
                len(parts) != 3
                or parts[0] != "objects"
                or not re.fullmatch("[a-f0-9]{64}", parts[2])
                or parts[1] != parts[2][:2]
            ):
                raise IntegrityFailure("Invalid cleanup object intent")
        for path in groups["staging"]:
            parts = path.relative_to(self.root).parts
            if len(parts) != 2 or parts[0] != "staging":
                raise IntegrityFailure("Invalid cleanup staging intent")
            identifier(parts[1])
        with self.db:
            for path in groups["generations"]:
                self.db.execute(
                    "DELETE FROM run_generations WHERE book=? AND generation=?",
                    (path.parent.parent.name, path.name),
                )
                self.db.execute(
                    "DELETE FROM generations WHERE book=? AND id=?", (path.parent.parent.name, path.name)
                )
            for path in groups["assets"]:
                self.db.execute("DELETE FROM associations WHERE sha=?", (path.name,))
                self.db.execute("DELETE FROM assets WHERE sha=?", (path.name,))
                self.db.execute("DELETE FROM pins WHERE sha=?", (path.name,))
        self.fault_hook("cleanup_database")
        for key, paths in groups.items():
            for path in paths:
                if not path.exists():
                    continue
                if path.is_dir():
                    if key == "staging":
                        # Never unlink a writer-lock inode. Preserve it and its
                        # empty ancestors, reclaiming all other scratch bytes.
                        for child in sorted(path.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                            safe_path(self.root, child.relative_to(self.root).as_posix())
                            if child.is_dir():
                                if not any(child.iterdir()):
                                    child.rmdir()
                                    sync_directory(child.parent)
                            elif child.name != ".audio-writer.lock":
                                remove_file(child)
                        if not any(path.iterdir()):
                            path.rmdir()
                    else:
                        shutil.rmtree(path)
                    sync_directory(path.parent)
                else:
                    remove_file(path)
                self.fault_hook("cleanup_removed")
        remove_file(self.root / ".cleanup.json")

    def reset_recovery(self):
        """Explicitly discard unfinished work after lost recovery bookkeeping."""
        self._require()
        self._check_orphan_writers()
        for directory in ("adoptions", "publications", "splits", "deletions"):
            if any((self.root / directory).glob("*.json")):
                raise StorageFailure("Resolve pending file transactions before resetting recovery")
        for bookdir in (self.root / "books").iterdir():
            if bookdir.is_dir() and any((bookdir / "generations").glob("*/manifest.json")):
                current = self.current_manifest_path(bookdir.name)
                if current is None:
                    raise StorageFailure(
                        "Repair or delete books with missing CURRENT before resetting recovery"
                    )
                read_manifest(current)
        with self.db:
            self.db.execute("UPDATE runs SET status='Abandoned' WHERE status IN ('Active','Resumable')")
            self.db.execute("DELETE FROM storage_meta WHERE key='cleanup_disabled'")

    def cleanup(self, apply=False):
        self._require()
        self._check_orphan_writers()
        disabled = self.db.execute("SELECT value FROM storage_meta WHERE key='cleanup_disabled'").fetchone()
        if disabled:
            raise StorageFailure(
                "Cleanup disabled: " + disabled[0] + "; use reset-recovery --discard-unfinished after repair"
            )
        if any(
            any((self.root / name).glob("*.json"))
            for name in ("adoptions", "publications", "splits", "deletions")
        ):
            raise StorageFailure("Cleanup requires all recovery journals to be reconciled")
        retained: set[tuple[str, str]] = set()
        remove_generations: list[Path] = []
        referenced: set[str] = set()
        resumable = {
            row[0] for row in self.db.execute("SELECT id FROM runs WHERE status IN ('Active','Resumable')")
        }
        for (raw,) in self.db.execute("SELECT value FROM publication_intents WHERE status='Finalized'"):
            intent = json.loads(raw)
            if intent["run"] in resumable:
                retained.add((identifier(intent["book"]), identifier(intent["id"])))
        for run, book, generation in self.db.execute("SELECT run,book,generation FROM run_generations"):
            if run in resumable:
                retained.add((identifier(book), identifier(generation)))
        for bookdir in (self.root / "books").iterdir():
            if not bookdir.is_dir():
                continue
            book_removals = []
            try:
                current = self.current_manifest_path(bookdir.name)
                if current:
                    value = read_manifest(current)
                    retained.add((bookdir.name, value.generation_id))
                    if value.previous_generation:
                        read_manifest(self.generation(bookdir.name, value.previous_generation))
                        retained.add((bookdir.name, identifier(value.previous_generation)))
                for path in (bookdir / "generations").glob("*/manifest.json"):
                    value = read_manifest(path)
                    if (bookdir.name, value.generation_id) in retained:
                        referenced.update(a.sha256 for a in value.sources)
                        if value.cover:
                            referenced.add(value.cover.sha256)
                    else:
                        book_removals.append(path.parent)
            except (IntegrityFailure, OSError, ValueError) as error:
                self.warnings.append(f"Retention skipped damaged book: {error}")
                referenced.update(row[0] for row in self.db.execute("SELECT sha FROM assets"))
                continue
            remove_generations.extend(book_removals)
        pending = self.db.execute(
            "SELECT p.sha FROM pins p JOIN runs r ON r.id=p.run WHERE r.status IN ('Active','Resumable')"
        ).fetchall()
        referenced.update(row[0] for row in pending)
        known = {row[0] for row in self.db.execute("SELECT sha FROM assets")}
        remove_assets, unknown = [], []
        for path in (self.root / "objects").glob("*/*"):
            safe_path(self.root, path.relative_to(self.root).as_posix())
            if path.name in known and path.name not in referenced:
                remove_assets.append(path)
            elif path.name not in known:
                unknown.append(path.relative_to(self.root).as_posix())
        staging = [
            self.root / "staging" / row[0]
            for row in self.db.execute("SELECT id FROM runs WHERE status IN ('Abandoned','Published')")
        ]
        staging = [p for p in staging if p.exists()]
        paths = [*remove_generations, *remove_assets, *staging]
        total = sum(
            p.stat().st_size if p.is_file() else sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
            for p in paths
        )
        result = {
            "apply": apply,
            "generations": len(remove_generations),
            "assets": len(remove_assets),
            "staging": len(staging),
            "bytes": total,
            "paths": [p.relative_to(self.root).as_posix() for p in paths],
            "unknown_objects_preserved": unknown,
            "pending_assets": len(set(row[0] for row in pending)),
        }
        if apply:
            intent = {
                key: [p.relative_to(self.root).as_posix() for p in values]
                for key, values in [
                    ("generations", remove_generations),
                    ("assets", remove_assets),
                    ("staging", staging),
                ]
            }
            write_json(self.root / ".cleanup.json", intent)
            self.fault_hook("cleanup_prepared")
            self._finish_cleanup(intent)
        return result

    def clear_cache(self) -> int:
        """Discard disposable work and finished books' chapter cache; retain covers and metadata."""
        self._require()
        self._check_orphan_writers()
        if any(
            list((self.root / name).glob("*.json"))
            for name in ("adoptions", "publications", "splits", "deletions")
        ):
            raise StorageFailure("Recover unfinished file transactions before clearing cache")
        count = clear_working_directory(self.root, self.root / "staging")
        for directory in (self.root / "books").iterdir():
            if directory.is_dir():
                try:
                    count += self.reclaim_originals(directory.name)
                except (BackupError, OSError, ValueError) as error:
                    self.warnings.append(f"Originals retained for damaged book: {error}")
        return count

    def reclaim_originals(self, book_id: str) -> int:
        """Release chapter bytes only after completion, preserving unfinished work's inputs."""
        if self.current(book_id) is None:
            return 0
        protected: set[str] = set()
        for run in self.list_runs():
            if run["status"] not in ("Active", "Resumable"):
                continue
            selected = {book["id"] for book in run["books"]}
            selected.update(entry["id"] for entry in run["settings"].get("entries", []))
            for pending_book in selected:
                try:
                    completed = self.completed_generation(run["id"], pending_book)
                except IntegrityFailure:
                    completed = None
                if completed is not None:
                    continue
                protected.update(
                    row["sha"]
                    for row in self.db.execute("SELECT sha FROM associations WHERE book=?", (pending_book,))
                )
                protected.update(
                    json.loads(row["value"])["sha256"]
                    for row in self.db.execute(
                        "SELECT value FROM run_sources WHERE run=? AND book=?", (run["id"], pending_book)
                    )
                )
        candidates: set[str] = set()
        for path in (self.root / "books" / identifier(book_id)).glob("generations/*/manifest.json"):
            candidates.update(record.sha256 for record in read_manifest(path).sources)
        count = 0
        for sha in candidates - protected:
            path = safe_path(self.root, f"objects/{sha[:2]}/{sha}")
            if path.exists():
                remove_file(path)
                count += 1
        return count

    def prepare_fresh_backup(self, entry, run_id: str, *, replace_backup: bool) -> int:
        """A per-book preflight task; it never touches the replacement's task graph."""
        if replace_backup:
            count = self.delete_selected([entry], preserve_run=run_id)
        else:
            count = self.reclaim_originals(entry.id)
            with self.db:
                self.db.execute("DELETE FROM associations WHERE book=?", (entry.id,))
        for path in (self.root / "staging").glob(f"*/{identifier(entry.id)}"):
            if path.parent.name != run_id:
                count += clear_working_directory(self.root, path)
        return count

    def _book_runs(self, book_id: str, preserve_run: str | None) -> set[str]:
        return {
            run["id"]
            for run in self.list_runs()
            if run["id"] != preserve_run
            and (
                any(book["id"] == book_id for book in run["books"])
                or any(entry["id"] == book_id for entry in run["settings"].get("entries", []))
            )
        }

    def _download_links(self) -> dict[str, DownloadRecord]:
        path = safe_path(self.root, "downloads.json")
        if not path.exists():
            return {}
        try:
            values = json.loads(path.read_text("utf-8"))
            if not isinstance(values, dict):
                raise ValueError("Expected an audiobook index")
            return {identifier(key): DownloadRecord.model_validate(value) for key, value in values.items()}
        except (ValueError, TypeError) as error:
            raise IntegrityFailure("Invalid visible audiobook index") from error

    def _save_download_links(self, links: dict[str, DownloadRecord]):
        write_json(
            safe_path(self.root, "downloads.json"),
            {key: value.model_dump(mode="json") for key, value in links.items()},
        )

    def _visible_path(self, record: DownloadRecord) -> Path:
        path = safe_path(self.download_root, record.filename)
        if path.parent != self.download_root:
            raise IntegrityFailure("Invalid visible audiobook filename")
        return path

    def _prepare_deletion(self, entry: LibraryEntry, preserve_run: str | None) -> DeletionIntent:
        directory = safe_path(self.root, f"books/{entry.id}")
        generations = (
            tuple(
                sorted(
                    identifier(path.name) for path in (directory / "generations").iterdir() if path.is_dir()
                )
            )
            if (directory / "generations").exists()
            else ()
        )
        publications = tuple(
            identifier(row["id"])
            for row in self.db.execute("SELECT id,value FROM publication_intents")
            if json.loads(row["value"])["book"] == entry.id
        )
        assets: set[str] = set()
        for table in ("associations", "run_sources", "run_covers"):
            assets.update(
                json.loads(row["value"])["sha256"]
                for row in self.db.execute(f"SELECT value FROM {table} WHERE book=?", (entry.id,))
            )
        for path in directory.glob("generations/*/manifest.json"):
            try:
                manifest = read_manifest(path)
                assets.update(asset.sha256 for asset in manifest.assets)
            except IntegrityFailure:
                pass  # Unknown objects remain untouched; explicit deletion remains possible.
        try:
            current = self.current_manifest_path(entry.id)
            if current and PreviewCache(self.download_root).read(entry) is None:
                manifest = read_manifest(current)
                cover = manifest.cover
                artwork = (
                    resolve_record(current, manifest, cover).read_bytes()
                    if cover and cover.size <= MAX_COVER_BYTES
                    else b""
                )
                PreviewCache(self.download_root).save(entry, Preview(manifest.book, artwork))
        except (BackupError, OSError, ValueError) as error:
            self.warnings.append(f"Book details could not be preserved: {error}")
        pointer = safe_path(directory, "CURRENT")
        download = self._download_links().get(entry.id)
        visible = self._visible_path(download) if download else None
        evidence = None
        if visible is not None and visible.is_file():
            sha, size = hash_file(visible)
            evidence = FileEvidence(sha256=sha, size=size)
        return DeletionIntent(
            book_id=entry.id,
            generations=generations,
            publications=publications,
            runs=tuple(sorted(self._book_runs(entry.id, preserve_run))),
            assets=tuple(sorted(assets)),
            current_sha256=hash_file(pointer)[0] if pointer.exists() else None,
            download=download,
            visible=evidence,
            preserve_run=preserve_run,
        )

    def delete_selected(self, entries: list[LibraryEntry], *, preserve_run: str | None = None) -> int:
        """Freeze each book's deletion scope before removing any of its files."""
        self._require()
        self._check_orphan_writers()
        for entry in entries:
            path = safe_path(self.root, f"deletions/{entry.id}.json")
            if path.exists():
                self._finish_deletion(path)
            intent = self._prepare_deletion(entry, preserve_run)
            write_json(path, intent.model_dump(mode="json"))
            self.fault_hook("deletion_prepared")
            self._finish_deletion(path)
        return len(entries)

    def _finish_deletion(self, path: Path):
        """Replay a frozen deletion, never a fresh 'delete book' command."""
        self._require()
        safe_path(self.root, path.relative_to(self.root).as_posix())
        intent = DeletionIntent.model_validate_json(path.read_bytes())
        book_id = intent.book_id
        if path.stem != book_id:
            raise IntegrityFailure("Deletion intent identity mismatch")
        directory = safe_path(self.root, f"books/{book_id}")
        generations = (
            {identifier(item.name) for item in (directory / "generations").iterdir() if item.is_dir()}
            if (directory / "generations").exists()
            else set()
        )
        pointer = safe_path(directory, "CURRENT")
        pointer_changed = pointer.exists() and hash_file(pointer)[0] != intent.current_sha256
        new_runs = self._book_runs(book_id, intent.preserve_run) - set(intent.runs)
        if generations - set(intent.generations) or pointer_changed or new_runs:
            self.warnings.append("Pending deletion superseded by newer book work; newer files preserved")
            remove_file(path)
            return
        if intent.download and intent.visible:
            visible = self._visible_path(intent.download)
            if visible.exists():
                if hash_file(visible) == (intent.visible.sha256, intent.visible.size):
                    remove_file(visible)
                else:
                    self.warnings.append("Changed visible audiobook preserved during deletion recovery")
        if directory.exists():
            shutil.rmtree(directory)
            sync_directory(directory.parent)
        self.fault_hook("deletion_files_removed")
        for run_id in intent.runs:
            stage = safe_path(self.root, f"staging/{run_id}/{book_id}")
            if stage.exists():
                shutil.rmtree(stage)
                sync_directory(stage.parent)
        # Only publication intents frozen into this deletion may be removed.
        for generation in intent.publications:
            remove_file(safe_path(self.root, f"publications/{generation}.json"))
        with self.db:
            for table in ("associations", "generations"):
                self.db.execute(f"DELETE FROM {table} WHERE book=?", (book_id,))
            for run_id in intent.runs:
                for table in ("run_sources", "run_covers", "run_generations"):
                    self.db.execute(f"DELETE FROM {table} WHERE book=? AND run=?", (book_id, run_id))
                if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='work_jobs'").fetchone():
                    self.db.execute("DELETE FROM work_jobs WHERE book_id=? AND run_id=?", (book_id, run_id))
                run = self.load_run(run_id)
                books = [book for book in run["books"] if book["id"] != book_id]
                settings = dict(run["settings"])
                if "entries" in settings:
                    settings["entries"] = [entry for entry in settings["entries"] if entry["id"] != book_id]
                status = run["status"] if books or settings.get("entries") else "Abandoned"
                self.db.execute(
                    "UPDATE runs SET snapshot=?,status=? WHERE id=?",
                    (json.dumps({"books": books, "settings": settings}), status, run_id),
                )
            for generation in intent.publications:
                self.db.execute("DELETE FROM publication_intents WHERE id=?", (generation,))
        self.fault_hook("deletion_database_updated")
        links = self._download_links()
        if intent.download and links.get(book_id) == intent.download:
            del links[book_id]
            self._save_download_links(links)
        self._reclaim_deleted_assets(set(intent.assets))
        remove_file(path)

    def _reclaim_deleted_assets(self, candidates: set[str]):
        """Preserve shared or unknown references when reclaiming deleted captures."""
        referenced = {row["sha"] for row in self.db.execute("SELECT sha FROM associations")}
        for table in ("run_sources", "run_covers"):
            referenced.update(
                json.loads(row["value"])["sha256"] for row in self.db.execute(f"SELECT value FROM {table}")
            )
        for path in (self.root / "books").glob("*/generations/*/manifest.json"):
            try:
                referenced.update(asset.sha256 for asset in read_manifest(path).assets)
            except IntegrityFailure:
                return  # Unknown references: retain all candidates until repair.
        with self.db:
            for sha in candidates - referenced:
                remove_file(safe_path(self.root, f"objects/{sha[:2]}/{sha}"))
                self.db.execute("DELETE FROM pins WHERE sha=?", (sha,))
                self.db.execute("DELETE FROM assets WHERE sha=?", (sha,))
