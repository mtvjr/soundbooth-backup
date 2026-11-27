"""Automatic persistent previews and priority at complete-transfer boundaries."""

from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx

from soundbooth_backup.desktop import DesktopController
from soundbooth_backup.models import Book, Chapter, LibraryEntry
from soundbooth_backup.network import NetworkClient, NetworkSettings
from soundbooth_backup.previews import Preview, PreviewCache
from soundbooth_backup.provider import RemoteBook
from soundbooth_backup.transfers import TransferQueue
from tests.test_network import Clock


class PreviewTests(unittest.TestCase):
    def test_automatic_scan_prioritizes_selected_book_over_waiting_backup_without_interrupting(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = DesktopController(Path(directory))
            entries = tuple(LibraryEntry(id=key, title=key.upper()) for key in ("a", "b", "c"))
            controller._entries = entries
            import hashlib

            controller._catalog_session = hashlib.sha256(b"secret").hexdigest()
            started, release, backup_waiting = threading.Event(), threading.Event(), threading.Event()
            order = []

            def handler(request):
                book_id = request.url.path.rsplit("/", 1)[-1]
                order.append(book_id)
                if book_id == "a":
                    started.set()
                    if not release.wait(3):
                        raise AssertionError("Current metadata task was not released")
                return httpx.Response(200, json={})

            clients = []

            def client_factory(token, settings, **kwargs):
                client = NetworkClient(
                    token,
                    NetworkSettings(interval=0, mib_per_second=0),
                    transport=httpx.MockTransport(handler),
                    **kwargs,
                )
                clients.append(client)
                return client

            def book(book_id, entry=None):
                clients[0].json("https://soundbooth.app/book/" + book_id)
                return RemoteBook(
                    Book(
                        id=book_id,
                        title=entry.title,
                        chapters=(Chapter(id="c", title="Scene", duration_seconds=1),),
                    ),
                    {},
                    None,
                )

            def backup():
                def priority():
                    backup_waiting.set()
                    return 10

                with controller._transfers.slot(priority, threading.Event()):
                    order.append("backup")

            thread = threading.Thread(target=backup)
            try:
                with (
                    patch("soundbooth_backup.desktop.NetworkClient", side_effect=client_factory),
                    patch("soundbooth_backup.desktop.SoundboothProvider") as provider,
                ):
                    provider.return_value.book.side_effect = book
                    controller.prefetch_library("secret")
                    self.assertTrue(started.wait(3))
                    self.assertFalse(controller.snapshot().busy)
                    thread.start()
                    self.assertTrue(backup_waiting.wait(3))
                    controller.prioritize_details("c")
                    self.assertEqual(order, ["a"])
                    release.set()
                    controller._preview_future.result(timeout=5)
                    thread.join(3)
                    self.assertFalse(thread.is_alive())
                self.assertEqual(order, ["a", "c", "backup", "b"])
                self.assertEqual(controller.snapshot().detail_book.id, "c")
                self.assertEqual(controller.snapshot().detail_id, "c")
                fresh = DesktopController(Path(directory))
                fresh._entries = entries
                try:
                    with patch(
                        "soundbooth_backup.desktop.NetworkClient", side_effect=AssertionError("No network")
                    ):
                        fresh.prefetch_library()
                        fresh._preview_future.result(timeout=3)
                    self.assertEqual(set(fresh._detail_cache), {"a", "b", "c"})
                finally:
                    fresh.shutdown()
            finally:
                release.set()
                controller.shutdown()
                if thread.ident:
                    thread.join(3)

    def test_cover_and_metadata_persist_and_detect_missing_artwork(self):
        with tempfile.TemporaryDirectory() as directory:
            entry = LibraryEntry(id="book", title="Title")
            preview = Preview(
                Book(
                    id="book", title="Title", chapters=(Chapter(id="c", title="Scene", duration_seconds=1),)
                ),
                b"cover-bytes",
            )
            cache = PreviewCache(Path(directory))
            cache.save(entry, preview)
            self.assertEqual(PreviewCache(Path(directory)).read(entry), preview)
            (cache.root / "previews/book/cover").unlink()
            partial = cache.read(entry)
            self.assertEqual(partial.book, preview.book)
            self.assertTrue(partial.cover_pending)

    def test_shared_clients_keep_request_spacing_across_priority_handoffs(self):
        queue, clock, starts = TransferQueue(), Clock(), []

        def handler(request):
            starts.append(clock.now)
            return httpx.Response(200, content=b"ok")

        for _ in range(2):
            with NetworkClient(
                "secret",
                NetworkSettings(interval=2, mib_per_second=0),
                coordinator=queue,
                transport=httpx.MockTransport(handler),
                clock=clock,
            ) as client:
                self.assertEqual(client.bytes("https://soundbooth.app/test"), b"ok")
        self.assertEqual(starts, [0, 2])

    def test_explicit_lease_releases_after_task_failure(self):
        queue = TransferQueue()
        with self.assertRaisesRegex(ValueError, "synthetic"):
            with queue.slot(0, threading.Event()) as lease:
                self.assertIs(queue._owner, lease)
                raise ValueError("synthetic")
        self.assertIsNone(queue._owner)

    def test_changed_backup_metadata_invalidates_preview_without_discarding_cover(self):
        with tempfile.TemporaryDirectory() as directory:
            entry = LibraryEntry(id="book", title="Title")
            preview = Preview(
                Book(
                    id="book", title="Title", chapters=(Chapter(id="c", title="Scene", duration_seconds=1),)
                ),
                b"important-cover",
            )
            cache = PreviewCache(Path(directory))
            manifest = Path(directory) / "manifest.json"
            manifest.write_text("old backup metadata")
            cache.save(entry, preview, backup=manifest)
            self.assertEqual(cache.read(entry, backup=manifest), preview)
            manifest.write_text("new backup metadata")
            self.assertIsNone(cache.read(entry, backup=manifest))
            self.assertEqual(cache.read(entry).cover, b"important-cover")
