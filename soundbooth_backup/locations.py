"""Shared ownership for CLI and desktop operations on saved generations."""

from contextlib import nullcontext
from pathlib import Path

from .storage import Store
from .manifests import read_manifest
from .layout import BackupLayout


def manifest_path(path: Path) -> Path:
    return path / "manifest.json" if path.is_dir() else path


def manifest_ownership(path: Path, owned_root: Path | None = None):
    path = manifest_path(path)
    manifest = read_manifest(path)
    if manifest["representation"] == "portable":
        return nullcontext()
    layout = BackupLayout.from_manifest(path)
    if owned_root and layout.storage_root.resolve() == owned_root.resolve():
        return nullcontext()
    return Store(layout.download_root).lock(exclusive=False)
