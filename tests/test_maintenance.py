"""User removal keeps metadata and never deletes another book's shared files."""

from pathlib import Path
import tempfile
import unittest

from soundbooth_backup.models import AudioSettings
from soundbooth_backup.filesystem import write_json
from soundbooth_backup.inventory import read_inventory
from soundbooth_backup.models import AudioEvidence, Book, Chapter, LibraryEntry
from soundbooth_backup.previews import Preview, PreviewCache
from soundbooth_backup.storage import Store


class MaintenanceTests(unittest.TestCase):
    def test_pending_deletion_does_not_remove_a_newer_recovered_publication(self):
        from unittest.mock import patch
        from tests.test_storage import Crash
        from soundbooth_backup.manifests import read_manifest

        with Store(self.root).lock() as store:
            old, visible, _ = self.publish(store, self.entries[0])
            with patch("soundbooth_backup.storage.remove_file", side_effect=PermissionError("busy")):
                with self.assertRaises(PermissionError):
                    store.delete_selected(self.entries[:1])
            manifest = read_manifest(old)
            run = store.create_run([manifest.book], {"entries": [self.entries[0].model_dump(mode="json")]})
            output = store.stage(run, manifest.book.id) / "replacement.m4b"
            output.write_bytes(b"new replacement audiobook")

            def interrupt(stage):
                if stage == "publication_prepared":
                    raise Crash()

            store.fault_hook = interrupt
            with self.assertRaises(Crash):
                store.publish(manifest.book, list(manifest.sources), None, output, AudioSettings(), run, "v1")
        with Store(self.root).lock() as store:
            current = store.current(self.entries[0].id)
            self.assertIsNotNone(current)
            self.assertNotEqual(current, old)
            self.assertEqual(store.visible_audiobook(current).read_bytes(), b"new replacement audiobook")
            self.assertTrue(any("superseded" in message for message in store.warnings))
            self.assertFalse((store.root / "deletions/a.json").exists())

    def test_pending_deletion_preserves_visible_files_changed_after_authorization(self):
        from unittest.mock import patch

        with Store(self.root).lock() as store:
            _, visible, _ = self.publish(store, self.entries[0])
            with patch("soundbooth_backup.storage.remove_file", side_effect=PermissionError("busy")):
                with self.assertRaises(PermissionError):
                    store.delete_selected(self.entries[:1])
            visible.write_bytes(b"user replacement file")
        with Store(self.root).lock() as store:
            self.assertIsNone(store.current_manifest_path(self.entries[0].id))
            self.assertEqual(visible.read_bytes(), b"user replacement file")

    def test_deletion_recovers_at_each_durable_boundary(self):
        from tests.test_storage import Crash

        for boundary in ("deletion_prepared", "deletion_files_removed", "deletion_database_updated"):
            with self.subTest(boundary=boundary):
                root = self.root / boundary
                with Store(root).lock() as store:
                    manifest, visible, _ = self.publish(store, self.entries[0])

                    def interrupt(stage, expected=boundary):
                        if stage == expected:
                            raise Crash()

                    store.fault_hook = interrupt
                    with self.assertRaises(Crash):
                        store.delete_selected(self.entries[:1])
                with Store(root).lock() as store:
                    self.assertIsNone(store.current_manifest_path(self.entries[0].id))
                    self.assertFalse(manifest.exists())
                    self.assertFalse(visible.exists())
                    self.assertFalse(list((store.root / "deletions").glob("*.json")))
                    self.assertEqual(read_inventory(store), ())

    def test_empty_damaged_download_can_be_deleted(self):
        with Store(self.root).lock() as store:
            _, visible, _ = self.publish(store, self.entries[0])
            visible.write_bytes(b"")
            store.delete_selected(self.entries[:1])
            self.assertFalse(visible.exists())
            self.assertIsNone(store.current_manifest_path(self.entries[0].id))

    def test_delete_failure_is_replayed_and_prior_books_are_already_committed(self):
        from unittest.mock import patch
        from soundbooth_backup.filesystem import remove_file

        with Store(self.root).lock() as store:
            _, first, _ = self.publish(store, self.entries[0])
            _, second, _ = self.publish(store, self.entries[1])

            def busy(path):
                if path == second:
                    raise PermissionError("Synthetic player owns file")
                return remove_file(path)

            with patch("soundbooth_backup.storage.remove_file", side_effect=busy):
                with self.assertRaises(PermissionError):
                    store.delete_selected(self.entries)
            self.assertFalse(first.exists())
            self.assertEqual(
                store.db.execute("SELECT count(*) FROM generations WHERE book='a'").fetchone()[0], 0
            )
            self.assertTrue(second.exists())
            self.assertTrue((store.root / "deletions/b.json").exists())
        with Store(self.root).lock() as store:
            self.assertFalse(second.exists())
            self.assertFalse((store.root / "deletions/b.json").exists())
            self.assertEqual(read_inventory(store), ())

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.entries = [LibraryEntry(id=key, title=key.upper(), author="Author") for key in ("a", "b")]

    def publish(self, store, entry):
        book = Book(
            id=entry.id,
            title=entry.title,
            chapters=(Chapter(id="c", title="Scene", duration_seconds=1),),
            author=entry.author,
        )
        run = store.create_run([book], {"entries": [entry.model_dump(mode="json")]})
        scratch = store.stage(run, book.id) / "source.mp3"
        scratch.write_bytes(b"shared original")
        asset = store.adopt(
            scratch, book.id, book.chapters[0], "source", AudioEvidence(frames=48000, normalization="v1"), run
        )
        output = store.stage(run, book.id) / "output.m4b"
        output.write_bytes((entry.id + " compiled").encode())
        path = store.publish(book, [asset], None, output, AudioSettings(), run, "v1")
        store.set_run_status(run, "Published")
        PreviewCache(self.root).save(entry, Preview(book, b"important cover"))
        return path, store.visible_audiobook(path), store.asset_path(asset)

    def test_clear_cache_reclaims_originals_but_preserves_cover_metadata_and_completed_audiobook(self):
        with Store(self.root).lock() as store:
            manifest, audiobook, source = self.publish(store, self.entries[0])
            catalog = store.root / "library.json"
            write_json(catalog, {"entries": [entry.model_dump(mode="json") for entry in self.entries]})
            before = catalog.read_bytes()
            run = store.create_run([], {})
            scratch = store.stage(run, "unfinished")
            (scratch / "chapter.partial").write_bytes(b"partial")
            (scratch / "encoding.tmp").write_bytes(b"unfinished build")
            self.assertEqual(store.clear_cache(), 3)
            self.assertTrue(audiobook.exists())
            self.assertFalse(source.exists())
            self.assertEqual(catalog.read_bytes(), before)
            self.assertEqual(PreviewCache(self.root).read(self.entries[0]).cover, b"important cover")
            store.verify_audiobook(manifest)

    def test_clear_cache_retains_shared_chapters_needed_by_unfinished_book(self):
        with Store(self.root).lock() as store:
            _, _, source = self.publish(store, self.entries[0])
            book = Book(id="b", title="B", chapters=(Chapter(id="c", title="Scene", duration_seconds=1),))
            run = store.create_run([book], {"entries": [self.entries[1].model_dump(mode="json")]})
            scratch = store.stage(run, "b") / "source.mp3"
            scratch.write_bytes(b"shared original")
            store.adopt(
                scratch, "b", book.chapters[0], "source", AudioEvidence(frames=48000, normalization="v1"), run
            )
            store.clear_cache()
            self.assertTrue(source.exists())
            store.abandon(run)
            store.clear_cache()
            self.assertFalse(source.exists())

    def test_delete_checked_books_preserves_library_and_shared_assets_for_other_books(self):
        with Store(self.root).lock() as store:
            first, audio_a, source = self.publish(store, self.entries[0])
            second, audio_b, _ = self.publish(store, self.entries[1])
            catalog = store.root / "library.json"
            write_json(catalog, {"entries": [entry.model_dump(mode="json") for entry in self.entries]})
            before = catalog.read_bytes()
            self.assertEqual(store.delete_selected(self.entries[:1]), 1)
            self.assertFalse(first.exists())
            self.assertFalse(audio_a.exists())
            self.assertTrue(audio_b.exists())
            self.assertTrue(source.exists())
            self.assertEqual([row.entry.id for row in read_inventory(store)], ["b"])
            store.verify(second)
            self.assertEqual(PreviewCache(self.root).read(self.entries[0]).cover, b"important cover")
            store.delete_selected(self.entries[1:])
            self.assertFalse(source.exists())
            self.assertFalse(audio_b.exists())
            self.assertEqual(catalog.read_bytes(), before)
        with Store(self.root).lock() as store:
            self.assertEqual(read_inventory(store), ())
