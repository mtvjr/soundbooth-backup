"""Manifest validation and asset resolution, independent of SQLite."""

from __future__ import annotations
from collections.abc import Callable, Mapping
from typing import Any
import json
from pathlib import Path
import re
from .errors import IntegrityFailure
from .layout import BackupLayout
from .models import Asset, Book, fingerprint, identifier
from .records import Manifest
from .filesystem import safe_path, check_file


def manifest_path(path):
    path = Path(path).absolute()
    return path / "manifest.json" if path.is_dir() else path


def read_manifest(path: Path) -> Manifest:
    path = manifest_path(path)
    safe_path(path.parent, path.name)
    try:
        value = json.loads(path.read_text("utf-8"))
        if value["schema"] != 1 or value["representation"] not in ("managed", "portable"):
            raise ValueError("Unsupported manifest")
        book = Book.from_dict(value["book"])
        identifier(value["generation_id"])
        identifier(value["run_id"])
        if len(value["sources"]) != len(book.chapters):
            raise ValueError("Incomplete chapter inventory")
        for chapter, source in zip(book.chapters, value["sources"], strict=True):
            asset = Asset.from_dict(source)
            if asset.kind != "source" or asset.source_key != chapter.source_key:
                raise ValueError("Invalid chapter association")
            if (
                type(asset.frames) is not int
                or asset.frames <= 0
                or asset.normalization != value["normalization"]
            ):
                raise ValueError("Missing source verification evidence")
        if (
            not isinstance(value["settings"], dict)
            or not isinstance(value["normalization"], str)
            or not value["normalization"]
        ):
            raise ValueError("Invalid build settings")
        if value["previous_generation"] is not None:
            identifier(value["previous_generation"])
        if value["cover"] is not None and Asset.from_dict(value["cover"]).kind != "cover":
            raise ValueError("Invalid artwork")
        if book.cover_required and value["cover"] is None:
            raise ValueError("Required cover absent")
        audio = value["audio"]
        if (
            audio["path"] != "audiobook.m4b"
            or not re.fullmatch("[a-f0-9]{64}", audio["sha256"])
            or not isinstance(audio["size"], int)
            or audio["size"] <= 0
        ):
            raise ValueError("Invalid audiobook record")
        if value["build_fingerprint"] != build_fingerprint(value):
            raise ValueError("Manifest build fingerprint mismatch")
        if value["representation"] == "managed":
            managed_root(path, value)
        for record in [*value["sources"], *([value["cover"]] if value["cover"] else [])]:
            resolve_record(path, value, record)
        return value
    except (ValueError, TypeError, KeyError, OSError) as exc:
        raise IntegrityFailure("Invalid or unreadable manifest") from exc


def build_fingerprint(value):
    return fingerprint(
        {
            "book": value["book"],
            "sources": [x["sha256"] for x in value["sources"]],
            "cover": value["cover"]["sha256"] if value["cover"] else None,
            "settings": value["settings"],
            "normalization": value["normalization"],
        }
    )


def managed_root(path, manifest):
    layout = BackupLayout.from_manifest(path)
    if (
        path.parent.name != manifest["generation_id"]
        or path.parent.parent.parent.name != manifest["book"]["id"]
    ):
        raise IntegrityFailure("Managed manifest is outside its declared layout")
    root = layout.storage_root
    safe_path(root, path.relative_to(root).as_posix())
    return root


def resolve_record(path, manifest, record):
    asset = Asset.from_dict(record)
    if manifest["representation"] == "managed":
        expected = f"objects/{asset.sha256[:2]}/{asset.sha256}"
        if asset.relative_path != expected:
            raise IntegrityFailure("Invalid managed object path")
        return safe_path(managed_root(path, manifest), expected)
    if not asset.relative_path.startswith("assets/"):
        raise IntegrityFailure("Invalid portable asset path")
    return safe_path(path.parent, asset.relative_path)


def resolve_asset(manifest_file: Path, asset_dict: dict) -> Path:
    path = manifest_path(manifest_file)
    manifest = read_manifest(path)
    if asset_dict not in [*manifest["sources"], manifest["cover"]]:
        raise IntegrityFailure("Asset is not declared by manifest")
    return resolve_record(path, manifest, asset_dict)


def verify_audiobook(
    manifest_file: Path, *, check: Callable[[Path, Mapping[str, Any]], None] | None = None
) -> Manifest:
    """Trust a previously validated audiobook by its saved checksum, independent of source caches."""
    path = manifest_path(manifest_file)
    value = read_manifest(path)
    (check or check_file)(safe_path(path.parent, value["audio"]["path"]), value["audio"])
    return value


def verify_files(
    manifest_file: Path, *, check: Callable[[Path, Mapping[str, Any]], None] | None = None
) -> Manifest:
    path = manifest_path(manifest_file)
    value = read_manifest(path)
    check = check or check_file
    for record in [*value["sources"], *([value["cover"]] if value["cover"] else [])]:
        check(resolve_record(path, value, record), record)
    check(safe_path(path.parent, value["audio"]["path"]), value["audio"])
    return value
