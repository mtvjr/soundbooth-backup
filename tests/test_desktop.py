"""Desktop orchestration contracts independent of Qt and real accounts."""

from contextlib import contextmanager, redirect_stderr, nullcontext
import io
from pathlib import Path
import threading
import time
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from soundbooth_backup.provider import RemoteBook
from soundbooth_backup.network import NetworkSettings
from soundbooth_backup.models import AudioSettings
from soundbooth_backup.desktop import DesktopController
from soundbooth_backup.errors import BackupError, Cancelled, OwnershipError
from soundbooth_backup.models import Book, Chapter, LibraryEntry
from soundbooth_backup.records import Manifest
from soundbooth_backup.service import Report
from soundbooth_backup.storage import Store
from soundbooth_backup.models import AudioEvidence
from soundbooth_backup.inventory import LocalBackup


class DesktopTests(unittest.TestCase):
    def test_backup_and_deletion_preserve_submitted_visual_order(self):
        self.load()
        with patch.object(self.controller, "_backup_entries", return_value="Done") as backup:
            self.controller.backup("secret", ["b", "a", "b"], self.root)
            self.wait_idle()
        self.assertEqual([entry.id for entry in backup.call_args.args[1]], ["b", "a"])
        with patch.object(self.controller, "_maintain") as maintain:
            self.controller.delete_selected(["b", "a", "b"], self.root)
        self.assertEqual([entry.id for entry in maintain.call_args.args[1]], ["b", "a"])

    def test_cached_details_does_not_change_highlight_or_start_work(self):
        book = Book(
            id="a",
            title="Synthetic book",
            chapters=(Chapter(id="chapter-a", title="Start", duration_seconds=60),),
        )
        self.controller._detail_cache["a"] = (book, b"synthetic-cover")
        self.controller._preview_errors["b"] = "Synthetic unavailable details"
        before = self.controller.snapshot()
        with patch.object(self.controller, "prioritize_details") as prioritize:
            self.assertEqual(self.controller.cached_details("a"), (book, b"synthetic-cover", ""))
            self.assertEqual(
                self.controller.cached_details("b"), (None, b"", "Synthetic unavailable details")
            )
            self.assertIsNone(self.controller.cached_details("missing"))
            prioritize.assert_not_called()
        self.assertEqual(self.controller.snapshot(), before)

    def test_failed_refresh_retains_catalog_and_inventory(self):
        from soundbooth_backup.errors import AuthenticationRequired

        self.load()
        before = self.controller.snapshot()
        with (
            patch("soundbooth_backup.desktop.NetworkClient"),
            patch("soundbooth_backup.desktop.SoundboothProvider") as provider,
        ):
            provider.return_value.library.side_effect = AuthenticationRequired("Rejected")
            self.controller.load_library("secret")
            self.assertEqual(self.controller.snapshot().entries, before.entries)
            state = self.wait_idle()
        self.assertEqual(state.entries, before.entries)
        self.assertEqual(state.local_backups, before.local_backups)
        self.assertEqual(state.phase, "failed")

    def test_typed_root_is_committed_before_backup_selection(self):
        self.load()
        self.controller._local_backups = (
            LocalBackup(entry=self.entries[0], audiobook=Path("/synthetic/old.m4b")),
        )
        other = self.root / "other"
        with patch.object(self.controller, "_backup_entries", return_value="Done") as backup:
            self.controller.backup_selected("secret", ["a"], other)
            self.wait_idle()
        self.assertEqual(self.controller.root, other)
        backup.assert_called_once()
        self.assertEqual(backup.call_args.args[2], other)

    def test_rejected_session_and_highlighting_do_not_restart_network_scan(self):
        import hashlib
        from soundbooth_backup.errors import AuthenticationRequired

        self.load()
        with (
            patch("soundbooth_backup.desktop.NetworkClient"),
            patch("soundbooth_backup.desktop.SoundboothProvider") as provider,
        ):
            provider.return_value.book.side_effect = AuthenticationRequired("Rejected")
            self.controller.prefetch_library("secret")
            self.controller._preview_future.result(timeout=3)
            self.controller.prioritize_details("b")
            self.controller.prefetch_library("secret")
            self.controller._preview_future.result(timeout=3)
            self.assertEqual(provider.return_value.book.call_count, 1)
            self.assertEqual(
                self.controller.snapshot().authentication_failure, hashlib.sha256(b"secret").hexdigest()
            )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "backups"
        self.controller = DesktopController(self.root)
        self.addCleanup(self.close)
        self.entries = [LibraryEntry(id="a", title="First book"), LibraryEntry(id="b", title="Second book")]

    def close(self):
        self.controller.cancel()
        self.wait_idle()
        self.controller.close()

    def wait_idle(self):
        deadline = time.monotonic() + 5
        while self.controller.snapshot().busy:
            if time.monotonic() > deadline:
                self.fail("Desktop worker did not become idle")
            time.sleep(0.005)
        return self.controller.snapshot()

    def load(self, token="secret"):
        with (
            patch("soundbooth_backup.desktop.NetworkClient"),
            patch("soundbooth_backup.desktop.SoundboothProvider") as provider,
        ):
            provider.return_value.library.return_value = self.entries
            self.controller.load_library(token)
            state = self.wait_idle()
        self.assertIsNone(state.error)
        return state

    def test_authentication_failure_marks_session_until_successful_refresh(self):
        import hashlib
        from soundbooth_backup.errors import AuthenticationRequired

        with (
            patch("soundbooth_backup.desktop.NetworkClient"),
            patch("soundbooth_backup.desktop.SoundboothProvider") as provider,
        ):
            provider.return_value.library.side_effect = AuthenticationRequired("Session expired")
            self.controller.load_library("synthetic-session")
            state = self.wait_idle()
        self.assertEqual(state.authentication_failure, hashlib.sha256(b"synthetic-session").hexdigest())
        self.assertNotIn("synthetic-session", repr(state))
        self.assertIsNone(state.authentication_verified)
        refreshed = self.load("synthetic-session")
        self.assertIsNone(refreshed.authentication_failure)
        self.assertEqual(refreshed.authentication_verified, hashlib.sha256(b"synthetic-session").hexdigest())
        self.controller._record_session_rejection("synthetic-session")
        self.assertIsNone(self.controller.snapshot().authentication_verified)

    def test_completed_discovery_after_restart_checks_and_relinks_visible_files(self):
        book = Book(
            id="b",
            title="Saved book",
            chapters=(Chapter(id="c", title="Opening", duration_seconds=1),),
            author="Author",
        )
        with Store(self.root).lock() as store:
            run = store.create_run([book], {})
            scratch = store.stage(run, book.id) / "source.part"
            scratch.write_bytes(b"fixture original")
            source = store.adopt(
                scratch,
                book.id,
                book.chapters[0],
                "source",
                AudioEvidence(frames=48000, normalization="v1"),
                run,
            )
            output = store.stage(run, book.id) / "audio.m4b"
            output.write_bytes(b"fixture verified audio")
            manifest = store.publish(book, [source], None, output, AudioSettings(), run, "v1")
            public = store.visible_audiobook(manifest)
        renamed = self.root / "Renamed.M4B"
        public.rename(renamed)
        with patch("soundbooth_backup.desktop.NetworkClient", side_effect=AssertionError("No network")):
            self.controller.refresh_local(self.root)
            state = self.wait_idle()
        self.assertIsNone(state.error)
        self.assertEqual(state.outputs, (str(manifest),))
        with Store(self.root).lock(exclusive=False) as store:
            self.assertEqual(store.visible_audiobook(manifest), renamed)

    def test_library_runs_off_ui_thread_and_has_no_token_in_snapshot(self):
        main_id = threading.get_ident()
        worker_ids = []
        with (
            patch("soundbooth_backup.desktop.NetworkClient") as client,
            patch("soundbooth_backup.desktop.SoundboothProvider") as provider,
        ):

            def library():
                worker_ids.append(threading.get_ident())
                return self.entries

            provider.return_value.library.side_effect = library
            self.controller.load_library("very-private-token")
            state = self.wait_idle()
        self.assertEqual(state.entries, tuple(self.entries))
        self.assertNotEqual(worker_ids, [main_id])
        self.assertNotIn("very-private-token", repr(state))
        self.assertEqual(client.call_args.args[0], "very-private-token")

    def test_empty_library_is_saved_and_restored_as_loaded(self):
        self.entries = []
        state = self.load()
        self.assertTrue(state.library_loaded)
        self.assertEqual(state.entries, ())
        self.assertIsNotNone(state.authentication_verified)
        self.controller.refresh_local(self.root)
        restored = self.wait_idle()
        self.assertTrue(restored.library_loaded)
        self.assertEqual(restored.entries, ())
        self.controller.change_root(self.root / "other")
        self.assertFalse(self.controller.snapshot().library_loaded)

    def test_local_library_restores_saved_catalog_without_network(self):
        self.load()
        fresh = DesktopController(self.root)
        try:
            with patch("soundbooth_backup.desktop.NetworkClient", side_effect=AssertionError("No network")):
                fresh.refresh_local(self.root)
                deadline = time.monotonic() + 5
                while fresh.snapshot().busy and time.monotonic() < deadline:
                    time.sleep(0.005)
            self.assertFalse(fresh.snapshot().busy)
            self.assertIsNone(fresh.snapshot().error)
            self.assertEqual(fresh.snapshot().entries, tuple(self.entries))
            with self.assertRaisesRegex(ValueError, "session changed"):
                fresh.backup("different-token", ["a"], self.root)
            self.assertNotIn("secret", (Store(self.root).root / "library.json").read_text())
        finally:
            fresh.shutdown()

    def test_token_and_selection_validation_precedes_work(self):
        self.load()
        for token, ids in [("different-session", ["a"]), ("secret", []), ("secret", ["missing"])]:
            with self.subTest(token=token, ids=ids), self.assertRaises(ValueError):
                self.controller.backup(token, ids, self.root)
        self.assertFalse(self.controller.snapshot().busy)

    def test_saved_purchases_appear_before_backup_scan_finishes(self):
        self.entries = [
            LibraryEntry(id="a", title="Unbacked book", series="Series", season="Season 1"),
            LibraryEntry(id="b", title="Another book", series="Series", season="Season 2"),
        ]
        self.load()
        fresh = DesktopController(self.root)
        scanning, release = threading.Event(), threading.Event()

        def scan(root):
            scanning.set()
            if not release.wait(3):
                raise AssertionError("Test did not release local scan")
            raise BackupError("Synthetic unreadable backup")

        try:
            with (
                patch.object(fresh, "_read_local", side_effect=scan),
                patch("soundbooth_backup.desktop.NetworkClient", side_effect=AssertionError("No network")),
            ):
                fresh.refresh_local(self.root)
                self.assertTrue(scanning.wait(3))
                self.assertTrue(fresh.snapshot().busy)
                self.assertEqual(fresh.snapshot().entries, tuple(self.entries))
                release.set()
                deadline = time.monotonic() + 3
                while fresh.snapshot().busy and time.monotonic() < deadline:
                    time.sleep(0.005)
                self.assertFalse(fresh.snapshot().busy)
                self.assertEqual(fresh.snapshot().error, "Synthetic unreadable backup")
                self.assertEqual(fresh.snapshot().entries, tuple(self.entries))
        finally:
            release.set()
            fresh.shutdown()

    def test_details_use_selected_book_and_public_bounded_cover_request(self):
        self.load()
        book = Book(
            id="b", title="Second book", chapters=(Chapter(id="c", title="Opening", duration_seconds=60),)
        )
        with (
            patch("soundbooth_backup.desktop.NetworkClient") as client,
            patch("soundbooth_backup.desktop.SoundboothProvider") as provider,
        ):
            provider.return_value.book.return_value = RemoteBook(book, {}, "https://cdn.example/cover.png")
            client.return_value.__enter__.return_value.bytes.return_value = b"cover"
            self.controller._entries = (self.entries[1],)
            self.controller.prioritize_details("b")
            self.controller.prefetch_library("secret")
            self.controller._preview_future.result(timeout=3)
            state = self.controller.snapshot()
            self.assertEqual(state.detail_book, book)
            self.assertEqual(state.detail_cover, b"cover")
            provider.return_value.book.assert_called_once_with("b", entry=self.entries[1])
            request = client.return_value.__enter__.return_value.bytes.call_args
            self.assertFalse(request.kwargs["authenticated"])
            self.assertEqual(request.kwargs["max_bytes"], 8 * 1024 * 1024)

    def test_cover_failure_preserves_metadata_and_new_library_clears_details(self):
        self.load()
        book = Book(
            id="a", title="First book", chapters=(Chapter(id="c", title="Opening", duration_seconds=60),)
        )
        with (
            patch("soundbooth_backup.desktop.NetworkClient") as client,
            patch("soundbooth_backup.desktop.SoundboothProvider") as provider,
        ):
            provider.return_value.book.return_value = RemoteBook(book, {}, "https://cdn.example/cover.jpg")
            client.return_value.__enter__.return_value.bytes.side_effect = BackupError("Unavailable")
            self.controller._entries = (self.entries[0],)
            self.controller.prioritize_details("a")
            self.controller.prefetch_library("secret")
            self.controller._preview_future.result(timeout=3)
            state = self.controller.snapshot()
        self.assertEqual(state.detail_book, book)
        self.assertIn("Cover unavailable", state.detail_error)
        self.assertIsNone(state.error)
        self.load("new-session")
        self.assertIsNone(self.controller.snapshot().detail_book)

    def test_durations_survive_preview_eviction_and_reset_when_root_changes(self):
        with self.controller._lock:
            for i in range(20):
                book_id = f"book{i}"
                self.controller._cache_preview(
                    book_id,
                    Book(
                        id=book_id,
                        title="Book",
                        chapters=(Chapter(id="c", title="Opening", duration_seconds=60),),
                    ),
                    b"",
                )
        self.assertEqual(len(self.controller._detail_cache), 16)
        self.assertEqual(len(self.controller.snapshot().durations), 20)
        self.assertEqual(len(self.controller.snapshot().cover_versions), 20)
        self.assertEqual(dict(self.controller.snapshot().durations)["book0"], 60)
        self.controller.change_root(self.controller.root / "other")
        self.assertEqual(self.controller.snapshot().durations, ())
        self.assertEqual(self.controller.snapshot().cover_versions, ())

    def test_revisited_preview_uses_cached_metadata_and_cover_without_network(self):
        self.load()
        books = {
            entry.id: Book(
                id=entry.id,
                title=entry.title,
                chapters=(Chapter(id="c", title="Opening", duration_seconds=60),),
            )
            for entry in self.entries
        }
        with (
            patch("soundbooth_backup.desktop.NetworkClient") as client,
            patch("soundbooth_backup.desktop.SoundboothProvider") as provider,
        ):
            provider.return_value.book.side_effect = lambda book_id, entry: RemoteBook(
                books[book_id], {}, "https://cdn.example/cover.jpg"
            )
            client.return_value.__enter__.return_value.bytes.return_value = b"cover-bytes"
            self.controller.prefetch_library("secret")
            self.controller._preview_future.result(timeout=3)
        with patch("soundbooth_backup.desktop.NetworkClient", side_effect=AssertionError("No network")):
            self.controller.prioritize_details("a")
            state = self.controller.snapshot()
            self.assertFalse(state.busy)
            self.assertEqual(state.detail_book, books["a"])
            self.assertEqual(state.detail_cover, b"cover-bytes")

    def test_same_length_library_reload_updates_values_and_invalidates_old_selection(self):
        self.load()
        self.entries = [
            LibraryEntry(id="new-a", title="New title"),
            LibraryEntry(id="new-b", title="Other title"),
        ]
        state = self.load("new-session")
        self.assertEqual(state.entries[0].id, "new-a")
        with self.assertRaises(ValueError):
            self.controller.backup("new-session", ["a"], self.root)

    def test_backup_passes_exact_entries_and_releases_root_before_idle(self):
        self.load()
        owned = []
        store = MagicMock()
        store.warnings = []

        @contextmanager
        def ownership():
            owned.append(True)
            try:
                yield store
            finally:
                owned.clear()

        store.lock.side_effect = ownership
        with (
            patch("soundbooth_backup.desktop.Store", return_value=store),
            patch("soundbooth_backup.desktop.read_inventory", return_value=()),
            patch("soundbooth_backup.desktop.NetworkClient"),
            patch("soundbooth_backup.desktop.SoundboothProvider"),
            patch.object(self.controller, "_tools"),
            patch("soundbooth_backup.desktop.BackupService") as service,
        ):
            service.return_value.run.return_value = Report("run1", (self.root / "manifest.json",), {})
            self.controller.backup("secret", ["b"], self.root)
            state = self.wait_idle()
            self.assertEqual(service.return_value.run.call_args.args[0], [self.entries[1]])
        self.assertFalse(owned)
        self.assertEqual(state.outputs, (str(self.root / "manifest.json"),))
        self.assertIn("Run ID: run1", state.logs)

    def test_cancellation_and_close_never_release_busy_worker(self):
        started = threading.Event()
        exited = threading.Event()
        with (
            patch("soundbooth_backup.desktop.NetworkClient"),
            patch("soundbooth_backup.desktop.SoundboothProvider") as provider,
        ):

            def library():
                started.set()
                self.controller._cancel.wait(3)
                exited.set()
                raise Cancelled("Stopped")

            provider.return_value.library.side_effect = library
            self.controller.load_library("secret")
            self.assertTrue(started.wait(1))
            with self.assertRaises(OwnershipError):
                self.controller.close()
            with self.assertRaises(OwnershipError):
                self.controller.refresh_local(self.root)
            self.controller.cancel()
            self.assertEqual(self.wait_idle().phase, "cancelled")
        self.assertTrue(exited.is_set())

    def test_worker_errors_and_logs_redact_credentials_and_remain_bounded(self):
        with (
            patch("soundbooth_backup.desktop.NetworkClient"),
            patch("soundbooth_backup.desktop.SoundboothProvider") as provider,
        ):
            provider.return_value.library.side_effect = BackupError("Rejected sensitive-token")
            self.controller.load_library("sensitive-token")
            state = self.wait_idle()
        self.assertEqual(state.phase, "failed")
        self.assertNotIn("sensitive-token", repr(state))
        self.assertIn("[session token]", state.error)
        for i in range(600):
            self.controller._emit(f"line {i}")
        self.assertEqual(len(self.controller.snapshot().logs), 500)

    def test_unexpected_worker_errors_keep_sanitized_diagnostics_and_return_to_idle(self):
        secret = "private-session-token"
        diagnostic = io.StringIO()

        def broken():
            raise RuntimeError(secret)

        with redirect_stderr(diagnostic):
            self.controller._start("test operation", broken, secret)
            state = self.wait_idle()
        self.assertEqual(state.phase, "failed")
        self.assertFalse(state.busy)
        self.assertIn("RuntimeError", state.error)
        self.assertIn("broken", diagnostic.getvalue())
        self.assertNotIn(secret, diagnostic.getvalue() + repr(state))

    def test_incomplete_report_keeps_successful_outputs_and_run_id(self):
        self.load()
        store = MagicMock()
        store.warnings = []
        with (
            patch("soundbooth_backup.desktop.Store", return_value=store),
            patch("soundbooth_backup.desktop.read_inventory", return_value=()),
            patch("soundbooth_backup.desktop.NetworkClient"),
            patch("soundbooth_backup.desktop.SoundboothProvider"),
            patch.object(self.controller, "_tools"),
            patch("soundbooth_backup.desktop.BackupService") as service,
        ):
            service.return_value.run.return_value = Report(
                "resume-me", (Path("/saved/manifest.json"),), {"b": "Unavailable"}
            )
            self.controller.backup("secret", ["a", "b"], self.root)
            state = self.wait_idle()
        self.assertEqual(state.phase, "failed")
        self.assertEqual(state.outputs, (str(Path("/saved/manifest.json")),))
        self.assertIn("resume-me", "\n".join(state.logs))
        self.assertIn("Back up selected", state.error)
        self.assertFalse(state.busy)
        self.assertIn("Finished with failures: 1 completed; 1 failed", state.message)

    def test_failure_report_releases_actual_root_and_returns_controller_to_idle(self):
        def operation():
            with Store(self.root).lock():
                return self.controller._report(Report("retry", (), {"a": "Verification failed"}))

        self.controller._start("backing up", operation)
        state = self.wait_idle()
        self.assertFalse(state.busy)
        self.assertEqual(state.phase, "failed")
        self.assertIn("Finished with failures: 0 completed; 1 failed", state.message)
        with Store(self.root).lock():
            pass

    def test_offline_resume_needs_neither_token_nor_network(self):
        store = MagicMock()
        saved = {
            "status": "Resumable",
            "books": [{"id": "a"}],
            "settings": {
                "mode": "offline",
                "source_manifest": "/old/bundle/manifest.json",
                "options": {
                    "audio": {"bitrate_kbps": 192, "threads": 1},
                    "budget": {
                        "safety_bytes": 0,
                        "max_asset_bytes": 100,
                        "backlog_bytes": 100,
                        "backlog_count": 1,
                    },
                    "refresh_sources": False,
                    "no_cover": False,
                },
            },
        }
        store.lock.return_value.__enter__.return_value = store
        store.load_run.return_value = saved
        store.completed_backup.return_value = Path("/completed/manifest.json")
        with (
            patch("soundbooth_backup.desktop.Store", return_value=store),
            patch("soundbooth_backup.desktop.read_inventory", return_value=()),
            patch("soundbooth_backup.desktop.NetworkClient", side_effect=AssertionError("Offline")),
            patch.object(self.controller, "_tools"),
            patch("soundbooth_backup.desktop.rebuild", return_value=Path("/completed/manifest.json")),
        ):
            self.controller._resume_run("", "offline-run", self.root, NetworkSettings())
            state = self.controller.snapshot()
        self.assertEqual(state.outputs, (str(Path("/completed/manifest.json")),))

    def test_verify_checks_only_requested_books_and_continues_after_failure(self):
        entries = self.entries + [LibraryEntry(id="c", title="Unchecked book")]
        self.controller._local_backups = tuple(
            LocalBackup(
                entry=entry,
                manifest=Path(f"/saved/{entry.id}/manifest.json"),
                audiobook=Path(f"/saved/{entry.id}.m4b"),
            )
            for entry in entries
        )

        def verify(path, tools, cancel, *, audiobook):
            if path.parent.name == "a":
                raise BackupError("Synthetic invalid audiobook")
            return MagicMock(
                spec=Manifest,
                book=Book(
                    id="b",
                    title="Second book",
                    chapters=(Chapter(id="c1", title="Opening", duration_seconds=1),),
                ),
            )

        with (
            patch("soundbooth_backup.desktop.manifest_ownership", side_effect=lambda path: nullcontext()),
            patch.object(self.controller, "_tools"),
            patch("soundbooth_backup.desktop.verify_completed_audiobook", side_effect=verify) as checked,
        ):
            self.controller.verify_selected(["a", "b"])
            state = self.wait_idle()
        self.assertEqual([call.args[0].parent.name for call in checked.call_args_list], ["a", "b"])
        self.assertEqual(state.phase, "failed")
        self.assertIn("1 passed; 1 failed", state.message)
        self.assertEqual(
            {row.book_id: row.status for row in state.book_progress}, {"a": "failed", "b": "published"}
        )

    def test_batch_verify_can_be_cancelled_between_books(self):
        self.controller._local_backups = tuple(
            LocalBackup(
                entry=entry,
                manifest=Path(f"/saved/{entry.id}/manifest.json"),
                audiobook=Path(f"/saved/{entry.id}.m4b"),
            )
            for entry in self.entries
        )

        def verify(path, tools, cancel, *, audiobook):
            cancel.set()
            return MagicMock(
                spec=Manifest,
                book=Book(
                    id="a",
                    title="First book",
                    chapters=(Chapter(id="c1", title="Opening", duration_seconds=1),),
                ),
            )

        with (
            patch("soundbooth_backup.desktop.manifest_ownership", side_effect=lambda path: nullcontext()),
            patch.object(self.controller, "_tools"),
            patch("soundbooth_backup.desktop.verify_completed_audiobook", side_effect=verify) as checked,
        ):
            self.controller.verify_selected(["a", "b"])
            state = self.wait_idle()
        self.assertEqual(checked.call_count, 1)
        self.assertEqual(state.phase, "cancelled")
        self.assertEqual(
            {row.book_id: row.status for row in state.book_progress}, {"a": "published", "b": "cancelled"}
        )

    def test_continue_partitions_only_checked_books_from_saved_run(self):
        rows = tuple(LocalBackup(entry=entry, run_id="original") for entry in self.entries)
        self.controller._local_backups = rows
        store = MagicMock()
        store.lock.return_value.__enter__.return_value = store
        store.split_run.return_value = "checked-run"
        with (
            patch("soundbooth_backup.desktop.Store", return_value=store),
            patch.object(self.controller, "_read_local", return_value=rows),
            patch.object(self.controller, "_resume_run", return_value="Finished") as resumed,
        ):
            self.controller.backup_selected("secret", ["a"], self.root)
            state = self.wait_idle()
        store.split_run.assert_called_once_with("original", {"a"})
        self.assertEqual(resumed.call_args.args[1], "checked-run")
        self.assertEqual(state.phase, "complete")
        self.assertEqual([row.book_id for row in state.book_progress], ["a"])

    def test_continue_attempts_other_checked_runs_after_one_fails(self):
        rows = tuple(LocalBackup(entry=entry, run_id=entry.id) for entry in self.entries)
        self.controller._local_backups = rows
        store = MagicMock()
        store.lock.return_value.__enter__.return_value = store
        store.split_run.side_effect = lambda run_id, selected: run_id
        with (
            patch("soundbooth_backup.desktop.Store", return_value=store),
            patch.object(self.controller, "_read_local", return_value=rows),
            patch.object(
                self.controller, "_resume_run", side_effect=[BackupError("Synthetic failure"), "Finished"]
            ) as resumed,
        ):
            self.controller.backup_selected("secret", ["a", "b"], self.root)
            state = self.wait_idle()
        self.assertEqual([call.args[1] for call in resumed.call_args_list], ["a", "b"])
        self.assertEqual(state.phase, "failed")
        self.assertEqual(
            {row.book_id: row.status for row in state.book_progress}, {"a": "failed", "b": "published"}
        )

    def test_missing_root_history_does_not_create_backup_folder(self):
        self.controller.refresh_local(self.root)
        state = self.wait_idle()
        self.assertFalse(self.root.exists())
        self.assertEqual(state.local_backups, ())

    def test_unified_backup_resumes_unfinished_and_starts_new_checked_books(self):
        self.load()
        rows = (LocalBackup(self.entries[0], run_id="original"),)
        self.controller._local_backups = rows
        store = MagicMock()
        store.lock.return_value.__enter__.return_value = store
        store.split_run.return_value = "checked-run"
        with (
            patch("soundbooth_backup.desktop.Store", return_value=store),
            patch.object(self.controller, "_read_local", return_value=rows),
            patch.object(self.controller, "_resume_run", return_value="Resumed") as resumed,
            patch.object(self.controller, "_backup_entries", return_value="Downloaded") as fresh,
        ):
            self.controller.backup_selected("secret", ["a", "b"], self.root)
            state = self.wait_idle()
        store.split_run.assert_called_once_with("original", {"a"})
        self.assertEqual(resumed.call_args.args[1], "checked-run")
        self.assertEqual([entry.id for entry in fresh.call_args.args[1]], ["b"])
        self.assertEqual(state.phase, "complete")
        self.assertEqual({row.book_id for row in state.book_progress}, {"a", "b"})

    def test_backup_keeps_requested_order_across_interleaved_fresh_and_saved_work(self):
        self.entries = [LibraryEntry(id=key, title=key.upper()) for key in ("d", "b", "a", "c")]
        self.load()
        known = {entry.id: entry for entry in self.entries}
        rows = tuple(LocalBackup(known[key], run_id="original") for key in ("b", "d"))
        self.controller._local_backups = rows
        store = MagicMock()
        store.lock.return_value.__enter__.return_value = store
        store.split_run.side_effect = ["selected-b", "selected-d"]
        store.list_runs.return_value = [
            {
                "id": "remaining",
                "status": "Resumable",
                "books": [],
                "settings": {"entries": [known["d"].model_dump(mode="json")]},
            }
        ]
        calls = []

        def fresh(token, entries, *args):
            calls.append(("fresh", [entry.id for entry in entries]))
            return "Completed"

        def resume(token, run_id, *args, entry_order=None):
            calls.append(("resume", entry_order))
            return "Completed"

        with (
            patch("soundbooth_backup.desktop.Store", return_value=store),
            patch.object(self.controller, "_read_local", return_value=rows),
            patch.object(self.controller, "_resume_run", side_effect=resume),
            patch.object(self.controller, "_backup_entries", side_effect=fresh),
        ):
            self.controller.backup_selected("secret", ["a", "b", "c", "d"], self.root)
            state = self.wait_idle()
        self.assertEqual(state.phase, "complete")
        self.assertEqual(calls, [("fresh", ["a"]), ("resume", ["b"]), ("fresh", ["c"]), ("resume", ["d"])])
        self.assertEqual(
            [call.args for call in store.split_run.call_args_list],
            [("original", {"b"}), ("remaining", {"d"})],
        )

    def test_replacement_starts_fresh_even_for_a_downloaded_book(self):
        from soundbooth_backup.service import Options

        self.load()
        rows = (LocalBackup(self.entries[0], audiobook=Path("/saved/a.m4b"), run_id="old-cleanup"),)
        self.controller._local_backups = rows
        with (
            patch.object(self.controller, "_read_local", return_value=rows),
            patch.object(
                self.controller, "_resume_run", side_effect=AssertionError("Do not resume a replacement")
            ),
            patch.object(self.controller, "_backup_entries", return_value="Downloaded") as fresh,
        ):
            self.controller.backup_selected("secret", ["a"], self.root, Options(replace_backups=True))
            state = self.wait_idle()
        self.assertEqual(state.phase, "complete")
        self.assertEqual([entry.id for entry in fresh.call_args.args[1]], ["a"])
        self.assertTrue(fresh.call_args.args[3].replace_backups)
