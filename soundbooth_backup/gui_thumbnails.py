"""Square tree artwork decoded off the GUI thread from the existing preview cache."""

from concurrent.futures import Future, ThreadPoolExecutor
import hashlib
from importlib.resources import files
from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice, Qt
from PySide6.QtGui import QIcon, QImage, QImageReader, QPixmap

from .models import LibraryEntry
from .errors import BackupError
from .previews import PreviewCache

CoverKey = tuple[Path, LibraryEntry, str]


def _read_thumbnail(root: Path, entry: LibraryEntry, digest: str) -> QImage:
    try:
        preview = PreviewCache(root).read(entry)
    except BackupError:
        return QImage()
    if preview is None or not preview.cover or hashlib.sha256(preview.cover).hexdigest() != digest:
        return QImage()
    buffer = QBuffer()
    buffer.setData(preview.cover)
    buffer.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(buffer)
    reader.setAutoTransform(True)
    size = reader.size()
    if not size.isValid() or size.width() * size.height() > 16_000_000:
        return QImage()
    image = reader.read()
    if image.isNull():
        return image
    side = min(image.width(), image.height())
    square = image.copy((image.width() - side) // 2, (image.height() - side) // 2, side, side)
    return square.scaled(
        128, 128, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation
    )


class CoverThumbnails:
    """Keep small icons across view rebuilds; never fetch or decode on the GUI thread."""

    def __init__(self):
        self.fallback = QIcon(str(files("soundbooth_backup").joinpath("assets/book.svg")))
        self._executor = ThreadPoolExecutor(1, thread_name_prefix="cover-thumbnails")
        self._pending: dict[CoverKey, Future[QImage]] = {}
        self._icons: dict[CoverKey, QIcon | None] = {}
        self._closed = False

    def update(
        self, root: Path, entries: tuple[LibraryEntry, ...], versions: tuple[tuple[str, str], ...]
    ) -> dict[str, QIcon]:
        if self._closed:
            return {}
        digests = dict(versions)
        wanted = {(root, entry, digests[entry.id]) for entry in entries if digests.get(entry.id)}
        self._icons = {key: icon for key, icon in self._icons.items() if key in wanted}
        for key in tuple(self._pending):
            if key not in wanted:
                self._pending.pop(key).cancel()
        for key in wanted:
            if key not in self._icons and key not in self._pending:
                self._pending[key] = self._executor.submit(_read_thumbnail, *key)
        for key, future in tuple(self._pending.items()):
            if future.done():
                image = future.result()
                self._icons[key] = None if image.isNull() else QIcon(QPixmap.fromImage(image))
                del self._pending[key]
        return {entry.id: icon for (_, entry, _), icon in self._icons.items() if icon is not None}

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._executor.shutdown(wait=True, cancel_futures=True)
