"""The managed layout, shared by storage, ownership, and the desktop view."""

from dataclasses import dataclass
from pathlib import Path

from .errors import IntegrityFailure
from .models import identifier


@dataclass(frozen=True)
class BackupLayout:
    download_root: Path

    def __post_init__(self):
        object.__setattr__(self, "download_root", Path(self.download_root).absolute())

    @property
    def storage_root(self) -> Path:
        return self.download_root / ".soundbooth"

    @classmethod
    def from_storage(cls, storage_root: Path):
        path = Path(storage_root).absolute()
        if path.name != ".soundbooth":
            raise IntegrityFailure("Invalid managed storage root")
        return cls(path.parent)

    @classmethod
    def from_manifest(cls, manifest_path: Path):
        path = Path(manifest_path).absolute()
        if (
            len(path.parents) < 5
            or path.name != "manifest.json"
            or path.parents[1].name != "generations"
            or path.parents[3].name != "books"
        ):
            raise IntegrityFailure("Managed manifest is outside its declared layout")
        try:
            identifier(path.parent.name)
            identifier(path.parents[2].name)
        except ValueError as exc:
            raise IntegrityFailure("Invalid managed manifest identity") from exc
        return cls.from_storage(path.parents[4])


def output_folder(manifest_path: Path) -> Path:
    """A managed result opens its download folder; a portable bundle opens itself."""
    try:
        return BackupLayout.from_manifest(manifest_path).download_root
    except IntegrityFailure:
        return manifest_path.parent
