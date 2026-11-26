"""Small native boundary for file ownership, persistence, and child handles."""

from __future__ import annotations

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import subprocess
import sys
import threading

import portalocker

_spawn_lock = threading.Lock()

if sys.platform == "win32":
    import msvcrt
    import pywintypes
    import win32api
    import win32con
    import win32file
    import winerror
else:
    import fcntl


@contextmanager
def _windows_errors():
    """Keep native binding errors within the application's OSError contract."""
    if sys.platform == "win32":
        try:
            yield
        except pywintypes.error as exc:
            if exc.winerror in (winerror.ERROR_SHARING_VIOLATION, winerror.ERROR_LOCK_VIOLATION):
                raise BlockingIOError(errno.EWOULDBLOCK, "File is owned by another operation") from exc
            raise OSError(0, "Windows file operation failed", None, exc.winerror) from exc
    else:
        raise RuntimeError("Windows operation requested on another OS")


def hide_directory(path: Path) -> None:
    """Hide a dot-prefixed directory on Windows; Unix already hides its name."""
    if sys.platform == "win32":
        with _windows_errors():
            name = str(path.absolute())
            attributes = win32api.GetFileAttributes(name)
            if not attributes & win32con.FILE_ATTRIBUTE_HIDDEN:
                win32api.SetFileAttributes(name, attributes | win32con.FILE_ATTRIBUTE_HIDDEN)


def lock_fd(fd: int, *, exclusive=True):
    """Acquire immediately; closing the descriptor releases ownership."""
    flags = portalocker.LOCK_EX if exclusive else portalocker.LOCK_SH
    try:
        portalocker.lock(fd, flags | portalocker.LOCK_NB)
    except portalocker.exceptions.AlreadyLocked as exc:
        raise BlockingIOError(errno.EWOULDBLOCK, "File is owned by another operation") from exc
    except portalocker.exceptions.LockException as exc:
        raise OSError(errno.EIO, "Cannot acquire file ownership") from exc


def open_writer_lock(path: Path) -> int:
    """Hold an inheritable ownership marker until parent AND audio children exit.

    Windows byte-range locks do not transfer to child processes. A deny-sharing
    file handle does: recovery cannot reopen the marker while a child retains it.
    """
    if sys.platform == "win32":
        with _windows_errors():
            handle = win32file.CreateFile(
                str(path.absolute()),
                win32con.GENERIC_READ | win32con.GENERIC_WRITE,
                0,  # Deny sharing, including access by recovery processes.
                None,
                win32con.OPEN_ALWAYS,
                win32con.FILE_ATTRIBUTE_NORMAL,
                None,
            )
            native = int(handle.Detach())
            try:
                # The Python descriptor now owns the native handle.
                return msvcrt.open_osfhandle(native, os.O_RDWR | os.O_BINARY)
            except BaseException:
                win32api.CloseHandle(native)
                raise
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        lock_fd(fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


def full_sync(fd: int):
    if sys.platform != "win32" and hasattr(fcntl, "F_FULLFSYNC"):
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)


def move_windows(source, destination, *, replace: bool):
    if sys.platform == "win32":
        # Preserve write-through publication without allowing cross-volume copies.
        flags = win32file.MOVEFILE_WRITE_THROUGH
        if replace:
            flags |= win32file.MOVEFILE_REPLACE_EXISTING
        with _windows_errors():
            win32file.MoveFileEx(str(Path(source).absolute()), str(Path(destination).absolute()), flags)
    else:
        raise RuntimeError("Windows operation requested on another OS")


@contextmanager
def child_options(descriptors: tuple[int, ...]):
    if sys.platform == "win32":
        # Serialize temporary inheritability and restrict inheritance to these handles.
        with _spawn_lock:
            handles = [msvcrt.get_osfhandle(fd) for fd in descriptors]
            startup = subprocess.STARTUPINFO()
            startup.lpAttributeList = {"handle_list": handles}
            prior = [os.get_handle_inheritable(handle) for handle in handles]
            try:
                for handle in handles:
                    os.set_handle_inheritable(handle, True)
                yield {
                    "startupinfo": startup,
                    "close_fds": True,
                    "creationflags": subprocess.CREATE_NO_WINDOW,
                }
            finally:
                for handle, inherited in zip(handles, prior, strict=True):
                    os.set_handle_inheritable(handle, inherited)
    else:
        yield {"start_new_session": True, "pass_fds": descriptors}
