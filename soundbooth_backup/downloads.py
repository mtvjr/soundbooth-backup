"""Book-to-audiobook locations inside a managed download folder."""

import json
from pathlib import Path

from .checkpoints import DownloadRecord
from .errors import IntegrityFailure
from .filesystem import safe_path
from .layout import BackupLayout
from .models import identifier


def download_path(layout: BackupLayout, record: DownloadRecord) -> Path:
    path = safe_path(layout.download_root, record.filename)
    if path.parent != layout.download_root:
        raise IntegrityFailure("Invalid audiobook filename")
    return path


def read_download_links(layout: BackupLayout) -> dict[str, DownloadRecord]:
    path = safe_path(layout.storage_root, "downloads.json")
    if not path.exists():
        return {}
    try:
        values = json.loads(path.read_text("utf-8"))
        if not isinstance(values, dict):
            raise ValueError("Expected an audiobook index")
        records = {identifier(key): DownloadRecord.model_validate(value) for key, value in values.items()}
        for record in records.values():
            download_path(layout, record)
        return records
    except (ValueError, TypeError) as error:
        raise IntegrityFailure("Invalid audiobook index") from error
