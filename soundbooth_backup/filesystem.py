"""Durable file operations and ownership-scoped checksum evidence."""

from __future__ import annotations
from typing import Protocol
import ctypes
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sys
import threading
import uuid

from pathvalidate import ValidationError, validate_filename
from .errors import IntegrityFailure, StorageFailure
from .platform import full_sync, move_windows


def sync_file(fd):
    os.fsync(fd)
    full_sync(fd)


def sync_directory(path):
    # Windows has no directory-fsync equivalent. File flushes and write-through
    # moves provide the available persistence guarantees on local volumes.
    if sys.platform == "win32":
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def ensure_directory(path):
    if path.exists():
        if path.is_symlink() or not path.is_dir():
            raise IntegrityFailure("Unsafe storage directory")
        return
    ensure_directory(path.parent)
    path.mkdir()
    sync_directory(path.parent)


def safe_path(base: Path, relative: str) -> Path:
    p = PurePosixPath(relative)
    if (
        not isinstance(relative, str)
        or not relative
        or p.is_absolute()
        or any(x in ("", ".", "..") for x in relative.split("/"))
        or "\\" in relative
    ):
        raise IntegrityFailure("Unsafe relative path")
    try:
        for component in p.parts:
            validate_filename(component, platform="universal", fs_encoding="utf-8")
    except ValidationError as exc:
        raise IntegrityFailure("Unsafe relative path") from exc
    base = base.absolute()
    # Ancestors outside this trust boundary may include OS aliases such as
    # macOS /var -> /private/var. Reject links at and inside the owned boundary.
    if base.is_symlink():
        raise IntegrityFailure("Symlinks are not accepted in backup paths")
    current = base
    for component in p.parts:
        current = current / component
        if current.is_symlink():
            raise IntegrityFailure("Symlinks are not accepted in backup paths")
    return current


def hash_file(path: Path) -> tuple[str, int]:
    if path.is_symlink() or not path.is_file():
        raise IntegrityFailure("Required backup file is missing or unsafe")
    h, size = hashlib.sha256(), 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
            size += len(block)
    return h.hexdigest(), size


class ChecksumEvidence(Protocol):
    @property
    def sha256(self) -> str: ...

    @property
    def size(self) -> int: ...


def check_file(path, record: ChecksumEvidence):
    if hash_file(path) != (record.sha256, record.size):
        raise IntegrityFailure("Backup checksum or size mismatch")


class FileChecks:
    """Reuse checksum evidence for unchanged files during one owned operation.

    Verification workers may share this read-only filesystem service. A new
    ownership scope discards evidence, and file edits invalidate it immediately.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._checked: dict[Path, tuple[tuple[int, ...], tuple[str, int]]] = {}

    def clear(self):
        with self._lock:
            self._checked.clear()

    def check(self, path: Path, record: ChecksumEvidence):
        with self._lock:
            if path.is_symlink() or not path.is_file():
                raise IntegrityFailure("Required backup file is missing or unsafe")
            info = path.stat()
            stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            prior = self._checked.get(path)
            digest = prior[1] if prior and prior[0] == stamp else hash_file(path)
            if digest != (record.sha256, record.size):
                raise IntegrityFailure("Backup checksum or size mismatch")
            self._checked[path] = (stamp, digest)


def write_bytes(path, data):
    ensure_directory(path.parent)
    temporary = path.with_name("." + path.name + "." + uuid.uuid4().hex + ".tmp")
    with temporary.open("xb") as stream:
        stream.write(data)
        stream.flush()
        sync_file(stream.fileno())
    replace_file(temporary, path)
    sync_directory(path.parent)


def write_json(path, value):
    write_bytes(
        path,
        json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
        + b"\n",
    )


def remove_file(path):
    if path.exists():
        path.unlink()
        sync_directory(path.parent)


def copy_file(source, target):
    ensure_directory(target.parent)
    with source.open("rb") as src, target.open("xb") as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)
        dst.flush()
        sync_file(dst.fileno())
    sync_directory(target.parent)


def replace_file(source, destination):
    if sys.platform == "win32":
        move_windows(source, destination, replace=True)
    else:
        os.replace(source, destination)


def install_without_replacement(source, destination):
    if sys.platform == "win32":
        move_windows(source, destination, replace=False)
    else:
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform == "darwin":
            result = libc.renamex_np(os.fsencode(source), os.fsencode(destination), 4)  # RENAME_EXCL
        elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
            result = libc.renameat2(-100, os.fsencode(source), -100, os.fsencode(destination), 1)
        else:
            raise StorageFailure("Atomic no-replace rename is unsupported")
        if result:
            error = ctypes.get_errno()
            raise StorageFailure(f"Cannot install path without replacement (errno {error})")
