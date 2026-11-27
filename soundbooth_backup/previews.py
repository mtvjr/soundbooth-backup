"""Credential-free, persistent metadata and artwork for every library purchase."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

from .filesystem import safe_path, write_bytes, write_json, hash_file
from .layout import BackupLayout
from .models import Book, LibraryEntry

MAX_COVER_BYTES = 8 * 1024**2


@dataclass(frozen=True)
class Preview:
    book: Book
    cover: bytes = b""
    cover_pending: bool = False
    synopsis_state: str = "unattempted"


class PreviewCache:
    def __init__(self, root: Path):
        self.root = BackupLayout(root).storage_root

    def read(self, entry: LibraryEntry, *, backup: Path | None = None) -> Preview | None:
        metadata = safe_path(self.root, f"previews/{entry.id}/metadata.json")
        try:
            value = json.loads(metadata.read_text(encoding="utf-8"))
            if value["entry"] != entry.model_dump(mode="json"):
                return None
            if backup is not None and value.get("backup_sha256") != hash_file(backup)[0]:
                return None
            book = Book.model_validate(value["book"])
            if book.id != entry.id:
                return None
            state = value.get("synopsis_state", "unattempted")
            if state not in {"unattempted", "found", "absent", "unavailable"}:
                return None
            cover = b""
            if value["cover_sha256"]:
                path = safe_path(self.root, f"previews/{entry.id}/cover")
                try:
                    if path.stat().st_size > MAX_COVER_BYTES:
                        return Preview(book, cover_pending=True, synopsis_state=state)
                    cover = path.read_bytes()
                except FileNotFoundError:
                    return Preview(book, cover_pending=True, synopsis_state=state)
                if hashlib.sha256(cover).hexdigest() != value["cover_sha256"]:
                    return Preview(book, cover_pending=True, synopsis_state=state)
            return Preview(book, cover, value.get("cover_pending", False), state)
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def save(self, entry: LibraryEntry, preview: Preview, *, backup: Path | None = None):
        if len(preview.cover) > MAX_COVER_BYTES:
            raise ValueError("Preview artwork exceeds the size limit")
        if preview.cover:
            write_bytes(safe_path(self.root, f"previews/{entry.id}/cover"), preview.cover)
        write_json(
            safe_path(self.root, f"previews/{entry.id}/metadata.json"),
            {
                "entry": entry.model_dump(mode="json"),
                "book": preview.book.model_dump(mode="json"),
                "cover_sha256": hashlib.sha256(preview.cover).hexdigest() if preview.cover else None,
                "cover_pending": preview.cover_pending,
                "synopsis_state": preview.synopsis_state,
                "backup_sha256": hash_file(backup)[0] if backup else None,
            },
        )
