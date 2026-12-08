"""Automatic persistent previews and priority at complete-transfer boundaries."""

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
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
    def test_default_scan_matches_tree_order_with_highlight_as_an_override(self):
        entries = (
            LibraryEntry(id="last", title="Last", series="Zulu", ordinal="1"),
            LibraryEntry(id="ten", title="Ten", series="Alpha", ordinal="10"),
            LibraryEntry(id="special", title="Special", series="Alpha", ordinal="Bonus"),
            LibraryEntry(id="missing", title="Missing", series="Alpha"),
            LibraryEntry(id="two", title="Two", series="Alpha", ordinal="2"),
        )
        for highlighted, expected in (
            ("", ["two", "ten", "special", "missing", "last"]),
            ("last", ["last", "two", "ten", "special", "missing"]),
        ):
            with self.subTest(highlighted=highlighted), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                controller = DesktopController(root)
                controller._entries = entries
                controller._preview_selected = highlighted
                order = []

                def book(book_id, entry=None, calls=order):
                    calls.append(book_id)
                    return RemoteBook(
                        Book(
                            id=book_id,
                            title=entry.title,
                            description="Synthetic synopsis",
                            chapters=(Chapter(id="c", title="Scene", duration_seconds=1),),
                        ),
                        {},
                        None,
                    )

                try:
                    with patch("soundbooth_backup.desktop.SoundboothProvider") as provider:
                        provider.return_value.book.side_effect = book
                        controller._scan_previews(root, entries, {}, "secret", NetworkSettings())
                    self.assertEqual(order, expected)
                    self.assertEqual(controller.snapshot().entries, entries)
                finally:
                    controller.shutdown()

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
            cache.cover_path(entry).write_bytes(b"user-selected-cover")
            replaced = cache.read(entry)
            self.assertEqual(replaced.cover, b"user-selected-cover")
            self.assertFalse(replaced.cover_pending)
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

    def test_manifest_rebinding_preserves_synopsis_without_overwriting_new_snapshot(self):
        for description, expected in (
            ("", "Previously verified synopsis"),
            (" \t", "Previously verified synopsis"),
            ("Current manifest synopsis", "Current manifest synopsis"),
        ):
            with self.subTest(description=description), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                entry = LibraryEntry(id="book", title="Synthetic episode")
                old = Book(
                    id=entry.id,
                    title="Previous snapshot title",
                    description="Previously verified synopsis",
                    chapters=(Chapter(id="c", title="Old scene label", duration_seconds=1),),
                )
                current = old.model_copy(
                    update={
                        "title": "Current snapshot title",
                        "description": description,
                        "chapters": (old.chapters[0].model_copy(update={"title": "Current scene label"}),),
                    }
                )
                cache = PreviewCache(root)
                manifest = root / "manifest-placeholder"
                manifest.write_bytes(b"old frozen snapshot")
                cache.save(entry, Preview(old, b"saved cover", synopsis_state="found"), backup=manifest)
                manifest.write_bytes(b"new frozen snapshot")
                self.assertIsNone(cache.read(entry, backup=manifest))
                controller = DesktopController(root)
                controller._entries = (entry,)
                controller._preview_selected = entry.id
                try:
                    # Isolate manifest ownership/decoding; exercise the real scan,
                    # cache hash invalidation, rebinding, and inspector update offline.
                    with (
                        patch("soundbooth_backup.desktop.manifest_ownership", return_value=nullcontext()),
                        patch(
                            "soundbooth_backup.desktop.read_manifest",
                            return_value=SimpleNamespace(book=current, cover=None),
                        ),
                        patch(
                            "soundbooth_backup.desktop.NetworkClient",
                            side_effect=AssertionError("No network"),
                        ),
                    ):
                        controller._scan_previews(root, (entry,), {entry.id: manifest}, "", NetworkSettings())
                    rebound = cache.read(entry, backup=manifest)
                    self.assertIsNotNone(rebound)
                    self.assertEqual(rebound.book, current.model_copy(update={"description": expected}))
                    self.assertEqual(rebound.cover, b"saved cover")
                    self.assertEqual(controller.snapshot().detail_book, rebound.book)
                    self.assertEqual(manifest.read_bytes(), b"new frozen snapshot")
                finally:
                    controller.shutdown()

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
