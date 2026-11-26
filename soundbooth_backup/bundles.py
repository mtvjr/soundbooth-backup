"""Self-contained portable exports from an owned managed generation."""

from contextlib import nullcontext
from pathlib import Path
import uuid
from .errors import StorageFailure
from .filesystem import (
    FileChecks,
    safe_path,
    ensure_directory,
    copy_file,
    write_json,
    sync_directory,
    install_without_replacement,
)
from .manifests import manifest_path, read_manifest, managed_root, resolve_record, verify_files
from .storage import Store
from .models import Asset
from .records import Manifest


def export_bundle(manifest_file: Path, destination: Path) -> Path:
    path = manifest_path(manifest_file)
    manifest = read_manifest(path)
    root = managed_root(path, manifest) if manifest.representation == "managed" else None
    ownership = Store.from_storage(root).lock(exclusive=False) if root else nullcontext()
    with ownership:
        checks = FileChecks()
        manifest = verify_files(path, check=checks.check)
        destination = Path(destination).absolute()
        safe_path(destination.parent, destination.name)
        if root and destination.resolve().is_relative_to(root.resolve()):
            raise StorageFailure("Export destination must be outside the managed root")
        if destination.exists():
            raise StorageFailure("Export destination already exists")
        ensure_directory(destination.parent)
        temporary = destination.with_name("." + destination.name + "." + uuid.uuid4().hex + ".tmp")
        ensure_directory(temporary)
        exported_assets = tuple(
            Asset.model_validate({**asset.model_dump(), "relative_path": f"assets/{asset.sha256}"})
            for asset in manifest.assets
        )
        output = Manifest.model_validate(
            {
                **manifest.model_dump(),
                "representation": "portable",
                "sources": exported_assets[: len(manifest.sources)],
                "cover": exported_assets[-1] if manifest.cover else None,
            }
        )
        for original, exported in zip(manifest.assets, output.assets, strict=True):
            source = resolve_record(path, manifest, original)
            target = safe_path(temporary, exported.relative_path)
            if not target.exists():
                copy_file(source, target)
            checks.check(target, exported)
        copy_file(path.parent / "audiobook.m4b", temporary / "audiobook.m4b")
        write_json(temporary / "manifest.json", output.model_dump(mode="json", by_alias=True))
        verify_files(temporary, check=checks.check)
        sync_directory(temporary)
        # An empty directory is also an existing destination. The platform
        # primitive atomically rejects it rather than replacing a placeholder.
        install_without_replacement(temporary, destination)
        sync_directory(destination.parent)
        return destination
