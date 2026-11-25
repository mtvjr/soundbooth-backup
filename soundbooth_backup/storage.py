"""Owned storage transactions, publication, recovery, and retention."""

from __future__ import annotations
from contextlib import contextmanager
from collections.abc import Iterator
from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
import unicodedata
import uuid
from .errors import IntegrityFailure, OwnershipError, StorageFailure
from .models import Asset, Book, identifier
from .layout import BackupLayout
from .records import Manifest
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
from .manifests import read_manifest, verify_files, verify_audiobook, build_fingerprint, managed_root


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
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise OwnershipError("Backup root is in use by another operation") from exc
            self._owned, self._exclusive = True, exclusive
            if exclusive:
                self.initialize()
            yield self
        finally:
            if self._connection is not None:
                self._connection.close()
                self._connection = None
            self._owned = self._exclusive = False
            self.file_checks.clear()
            fcntl.flock(fd, fcntl.LOCK_UN)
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
        for name in ("books", "objects", "staging", "adoptions", "publications", "quarantine"):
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
            fd = os.open(path, os.O_RDONLY)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise OwnershipError(
                        "An orphan audio writer is still active; root mutation is blocked"
                    ) from exc
            finally:
                os.close(fd)

    def create_run(self, books: list[Book], settings: dict) -> str:
        self._require()
        run = uuid.uuid4().hex
        snapshot = {"books": [b.to_dict() for b in books], "settings": settings}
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
        children = []
        for book_ids in (selected_ids, all_ids - selected_ids):
            settings = dict(saved["settings"])
            if "options" in settings:
                settings["options"] = {
                    key: value
                    for key, value in settings["options"].items()
                    if key not in ("no_cover", "refresh_sources", "replace_backups")
                }
            settings["entries"] = [entry for entry in entries if entry["id"] in book_ids]
            books = [Book.from_dict(value) for value in saved["books"] if value["id"] in book_ids]
            child = self.create_run(books, settings)
            children.append(child)
            with self.db:
                for book_id in book_ids:
                    for table, columns in (
                        ("run_sources", "book,source_key,value"),
                        ("run_covers", "book,value"),
                    ):
                        self.db.execute(
                            f"INSERT INTO {table}(run,{columns}) SELECT ?,{columns} FROM {table} WHERE run=? AND book=?",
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
                            """INSERT INTO work_jobs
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
                                """INSERT INTO work_jobs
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
        return children[0]

    def save_frozen_books(self, run_id, books):
        """Save the entire frozen list and pin any already associated originals."""
        self._require()
        run = self.load_run(run_id)
        if run["status"] not in ("Active", "Resumable"):
            raise StorageFailure("Cannot change an ended run")
        old = {b["id"]: b for b in run["books"]}
        for book in books:
            if book.id in old and old[book.id] != book.to_dict():
                raise IntegrityFailure("Cannot modify a frozen book snapshot")
        if not set(old).issubset({b.id for b in books}):
            raise IntegrityFailure("Cannot discard a frozen book snapshot")
        snapshot = {"books": [b.to_dict() for b in books], "settings": run["settings"]}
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
            self.file_checks.check(self.asset_path(asset), asset.to_dict())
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
        size = sum(Asset.from_dict(json.loads(raw)).size for _, raw in rows)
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
        asset = Asset.from_dict(json.loads(row["value"]))
        if not self.asset_path(asset).exists():
            return None
        self.file_checks.check(self.asset_path(asset), asset.to_dict())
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
        asset = Asset.from_dict(json.loads(row["value"]))
        if not self.asset_path(asset).exists():
            return None
        self.file_checks.check(self.asset_path(asset), asset.to_dict())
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
        asset = Asset.from_dict(json.loads(row["value"]))
        if asset.kind != "source" or asset.source_key != chapter.source_key:
            raise IntegrityFailure("Captured source association mismatch")
        if not self.asset_path(asset).exists():
            return None
        self.file_checks.check(self.asset_path(asset), asset.to_dict())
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
            (run_id, book_id, asset.source_key, json.dumps(asset.to_dict())),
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
        self.file_checks.check(self.asset_path(asset), asset.to_dict())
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
            sha,
            size,
            f"objects/{sha[:2]}/{sha}",
            kind,
            evidence.frames if evidence else None,
            evidence.normalization if evidence else None,
            chapter.source_key if chapter else source_key,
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
            "chapter": chapter.to_dict() if chapter else None,
            "run": run_id,
            "asset": asset.to_dict(),
            "scratch": path.relative_to(self.root).as_posix(),
        }
        with path.open("rb") as stream:
            sync_file(stream.fileno())
        sync_directory(path.parent)
        write_json(self.root / "adoptions" / (operation + ".json"), journal)
        self.fault_hook("adoption_journal")
        self._finish_adoption(journal)
        return asset

    def _finish_adoption(self, journal):
        asset = Asset.from_dict(journal["asset"])
        scratch = safe_path(self.root, journal["scratch"])
        prefix = f"staging/{identifier(journal['run'])}/{identifier(journal['book'])}/"
        if not journal["scratch"].startswith(prefix):
            raise IntegrityFailure("Invalid journal scratch ownership")
        destination = self.asset_path(asset)
        if destination.exists():
            self.file_checks.check(destination, asset.to_dict())
        elif scratch.exists():
            self.file_checks.check(scratch, asset.to_dict())
            ensure_directory(destination.parent)
            # Both paths are inside this root on the same filesystem. Linking
            # installs exclusively without allocating a second full asset; the
            # owned scratch name is removed only after the database commit.
            # Replay accepts either name after interruption. Never copy here:
            # a second full asset would exceed the transfer's reservation.
            try:
                os.link(scratch, destination, follow_symlinks=False)
            except FileExistsError:
                self.file_checks.check(destination, asset.to_dict())
            sync_directory(destination.parent)
        else:
            self.warnings.append("Adoption candidate missing; run remains resumable")
            return
        self.fault_hook("adoption_object")
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO assets VALUES(?,?)", (asset.sha256, json.dumps(asset.to_dict()))
            )
            if asset.source_key:
                self.db.execute(
                    "INSERT OR REPLACE INTO associations VALUES(?,?,?,?)",
                    (journal["book"], asset.source_key, asset.sha256, json.dumps(asset.to_dict())),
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
                    (journal["run"], journal["book"], json.dumps(asset.to_dict())),
                )
        self.fault_hook("adoption_database")
        remove_file(scratch)
        remove_file(self.root / "adoptions" / (identifier(journal["id"]) + ".json"))
        self.fault_hook("adoption_finished")

    def update_evidence(self, asset, evidence):
        self._require()
        self.file_checks.check(self.asset_path(asset), asset.to_dict())
        updated = replace(asset, frames=evidence.frames, normalization=evidence.normalization)
        with self.db:
            self.db.execute(
                "UPDATE assets SET value=? WHERE sha=?", (json.dumps(updated.to_dict()), asset.sha256)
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
        generation = identifier(manifest["generation_id"])
        if frozen != book.to_dict() or manifest["book"] != frozen:
            raise IntegrityFailure("Reused generation differs from the frozen book")
        if path != self.generation(book.id, generation) or path != self.current_manifest_path(book.id):
            raise IntegrityFailure("Reused generation is not the current managed backup")
        if read_manifest(path) != manifest:
            raise IntegrityFailure("Reused manifest changed after verification")
        with self.db:
            prior = self.db.execute(
                "SELECT generation FROM run_generations WHERE run=? AND book=?", (run_id, book.id)
            ).fetchone()
            if prior and prior[0] != generation:
                raise IntegrityFailure("Run already captured a different completed generation")
            for record in [*manifest["sources"], *([manifest["cover"]] if manifest["cover"] else [])]:
                self.db.execute("INSERT OR IGNORE INTO pins VALUES(?,?)", (run_id, record["sha256"]))
                if record["kind"] == "source":
                    previous = self.db.execute(
                        "SELECT value FROM run_sources WHERE run=? AND book=? AND source_key=?",
                        (run_id, book.id, record["source_key"]),
                    ).fetchone()
                    if previous and json.loads(previous[0])["sha256"] != record["sha256"]:
                        raise IntegrityFailure("Completed generation differs from this run's captured source")
                    self.db.execute(
                        "INSERT OR REPLACE INTO run_sources VALUES(?,?,?,?)",
                        (run_id, book.id, record["source_key"], json.dumps(record)),
                    )
                else:
                    previous = self.db.execute(
                        "SELECT value FROM run_covers WHERE run=? AND book=?", (run_id, book.id)
                    ).fetchone()
                    if previous and json.loads(previous[0])["sha256"] != record["sha256"]:
                        raise IntegrityFailure("Completed generation differs from this run's captured cover")
                    self.db.execute(
                        "INSERT OR REPLACE INTO run_covers VALUES(?,?,?)",
                        (run_id, book.id, json.dumps(record)),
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
            record["source_key"] in captured and captured[record["source_key"]] != record["sha256"]
            for record in manifest["sources"]
        ):
            return False
        return not cover or (
            manifest["cover"] is not None and json.loads(cover[0])["sha256"] == manifest["cover"]["sha256"]
        )

    def completed_generation(self, run_id, book_id) -> Path | None:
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
        current = self.current(book_id)
        if current is not None and read_manifest(current)["run_id"] == run_id:
            candidates.add(current.parent.name)
        if len(candidates) > 1:
            raise IntegrityFailure("Multiple completed generations for one run and book")
        if not candidates:
            return None
        path = self.generation(book_id, candidates.pop())
        manifest = self.verify_audiobook(path)
        if manifest["book"]["id"] != book_id or (manifest["run_id"] != run_id and not reuse):
            raise IntegrityFailure("Completed generation does not match run and book")
        return path

    def publish(
        self,
        book: Book,
        sources: list[Asset],
        cover: Asset | None,
        output: Path,
        settings: dict,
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
        if len(sources) != len(book.chapters):
            raise IntegrityFailure("Cannot publish incomplete sources")
        for chapter, asset in zip(book.chapters, sources, strict=True):
            if (
                asset.source_key != chapter.source_key
                or asset.normalization != normalization
                or not asset.frames
            ):
                raise IntegrityFailure("Source association or normalization evidence mismatch")
        for asset in [*sources, *([cover] if cover else [])]:
            self.file_checks.check(self.asset_path(asset), asset.to_dict())
        if book.cover_required and cover is None:
            raise IntegrityFailure("Cannot publish without required artwork")
        output = Path(output).absolute()
        try:
            rel = output.relative_to(self.stage(run_id, book.id))
        except ValueError as exc:
            raise IntegrityFailure("Audiobook candidate must be in owned staging") from exc
        safe_path(self.stage(run_id, book.id), rel.as_posix())
        sha, size = hash_file(output)
        if output.stat().st_nlink != 1:
            raise IntegrityFailure("Audiobook candidate must not alias another file")
        with output.open("rb") as stream:
            sync_file(stream.fileno())
        generation = uuid.uuid4().hex
        previous = self.current(book.id)
        previous_id = previous.parent.name if previous else None
        staging = self.stage(run_id, book.id) / ("generation-" + generation)
        ensure_directory(staging)
        # Consume the owned candidate, preserving its allocation and keeping
        # published generations on distinct inodes. An interruption before the
        # intent leaves resumable scratch, never a partially current generation.
        install_without_replacement(output, staging / "audiobook.m4b")
        sync_directory(staging)
        sync_directory(output.parent)
        manifest = {
            "schema": 1,
            "representation": "managed",
            "book": book.to_dict(),
            "sources": [a.to_dict() for a in sources],
            "cover": cover.to_dict() if cover else None,
            "audio": {"path": "audiobook.m4b", "sha256": sha, "size": size},
            "settings": settings,
            "normalization": normalization,
            "tools": tool_versions or {},
            "generation_id": generation,
            "run_id": run_id,
            "previous_generation": previous_id,
        }
        manifest["build_fingerprint"] = build_fingerprint(manifest)
        write_json(staging / "manifest.json", manifest)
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
                self.warnings.append("Publication staging missing; run remains resumable")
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
                "INSERT OR REPLACE INTO generations VALUES(?,?,?)", (book, generation, json.dumps(manifest))
            )
            self.db.execute(
                "INSERT OR REPLACE INTO publication_intents VALUES(?,?,?)",
                (generation, json.dumps(intent), "Available"),
            )
        self.fault_hook("publication_available")
        current = self.current(book)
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
        record = manifest["audio"]
        source = path.parent / record["path"]
        self.file_checks.check(source, record)
        index_path = safe_path(self.root, "downloads.json")
        links = json.loads(index_path.read_text("utf-8")) if index_path.exists() else {}
        book_id = manifest["book"]["id"]
        prior = links.get(book_id, {})

        def matches(candidate):
            if (
                candidate.is_symlink()
                or not candidate.is_file()
                or candidate.stat().st_size != record["size"]
            ):
                return False
            try:
                self.file_checks.check(candidate, record)
                return True
            except IntegrityFailure:
                return False

        target = None
        if prior.get("sha256") == record["sha256"] and prior.get("filename"):
            candidate = safe_path(self.download_root, prior["filename"])
            if candidate.parent != self.download_root:
                raise IntegrityFailure("Invalid visible audiobook filename")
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
            book = manifest["book"]
            name = unicodedata.normalize("NFC", f"{book['author'] or 'Unknown author'} - {book['title']}")
            name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", name).strip(" .")
            # Reserve suffix space under common 255-byte filesystem limits.
            name = name.encode("utf-8")[:200].decode("utf-8", errors="ignore").rstrip(" .")
            target = safe_path(self.download_root, name + ".m4b")
            number = 0
            while target.exists() or target.is_symlink():
                number += 1
                target = safe_path(self.download_root, f"{name} [{book_id[:12]}-{number}].m4b")
            candidate = self.visible_copy_directory / "audiobook.tmp"
            remove_file(candidate)
            if shutil.disk_usage(self.download_root).free < record["size"]:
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
            sync_directory(self.root)
            sync_directory(self.download_root)
            self.fault_hook("visible_file_installed")
        links[book_id] = {
            "filename": target.name,
            "generation_id": manifest["generation_id"],
            "sha256": record["sha256"],
            "size": record["size"],
        }
        write_json(index_path, links)
        return target

    def visible_audiobook(self, path: Path) -> Path:
        """Resolve a previously reconciled user copy without trusting its name."""
        self._require(False)
        manifest = read_manifest(path)
        links = json.loads((self.root / "downloads.json").read_text("utf-8"))
        record = links[manifest["book"]["id"]]
        if record["generation_id"] != manifest["generation_id"]:
            raise IntegrityFailure("Visible audiobook belongs to a different generation")
        target = safe_path(self.download_root, record["filename"])
        if target.parent != self.download_root:
            raise IntegrityFailure("Invalid visible audiobook filename")
        self.file_checks.check(target, manifest["audio"])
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
                        Asset.from_dict(value["asset"])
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
                finish(value)
        for path in sorted((self.root / "books").glob("*/generations/*/manifest.json")):
            manifest = self.verify_audiobook(path)
            book = manifest["book"]["id"]
            with self.db:
                self.db.execute(
                    "INSERT OR IGNORE INTO generations VALUES(?,?,?)",
                    (book, manifest["generation_id"], json.dumps(manifest)),
                )
                for record in [*manifest["sources"], *([manifest["cover"]] if manifest["cover"] else [])]:
                    self.db.execute(
                        "INSERT OR IGNORE INTO assets VALUES(?,?)", (record["sha256"], json.dumps(record))
                    )
                    if record["source_key"]:
                        self.db.execute(
                            "INSERT OR IGNORE INTO associations VALUES(?,?,?,?)",
                            (book, record["source_key"], record["sha256"], json.dumps(record)),
                        )
        # A missing CURRENT must never be guessed from generation timestamps.
        for bookdir in (self.root / "books").iterdir():
            if bookdir.is_dir() and any((bookdir / "generations").glob("*/manifest.json")):
                current = self.current(bookdir.name)
                if current is not None:
                    self.expose_audiobook(current)
                else:
                    self.warnings.append("CURRENT missing; explicit repair required")
                    self.db.execute(
                        "INSERT OR REPLACE INTO storage_meta VALUES('cleanup_disabled','missing CURRENT')"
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

    def cleanup(self, apply=False):
        self._require()
        self._check_orphan_writers()
        disabled = self.db.execute("SELECT value FROM storage_meta WHERE key='cleanup_disabled'").fetchone()
        if disabled:
            raise StorageFailure("Cleanup disabled: " + disabled[0])
        if any((self.root / "adoptions").glob("*.json")) or any((self.root / "publications").glob("*.json")):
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
            current = self.current(bookdir.name)
            if current:
                value = read_manifest(current)
                retained.add((bookdir.name, value["generation_id"]))
                if value["previous_generation"]:
                    self.verify_audiobook(self.generation(bookdir.name, value["previous_generation"]))
                    retained.add((bookdir.name, identifier(value["previous_generation"])))
            for path in (bookdir / "generations").glob("*/manifest.json"):
                value = self.verify_audiobook(path)
                if (bookdir.name, value["generation_id"]) in retained:
                    referenced.update(a["sha256"] for a in value["sources"])
                    if value["cover"]:
                        referenced.add(value["cover"]["sha256"])
                else:
                    remove_generations.append(path.parent)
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
