"""Self-contained portable exports from an owned managed generation."""

from contextlib import nullcontext
import json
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


def export_bundle(manifest_file: Path, destination: Path) -> Path:
    path = manifest_path(manifest_file)
    manifest = read_manifest(path)
    root = managed_root(path, manifest) if manifest["representation"] == "managed" else None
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
        output = json.loads(json.dumps(manifest))
        output["representation"] = "portable"
        for record in [*output["sources"], *([output["cover"]] if output["cover"] else [])]:
            source = resolve_record(path, manifest, record)
            record["relative_path"] = f"assets/{record['sha256']}"
            target = safe_path(temporary, record["relative_path"])
            if not target.exists():
                copy_file(source, target)
            checks.check(target, record)
        copy_file(path.parent / "audiobook.m4b", temporary / "audiobook.m4b")
        write_json(temporary / "manifest.json", output)
        verify_files(temporary, check=checks.check)
        sync_directory(temporary)
        # An empty directory is also an existing destination. The platform
        # primitive atomically rejects it rather than replacing a placeholder.
        install_without_replacement(temporary, destination)
        sync_directory(destination.parent)
        return destination
