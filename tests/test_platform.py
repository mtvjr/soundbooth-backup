"""Native ownership and publication contracts, using only synthetic files."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import stat
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import portalocker

from soundbooth_backup.audio import _child, _read_chunks, _write_chunk
from soundbooth_backup.errors import BackupError, Cancelled
from soundbooth_backup.filesystem import install_without_replacement, safe_path, write_json
from soundbooth_backup.platform import child_options, hide_directory, lock_fd, open_writer_lock


class PlatformIOTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_hide_directory_preserves_name_contents_and_other_attributes(self):
        directory = self.root / ".metadata 雪"
        directory.mkdir()
        content = directory / "details.json"
        content.write_bytes(b"{}")
        before = directory.stat()
        hide_directory(directory)
        hide_directory(directory)
        self.assertEqual(content.read_bytes(), b"{}")
        if sys.platform == "win32":
            after = directory.stat().st_file_attributes
            self.assertTrue(after & stat.FILE_ATTRIBUTE_HIDDEN)
            self.assertEqual(after & ~stat.FILE_ATTRIBUTE_HIDDEN, before.st_file_attributes)
            with self.assertRaises(FileNotFoundError):
                hide_directory(self.root / ".missing")
        else:
            self.assertEqual(directory.stat().st_mode, before.st_mode)

    def test_store_hides_only_metadata_directory(self):
        from soundbooth_backup.storage import Store

        with Store(self.root).lock() as store:
            self.assertEqual(store.root.name, ".soundbooth")
            if sys.platform == "win32":
                self.assertTrue(store.root.stat().st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN)
                self.assertFalse(self.root.stat().st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN)

    def test_lock_contention_is_distinct_from_other_lock_failures(self):
        for failure in (portalocker.exceptions.AlreadyLocked(), portalocker.exceptions.LockException()):
            with self.subTest(failure=type(failure).__name__):
                with patch("soundbooth_backup.platform.portalocker.lock", side_effect=failure):
                    with self.assertRaises(OSError) as caught:
                        lock_fd(-1)
                self.assertEqual(
                    isinstance(caught.exception, BlockingIOError),
                    isinstance(failure, portalocker.exceptions.AlreadyLocked),
                )

    def test_shared_owners_coexist_and_exclusive_owner_is_rejected(self):
        marker = self.root / "ownership"
        marker.touch()
        with ExitStack() as stack:
            descriptors = [os.open(marker, os.O_RDWR) for _ in range(3)]
            for fd in descriptors:
                stack.callback(os.close, fd)
            lock_fd(descriptors[0], exclusive=False)
            lock_fd(descriptors[1], exclusive=False)
            with self.assertRaises(BlockingIOError):
                lock_fd(descriptors[2])
        fd = os.open(marker, os.O_RDWR)
        try:
            lock_fd(fd)
        finally:
            os.close(fd)

    def test_writer_ownership_survives_parent_handle_close(self):
        marker = self.root / "writer"
        fd = open_writer_lock(marker)
        try:
            with child_options((fd,)) as options:
                child = subprocess.Popen(
                    [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **options,
                )
        finally:
            os.close(fd)
        try:
            with self.assertRaises(BlockingIOError):
                probe = open_writer_lock(marker)
                os.close(probe)
        finally:
            child.communicate(timeout=5)
        probe = open_writer_lock(marker)
        os.close(probe)

    def test_unicode_publication_moves_without_replacing_existing_files_or_directories(self):
        for directory in (False, True):
            source, destination = self.root / "source 雪", self.root / "published 雪"
            if directory:
                source.mkdir()
                (source / "content").write_bytes(b"book")
            else:
                source.write_bytes(b"book")
            install_without_replacement(source, destination)
            self.assertFalse(source.exists())
            source.write_bytes(b"replacement")
            with self.assertRaises((BackupError, OSError)):
                install_without_replacement(source, destination)
            self.assertEqual(source.read_bytes(), b"replacement")
            content = destination / "content" if directory else destination
            self.assertEqual(content.read_bytes(), b"book")
            content.unlink()
            if directory:
                destination.rmdir()
            source.unlink()

    def test_json_has_utf8_encoding(self):
        path = self.root / "details.json"
        write_json(path, {"title": "Synthetic 雪"})
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"title": "Synthetic 雪"})

    def test_paths_reject_windows_aliases_on_every_os(self):
        from soundbooth_backup.errors import IntegrityFailure

        for name in ("C:/escape", "part:stream", "CON", "aux.txt", "part.", "part "):
            with self.subTest(name=name), self.assertRaises(IntegrityFailure):
                safe_path(self.root, name)


class PipeCancellationTests(unittest.TestCase):
    def test_cancel_idle_output_pipe(self):
        self._cancel_pipe(stdout=True)

    def test_cancel_blocked_input_pipe(self):
        self._cancel_pipe(stdin=True)

    def _cancel_pipe(self, **options):
        cancel = threading.Event()
        timer = threading.Timer(0.05, cancel.set)
        timer.start()
        self.addCleanup(timer.cancel)
        with self.assertRaises(Cancelled):
            with _child([sys.executable, "-c", "import time; time.sleep(30)"], **options) as child:
                if options.get("stdin"):
                    _write_chunk(child, b"x" * (4 * 1024**2), cancel)
                else:
                    list(_read_chunks(child, cancel))
        self.assertIsNotNone(child.process.poll())
        self.assertTrue(all(not pump.is_alive() for pump in child._pumps))
