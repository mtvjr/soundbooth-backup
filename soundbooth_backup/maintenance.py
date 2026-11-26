"""Disposable working-file operations; no database or Store dependency."""

from .filesystem import remove_file, safe_path
from .models import identifier


def clear_working_directory(root, directory) -> int:
    count = 0
    for path in sorted(directory.rglob("*"), key=lambda path: len(path.parts), reverse=True):
        safe_path(root, path.relative_to(root).as_posix())
        if path.is_dir():
            if not any(path.iterdir()):
                path.rmdir()
        elif path.name != ".audio-writer.lock":
            remove_file(path)
            count += 1
    return count


def clear_book_cache(root, run_id: str, book_id: str) -> int:
    """After publication, remove only this book's temporary working files."""
    directory = safe_path(root, f"staging/{identifier(run_id)}/{identifier(book_id)}")
    return clear_working_directory(root, directory)
