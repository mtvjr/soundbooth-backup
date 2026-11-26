"""Explicit user-requested removal of backups and disposable working files."""

import json
import shutil

from .errors import StorageFailure
from .filesystem import remove_file, safe_path, write_json
from .manifests import read_manifest, resolve_asset
from .models import Book, identifier
from .previews import Preview, PreviewCache


def _clear_working_directory(root, directory) -> int:
    count = 0
    for path in sorted(directory.rglob("*"), key=lambda path: len(path.parts), reverse=True):
        safe_path(root, path.relative_to(root).as_posix())
        if path.is_dir():
            if not any(path.iterdir()):
                path.rmdir()
        elif path.name != ".audio-writer.lock":
            remove_file(path)
            count += 1
    return count


def clear_cache(store) -> int:
    """Discard disposable work and finished books' chapter cache; retain covers and metadata."""
    store._require()
    store._check_orphan_writers()
    if any(list((store.root / name).glob("*.json")) for name in ("adoptions", "publications")):
        raise StorageFailure("Recover unfinished file transactions before clearing cache")
    count = _clear_working_directory(store.root, store.root / "staging")
    for directory in (store.root / "books").iterdir():
        if directory.is_dir() and store.current(directory.name):
            count += reclaim_originals(store, directory.name)
    return count


def clear_book_cache(root, run_id: str, book_id: str) -> int:
    """After publication, remove only this book's temporary working files."""
    directory = safe_path(root, f"staging/{identifier(run_id)}/{identifier(book_id)}")
    return _clear_working_directory(root, directory)


def reclaim_originals(store, book_id: str) -> int:
    """Release chapter bytes only after completion, preserving unfinished work's inputs."""
    if store.current(book_id) is None:
        return 0
    protected: set[str] = set()
    for run in store.list_runs():
        if run["status"] not in ("Active", "Resumable"):
            continue
        selected = {book["id"] for book in run["books"]}
        selected.update(entry["id"] for entry in run["settings"].get("entries", []))
        for pending_book in selected:
            if store.completed_generation(run["id"], pending_book) is not None:
                continue
            protected.update(
                row["sha"]
                for row in store.db.execute("SELECT sha FROM associations WHERE book=?", (pending_book,))
            )
            protected.update(
                json.loads(row["value"])["sha256"]
                for row in store.db.execute(
                    "SELECT value FROM run_sources WHERE run=? AND book=?", (run["id"], pending_book)
                )
            )
    candidates: set[str] = set()
    for path in (store.root / "books" / identifier(book_id)).glob("generations/*/manifest.json"):
        candidates.update(record["sha256"] for record in read_manifest(path)["sources"])
    count = 0
    for sha in candidates - protected:
        path = safe_path(store.root, f"objects/{sha[:2]}/{sha}")
        if path.exists():
            remove_file(path)
            count += 1
    return count


def delete_selected(store, entries, *, preserve_run: str | None = None) -> int:
    """Remove selected backup captures while preserving the purchased library."""
    store._require()
    store._check_orphan_writers()
    ids = {identifier(entry.id) for entry in entries}
    candidates: set[str] = set()
    for entry in entries:
        for table in ("associations", "run_sources", "run_covers"):
            candidates.update(
                json.loads(row["value"])["sha256"]
                for row in store.db.execute(f"SELECT value FROM {table} WHERE book=?", (entry.id,))
            )
        current = store.current(entry.id)
        if current:
            manifest = read_manifest(current)
            if PreviewCache(store.download_root).read(entry) is None:
                cover = manifest["cover"]
                artwork = resolve_asset(current, cover).read_bytes() if cover else b""
                PreviewCache(store.download_root).save(
                    entry, Preview(Book.from_dict(manifest["book"]), artwork)
                )
            remove_file(store.visible_audiobook(current))
        directory = safe_path(store.root, f"books/{entry.id}")
        for path in directory.glob("generations/*/manifest.json"):
            value = read_manifest(path)
            candidates.update(record["sha256"] for record in value["sources"])
            if value["cover"]:
                candidates.add(value["cover"]["sha256"])
        if directory.exists():
            shutil.rmtree(directory)
    with store.db:
        for book_id in ids:
            for table in ("associations", "generations"):
                store.db.execute(f"DELETE FROM {table} WHERE book=?", (book_id,))
            for table in ("run_sources", "run_covers", "run_generations"):
                store.db.execute(
                    f"DELETE FROM {table} WHERE book=? AND run!=?", (book_id, preserve_run or "")
                )
            if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='work_jobs'").fetchone():
                store.db.execute(
                    "DELETE FROM work_jobs WHERE book_id=? AND run_id!=?", (book_id, preserve_run or "")
                )
            for path in (store.root / "staging").glob(f"*/{book_id}"):
                safe_path(store.root, path.relative_to(store.root).as_posix())
                if path.parent.name != preserve_run:
                    shutil.rmtree(path)
        for row in store.db.execute("SELECT id,value FROM publication_intents").fetchall():
            if json.loads(row["value"])["book"] in ids:
                store.db.execute("DELETE FROM publication_intents WHERE id=?", (row["id"],))
        for run in store.list_runs():
            if run["id"] == preserve_run:
                continue
            books = [book for book in run["books"] if book["id"] not in ids]
            settings = dict(run["settings"])
            if "entries" in settings:
                settings["entries"] = [entry for entry in settings["entries"] if entry["id"] not in ids]
            if books != run["books"] or settings != run["settings"]:
                status = run["status"] if books or settings.get("entries") else "Abandoned"
                store.db.execute(
                    "UPDATE runs SET snapshot=?,status=? WHERE id=?",
                    (json.dumps({"books": books, "settings": settings}), status, run["id"]),
                )
        # Captures shared with other books remain available to those books.
        referenced = {row["sha"] for row in store.db.execute("SELECT sha FROM associations")}
        for table in ("run_sources", "run_covers"):
            referenced.update(
                json.loads(row["value"])["sha256"] for row in store.db.execute(f"SELECT value FROM {table}")
            )
        for path in (store.root / "books").glob("*/generations/*/manifest.json"):
            value = read_manifest(path)
            referenced.update(record["sha256"] for record in value["sources"])
            if value["cover"]:
                referenced.add(value["cover"]["sha256"])
        for sha in candidates - referenced:
            remove_file(safe_path(store.root, f"objects/{sha[:2]}/{sha}"))
            store.db.execute("DELETE FROM pins WHERE sha=?", (sha,))
            store.db.execute("DELETE FROM assets WHERE sha=?", (sha,))
    index = safe_path(store.root, "downloads.json")
    if index.exists():
        links = json.loads(index.read_text(encoding="utf-8"))
        write_json(index, {key: value for key, value in links.items() if key not in ids})
    return len(ids)


def prepare_fresh_backup(store, entry, run_id: str, *, replace_backup: bool) -> int:
    """A per-book preflight task; it never touches the replacement's task graph."""
    if replace_backup:
        count = delete_selected(store, [entry], preserve_run=run_id)
    else:
        count = reclaim_originals(store, entry.id)
        with store.db:
            store.db.execute("DELETE FROM associations WHERE book=?", (entry.id,))
    for path in (store.root / "staging").glob(f"*/{identifier(entry.id)}"):
        if path.parent.name != run_id:
            count += _clear_working_directory(store.root, path)
    return count
