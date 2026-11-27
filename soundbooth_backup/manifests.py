"""Load typed manifests and enforce their filesystem trust boundary."""

from __future__ import annotations
from collections.abc import Callable
from pathlib import Path

from .errors import IntegrityFailure
from .layout import BackupLayout
from .downloads import read_download_links, download_path
from .models import Asset
from .records import AudioRecord, Manifest
from .filesystem import safe_path, check_file


def manifest_path(path):
    path = Path(path).absolute()
    return path / "manifest.json" if path.is_dir() else path


def read_manifest(path: Path) -> Manifest:
    path = manifest_path(path)
    safe_path(path.parent, path.name)
    try:
        manifest = Manifest.model_validate_json(path.read_bytes())
        for asset in manifest.assets:
            resolve_record(path, manifest, asset)
        if manifest.representation == "managed":
            managed_root(path, manifest)
        return manifest
    except (ValueError, TypeError, OSError) as exc:
        raise IntegrityFailure("Invalid or unreadable manifest") from exc


def managed_root(path, manifest: Manifest):
    layout = BackupLayout.from_manifest(path)
    if path.parent.name != manifest.book.id:
        raise IntegrityFailure("Managed manifest is outside its declared layout")
    root = layout.storage_root
    safe_path(root, path.relative_to(root).as_posix())
    return root


def resolve_record(path: Path, manifest: Manifest, asset: Asset) -> Path:
    path = manifest_path(path)
    if manifest.representation == "managed":
        expected = f"objects/{asset.sha256[:2]}/{asset.sha256}"
        if asset.relative_path != expected:
            raise IntegrityFailure("Invalid managed object path")
        return safe_path(managed_root(path, manifest), expected)
    if not asset.relative_path.startswith("assets/"):
        raise IntegrityFailure("Invalid portable asset path")
    return safe_path(path.parent, asset.relative_path)


def resolve_asset(manifest_file: Path, asset: Asset) -> Path:
    path = manifest_path(manifest_file)
    manifest = read_manifest(path)
    if asset not in manifest.assets:
        raise IntegrityFailure("Asset is not declared by manifest")
    return resolve_record(path, manifest, asset)


def resolve_audio(path: Path, manifest: Manifest | None = None) -> Path:
    """Resolve the sole finished file; book directories contain metadata only."""
    path = manifest_path(path)
    manifest = manifest if manifest is not None else read_manifest(path)
    if manifest.representation == "portable":
        return safe_path(path.parent, "audiobook.m4b")
    managed_root(path, manifest)
    layout = BackupLayout.from_manifest(path)
    record = read_download_links(layout).get(manifest.book.id)
    if record is None:
        raise IntegrityFailure("Finished audiobook is not linked; reconcile the download folder")
    if (record.sha256, record.size) != (manifest.audio.sha256, manifest.audio.size):
        raise IntegrityFailure("Audiobook index differs from its manifest")
    return download_path(layout, record)


def verify_audiobook(
    manifest_file: Path, *, check: Callable[[Path, Asset | AudioRecord], None] | None = None
) -> Manifest:
    """Check the finished audiobook independently of source caches."""
    path = manifest_path(manifest_file)
    manifest = read_manifest(path)
    (check or check_file)(resolve_audio(path, manifest), manifest.audio)
    return manifest


def verify_files(
    manifest_file: Path, *, check: Callable[[Path, Asset | AudioRecord], None] | None = None
) -> Manifest:
    path = manifest_path(manifest_file)
    manifest = read_manifest(path)
    check = check or check_file
    for asset in manifest.assets:
        check(resolve_record(path, manifest, asset), asset)
    check(resolve_audio(path, manifest), manifest.audio)
    return manifest
