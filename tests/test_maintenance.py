"""User removal keeps metadata and never deletes another book's shared files."""

from pathlib import Path
import tempfile
import unittest

from soundbooth_backup.models import AudioSettings
from soundbooth_backup.filesystem import write_json
from soundbooth_backup.inventory import read_inventory
from soundbooth_backup.maintenance import clear_cache, delete_selected
from soundbooth_backup.models import AudioEvidence, Book, Chapter, LibraryEntry
from soundbooth_backup.previews import Preview, PreviewCache
from soundbooth_backup.storage import Store


class MaintenanceTests(unittest.TestCase):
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
            self.assertEqual(clear_cache(store), 3)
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
            clear_cache(store)
            self.assertTrue(source.exists())
            store.abandon(run)
            clear_cache(store)
            self.assertFalse(source.exists())

    def test_delete_checked_books_preserves_library_and_shared_assets_for_other_books(self):
        with Store(self.root).lock() as store:
            first, audio_a, source = self.publish(store, self.entries[0])
            second, audio_b, _ = self.publish(store, self.entries[1])
            catalog = store.root / "library.json"
            write_json(catalog, {"entries": [entry.model_dump(mode="json") for entry in self.entries]})
            before = catalog.read_bytes()
            self.assertEqual(delete_selected(store, self.entries[:1]), 1)
            self.assertFalse(first.exists())
            self.assertFalse(audio_a.exists())
            self.assertTrue(audio_b.exists())
            self.assertTrue(source.exists())
            self.assertEqual([row.entry.id for row in read_inventory(store)], ["b"])
            store.verify(second)
            self.assertEqual(PreviewCache(self.root).read(self.entries[0]).cover, b"important cover")
            delete_selected(store, self.entries[1:])
            self.assertFalse(source.exists())
            self.assertFalse(audio_b.exists())
            self.assertEqual(catalog.read_bytes(), before)
        with Store(self.root).lock() as store:
            self.assertEqual(read_inventory(store), ())
