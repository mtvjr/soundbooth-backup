"""One library view combines online ownership and verified local backup state."""

from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from soundbooth_backup.models import AudioSettings
from soundbooth_backup.desktop import DesktopController
from soundbooth_backup.inventory import read_inventory
from soundbooth_backup.jobs import Ledger
from soundbooth_backup.manifests import read_manifest
from soundbooth_backup.models import AudioEvidence, Book, Chapter, LibraryEntry
from soundbooth_backup.stages import Kind, STAGES, task_count
from soundbooth_backup.storage import Store


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "Downloads"
        self.entry = LibraryEntry(
            id="book", title="Title", author="Author", series="Series", season="Season 1", ordinal="1"
        )
        self.book = Book(
            id="book",
            title="Title",
            chapters=(Chapter(id="chapter", title="Scene", duration_seconds=1),),
            author="Author",
            series="Series",
        )

    def completed(self):
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {"entries": [self.entry.model_dump(mode="json")]})
            source = store.stage(run, self.book.id) / "source.part"
            source.write_bytes(b"original fixture")
            asset = store.adopt(
                source,
                self.book.id,
                self.book.chapters[0],
                "source",
                AudioEvidence(frames=48000, normalization="v1"),
                run,
            )
            output = store.stage(run, self.book.id) / "output.m4b"
            output.write_bytes(b"compiled fixture")
            manifest = store.publish(self.book, [asset], None, output, AudioSettings(), run, "v1")
            store.set_run_status(run, "Published")
            return manifest, store.visible_audiobook(manifest)

    def wait(self, controller):
        deadline = time.monotonic() + 5
        while controller.snapshot().busy and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertFalse(controller.snapshot().busy)
        return controller.snapshot()

    def test_load_library_reconciles_selected_folder_and_relinks_renamed_file(self):
        manifest, audio = self.completed()
        renamed = audio.with_name("Renamed audiobook.m4b")
        audio.rename(renamed)
        controller = DesktopController(Path(self.temp.name) / "Other default")
        self.addCleanup(controller.shutdown)
        with (
            patch("soundbooth_backup.desktop.NetworkClient"),
            patch("soundbooth_backup.desktop.SoundboothProvider") as provider,
        ):
            provider.return_value.library.return_value = [self.entry]
            controller.load_library("session", root=self.root)
            state = self.wait(controller)
        self.assertIsNone(state.error)
        self.assertEqual(state.entries, (self.entry,))
        self.assertEqual(state.local_backups[0].audiobook, renamed)
        self.assertEqual(state.local_backups[0].manifest, manifest)
        self.assertEqual(state.local_backups[0].status, "downloaded")
        self.assertIsNone(state.local_backups[0].run_id)

    def test_failed_latest_attempt_preserves_openable_file_and_original_run(self):
        manifest, audio = self.completed()
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {"entries": [self.entry.model_dump(mode="json")]})
            with Ledger(store.db_path) as ledger:
                fetch = ledger.add(run, self.book.id, Kind.FETCH)
                ledger.state(fetch, "done")
                verify = ledger.add(run, self.book.id, Kind.VERIFY, self.book.chapters[0].id, (fetch,))
                ledger.state(verify, "failed", error="Synthetic duration failure")
            store.set_run_status(run, "Resumable")
            row = read_inventory(store)[0]
            self.assertEqual(
                (row.status, row.run_id, row.message), ("failed", run, "Synthetic duration failure")
            )
            self.assertEqual((row.manifest, row.audiobook), (manifest, audio))
            self.assertEqual(row.entry.season, "Season 1")
            self.assertEqual(row.completed_steps, 1)
            self.assertEqual(row.total_steps, 7)

    def test_successful_new_run_supersedes_older_unfinished_attempt(self):
        manifest, _ = self.completed()
        with Store(self.root).lock() as store:
            older = store.create_run([self.book], {"entries": [self.entry.model_dump(mode="json")]})
            store.set_run_status(older, "Resumable")
            latest = store.create_run([self.book], {"entries": [self.entry.model_dump(mode="json")]})
            store.record_generation_reuse(latest, self.book, manifest, read_manifest(manifest))
            store.set_run_status(latest, "Published")
            row = read_inventory(store)[0]
            self.assertEqual(row.status, "downloaded")
            self.assertIsNone(row.run_id)

    def test_saved_metadata_is_available_without_cookie_or_network(self):
        self.completed()
        controller = DesktopController(self.root)
        self.addCleanup(controller.shutdown)
        with patch("soundbooth_backup.desktop.NetworkClient", side_effect=AssertionError("No online access")):
            controller.refresh_local(self.root)
            self.wait(controller)
            controller.prioritize_details(self.book.id)
            controller.prefetch_library()
            controller._preview_future.result(timeout=3)
            state = controller.snapshot()
        self.assertIsNone(state.error)
        self.assertEqual(state.detail_book, self.book)
        with patch(
            "soundbooth_backup.desktop.read_manifest", side_effect=AssertionError("Use cached metadata")
        ):
            controller.prioritize_details(self.book.id)
            self.assertFalse(controller.snapshot().busy)
        controller.change_root(Path(self.temp.name) / "Another folder")
        self.assertEqual(controller.snapshot().local_backups, ())
        self.assertIsNone(controller.snapshot().detail_book)

    def test_stage_table_covers_every_kind_and_counts_book_tasks(self):
        self.assertEqual(set(STAGES), set(Kind))
        self.assertEqual(task_count(self.book, set()), 7)
        self.assertEqual(task_count(self.book, {Kind.CHECK_EXISTING}), 8)
