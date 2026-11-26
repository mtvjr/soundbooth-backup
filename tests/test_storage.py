from soundbooth_backup.models import AudioSettings
from soundbooth_backup.platform import open_writer_lock
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from soundbooth_backup.errors import IntegrityFailure, OwnershipError, StorageFailure
from soundbooth_backup.models import AudioEvidence, Book, Chapter
from soundbooth_backup.storage import Store
from soundbooth_backup.filesystem import hash_file
from soundbooth_backup.bundles import export_bundle
from soundbooth_backup.manifests import read_manifest, resolve_asset, verify_files


class Crash(BaseException):
    pass


class StorageTests(unittest.TestCase):
    def test_damaged_old_generation_does_not_block_inventory_or_delete(self):
        from soundbooth_backup.inventory import read_inventory
        from soundbooth_backup.models import LibraryEntry

        old, asset = self.ready()
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            current = self.publish(store, run, asset, b"new audiobook")
            store.set_run_status(run, "Published")
        (old.parent / "audiobook.m4b").write_bytes(b"damaged")
        with Store(self.root).lock() as store:
            self.assertEqual(read_inventory(store)[0].manifest, current)
            store.delete_selected([LibraryEntry(id=self.book.id, title=self.book.title)])
            self.assertIsNone(store.current_manifest_path(self.book.id))

    def test_inventory_and_plain_reopen_do_not_hash_media(self):
        from soundbooth_backup.inventory import read_inventory

        self.ready()
        with patch("soundbooth_backup.filesystem.hash_file", wraps=hash_file) as hashing:
            with Store(self.root).lock() as store:
                self.assertEqual(len(read_inventory(store)), 1)
            self.assertEqual(hashing.call_count, 0)

    def test_rebuild_replaces_unmodified_visible_copy_but_preserves_user_edits(self):
        old, asset = self.ready()
        with Store(self.root).lock() as store:
            visible = store.visible_audiobook(old)
            run = store.create_run([self.book], {})
            current = self.publish(store, run, asset, b"new audiobook")
            self.assertEqual(store.visible_audiobook(current), visible)
            self.assertEqual(len(list(self.root.glob("*.m4b"))), 1)
            visible.write_bytes(b"user edit")
            newer = self.publish(store, run, asset, b"another audiobook")
            self.assertNotEqual(store.visible_audiobook(newer), visible)
            self.assertEqual(visible.read_bytes(), b"user edit")

    def test_missing_publication_staging_is_terminal_and_retryable(self):
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            asset = self.source(store, run)
            store.fault_hook = lambda stage: (
                (_ for _ in ()).throw(Crash()) if stage == "publication_prepared" else None
            )
            with self.assertRaises(Crash):
                self.publish(store, run, asset)
            journal = next((store.root / "publications").glob("*.json"))
            shutil.rmtree(store.root / json.loads(journal.read_text())["staging"])
        with Store(self.root).lock() as store:
            self.assertFalse(journal.exists())
            self.assertTrue(self.publish(store, run, asset).exists())

    def test_missing_current_protection_clears_after_repair_but_lost_ledger_requires_acknowledgement(self):
        path, _ = self.ready()
        pointer = path.parent.parent.parent / "CURRENT"
        pointer.unlink()
        with Store(self.root).lock() as store:
            self.assertIsNotNone(
                store.db.execute("SELECT 1 FROM storage_meta WHERE key='cleanup_disabled'").fetchone()
            )
        pointer.write_text(path.parent.name + "\n")
        with Store(self.root).lock() as store:
            self.assertIsNone(
                store.db.execute("SELECT 1 FROM storage_meta WHERE key='cleanup_disabled'").fetchone()
            )
            with store.db:
                store.db.execute("INSERT INTO storage_meta VALUES('cleanup_disabled','lost run ledger')")
            store.reconcile()
            with self.assertRaises(StorageFailure):
                store.cleanup()
            store.reset_recovery()
            store.cleanup()

    def test_split_recovers_without_duplicate_children_at_each_boundary(self):
        from soundbooth_backup.models import LibraryEntry

        for boundary in (
            "split_prepared",
            "split_child_created",
            "split_stage_moved",
            "split_parent_abandoned",
        ):
            with self.subTest(boundary=boundary):
                root = self.base / boundary
                other = self.book.model_copy(update={"id": "b2"})
                with Store(root).lock() as store:
                    entries = [
                        LibraryEntry(id=book.id, title=book.title).model_dump(mode="json")
                        for book in (self.book, other)
                    ]
                    run = store.create_run([self.book, other], {"entries": entries})
                    (store.stage(run, self.book.id) / "partial").write_bytes(b"saved work")

                    def fault(stage, expected=boundary):
                        if stage == expected:
                            raise Crash()

                    store.fault_hook = fault
                    with self.assertRaises(Crash):
                        store.split_run(run, {self.book.id})
                with Store(root).lock() as recovered:
                    self.assertEqual(recovered.load_run(run)["status"], "Abandoned")
                    children = [row for row in recovered.list_runs() if row["id"] != run]
                    self.assertEqual(len(children), 2)
                    child = next(row for row in children if row["books"][0]["id"] == self.book.id)
                    self.assertEqual(
                        (recovered.stage(child["id"], self.book.id) / "partial").read_bytes(), b"saved work"
                    )
                    self.assertFalse(list((recovered.root / "splits").glob("*.json")))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "backup"
        self.chapter = Chapter(id="c1", title="The beginning", duration_seconds=1.25)
        self.book = Book(id="b1", title="A book", chapters=(self.chapter,), author="An author")
        self.evidence = AudioEvidence(frames=60000, normalization="normalization-v1")

    def source(self, store, run, data=b"original mp3 bytes", chapter=None):
        chapter = chapter or self.chapter
        scratch = store.stage(run, self.book.id) / "source.part"
        scratch.write_bytes(data)
        return store.adopt(scratch, self.book.id, chapter, "source", self.evidence, run)

    def publish(self, store, run, asset, data=b"validated audiobook bytes"):
        output = store.stage(run, self.book.id) / "output.m4b"
        output.write_bytes(data)
        return store.publish(
            self.book,
            [asset],
            None,
            output,
            AudioSettings(bitrate_kbps=192),
            run,
            self.evidence.normalization,
        )

    def ready(self):
        store = Store(self.root)
        with store.lock():
            run = store.create_run([self.book], {})
            asset = self.source(store, run)
            manifest = self.publish(store, run, asset)
            store.set_run_status(run, "Published")
        return manifest, asset

    def test_manifest_returns_typed_validated_values(self):
        from soundbooth_backup.models import Asset
        from soundbooth_backup.records import AudioRecord

        path, _ = self.ready()
        manifest = read_manifest(path)
        self.assertIsInstance(manifest.book, Book)
        self.assertIsInstance(manifest.sources, tuple)
        self.assertIsInstance(manifest.sources[0], Asset)
        self.assertIsInstance(manifest.audio, AudioRecord)
        self.assertIsInstance(manifest.settings, AudioSettings)
        self.assertEqual(manifest.assets, manifest.sources)

    def test_invalid_evidence_update_cannot_reach_the_database(self):
        from types import SimpleNamespace
        from pydantic import ValidationError

        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            asset = self.source(store, run)
            with self.assertRaises(ValidationError):
                store.update_evidence(asset, SimpleNamespace(frames=-1, normalization="version"))
            self.assertEqual(store.find_source(self.book.id, self.chapter).frames, asset.frames)

    def test_user_files_are_named_verified_independent_copies_with_hidden_metadata(self):
        manifest, _ = self.ready()
        public = self.root / "An author - A book.m4b"
        self.assertEqual(public.read_bytes(), (manifest.parent / "audiobook.m4b").read_bytes())
        self.assertNotEqual(public.stat().st_ino, (manifest.parent / "audiobook.m4b").stat().st_ino)
        self.assertEqual({p.name for p in self.root.iterdir()}, {".soundbooth", public.name})
        with Store(self.root).lock(exclusive=False) as store:
            self.assertEqual(store.visible_audiobook(manifest), public)
        stamp = public.stat().st_mtime_ns
        with Store(self.root).lock():
            pass
        self.assertEqual(public.stat().st_mtime_ns, stamp)

    def test_restart_relinks_renamed_audiobook_by_checksum_without_copying(self):
        manifest, _ = self.ready()
        renamed = self.root / "my renamed book.m4b"
        (self.root / "An author - A book.m4b").rename(renamed)
        with patch("soundbooth_backup.storage.copy_file", side_effect=AssertionError("Should relink")):
            with Store(self.root).lock() as store:
                self.assertEqual(store.visible_audiobook(manifest), renamed)
        self.assertEqual(list(self.root.glob("*.m4b")), [renamed])

    def test_missing_visible_index_is_rebuilt_from_checksums(self):
        manifest, _ = self.ready()
        (Store(self.root).root / "downloads.json").unlink()
        with patch("soundbooth_backup.storage.copy_file", side_effect=AssertionError("Should relink")):
            with Store(self.root).lock() as store:
                self.assertTrue(store.visible_audiobook(manifest).exists())

    def test_insufficient_space_preserves_generation_and_recovers_later(self):
        manifest, _ = self.ready()
        (self.root / "An author - A book.m4b").unlink()
        with patch("soundbooth_backup.storage.shutil.disk_usage") as usage:
            usage.return_value.free = 0
            with Store(self.root).lock() as store:
                self.assertTrue(any("free space" in warning for warning in store.warnings))
        self.assertTrue((manifest.parent / "audiobook.m4b").exists())
        with Store(self.root).lock() as store:
            self.assertTrue(store.visible_audiobook(manifest).exists())

    def test_edited_user_file_is_preserved_and_verified_copy_restored(self):
        manifest, _ = self.ready()
        original = self.root / "An author - A book.m4b"
        original.write_bytes(b"user modification")
        with Store(self.root).lock() as store:
            restored = store.visible_audiobook(manifest)
        self.assertNotEqual(original, restored)
        self.assertEqual(original.read_bytes(), b"user modification")
        self.assertEqual(restored.read_bytes(), (manifest.parent / "audiobook.m4b").read_bytes())

    def test_unrelated_filename_collision_is_never_overwritten(self):
        self.root.mkdir()
        collision = self.root / "An author - A book.m4b"
        collision.write_bytes(b"user owned unrelated audio")
        manifest, _ = self.ready()
        with Store(self.root).lock(exclusive=False) as store:
            self.assertNotEqual(store.visible_audiobook(manifest), collision)
        self.assertEqual(collision.read_bytes(), b"user owned unrelated audio")

    def test_unsafe_and_long_descriptive_names_are_safe_on_disk(self):
        self.book = Book(id="b1", title="../" + "\u2603" * 300, chapters=(self.chapter,), author="A/B:C\n")
        manifest, _ = self.ready()
        with Store(self.root).lock(exclusive=False) as store:
            path = store.visible_audiobook(manifest)
        self.assertEqual(path.parent, self.root)
        self.assertLessEqual(len(path.name.encode()), 255)
        self.assertNotIn(":", path.name)
        self.assertNotIn("\n", path.name)

    def test_required_ownership_and_compatible_readers(self):
        store = Store(self.root)
        with self.assertRaises(OwnershipError):
            store.create_run([], {})
        with store.lock():
            with self.assertRaises(OwnershipError):
                with Store(self.root).lock():
                    pass
            with self.assertRaises(OwnershipError):
                with Store(self.root).lock(exclusive=False):
                    pass
        with store.lock(exclusive=False):
            with Store(self.root).lock(exclusive=False):
                pass
            with self.assertRaises(OwnershipError):
                store.create_run([], {})

    def test_shared_database_reads_support_folder_names_with_uri_characters(self):
        root = self.base / "Books #1? archive 雪"
        with Store(root).lock() as store:
            run = store.create_run([self.book], {})
            store.set_run_status(run, "Resumable")
        with Store(root).lock(exclusive=False) as reader:
            self.assertEqual(reader.load_run(run)["status"], "Resumable")
            self.assertEqual(reader.list_runs()[0]["id"], run)

    def test_checksums_are_shared_within_ownership_and_discarded_between_operations(self):
        manifest, _ = self.ready()
        store = Store(self.root)
        with patch("soundbooth_backup.filesystem.hash_file", wraps=hash_file) as hashing:
            with store.lock():
                store.verify(manifest)
                store.visible_audiobook(manifest)
                baseline = hashing.call_count
                store.current(self.book.id)
                store.verify(manifest)
                store.find_source(self.book.id, self.chapter)
                store.visible_audiobook(manifest)
                self.assertEqual(hashing.call_count, baseline)
            with store.lock():
                self.assertEqual(hashing.call_count, baseline)
                store.verify(manifest)
                self.assertGreater(hashing.call_count, baseline)

    def test_selected_folder_named_soundbooth_is_not_reinterpreted_as_internal_storage(self):
        selected = self.base / ".soundbooth"
        with Store(selected).lock() as store:
            self.assertEqual(store.download_root, selected)
            self.assertEqual(store.root, selected / ".soundbooth")
            self.assertEqual(Store.from_storage(store.root).download_root, selected)

    def test_source_identity_ignores_label_but_detects_revision(self):
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            asset = self.source(store, run)
            renamed = Chapter(id="c1", title="Corrected label", duration_seconds=1.25)
            self.assertEqual(store.find_source("b1", renamed), asset)
            revised = Chapter(id="c1", title="Corrected label", duration_seconds=1.25, revision="2")
            self.assertIsNone(store.find_source("b1", revised))
            store.asset_path(asset).write_bytes(b"corruption")
            with self.assertRaises(IntegrityFailure):
                store.find_source("b1", self.chapter)

    def test_run_statistics_count_unique_effective_pins_and_support_shared_reads(self):
        with Store(self.root).lock() as store:
            with patch("soundbooth_backup.storage.time.time", return_value=100):
                run = store.create_run([self.book], {})
            asset = self.source(store, run)
            store.pin_assets(run, [asset, asset])
            with patch("soundbooth_backup.storage.time.time", return_value=160):
                statistics = store.run_statistics(run)
            self.assertEqual(statistics["age_seconds"], 60)
            self.assertEqual(statistics["pinned_assets"], 1)
            self.assertEqual(statistics["pinned_bytes"], asset.size)
            self.assertEqual(statistics["referenced_bytes"], asset.size)
        with Store(self.root).lock(exclusive=False) as reader:
            self.assertEqual(reader.run_statistics(run)["pinned_bytes"], asset.size)
            with self.assertRaises(OwnershipError):
                _ = reader.db
        with Store(self.root).lock() as store:
            for status in ("Published", "Abandoned"):
                store.set_run_status(run, status)
                statistics = store.run_statistics(run)
                self.assertEqual(statistics["pinned_assets"], 0)
                self.assertEqual(statistics["pinned_bytes"], 0)
                self.assertEqual(statistics["referenced_assets"], 1)
                self.assertEqual(statistics["referenced_bytes"], asset.size)
            store.cleanup(apply=True)
            self.assertEqual(store.run_statistics(run)["referenced_bytes"], 0)
        with self.assertRaises(OwnershipError):
            store.run_statistics(run)
        with self.assertRaises(OwnershipError):
            _ = store.db

    def test_adoption_recovery_at_every_durable_boundary(self):
        for step in ("adoption_journal", "adoption_object", "adoption_database", "adoption_finished"):
            with self.subTest(step=step):
                root = self.base / step
                store = Store(root)
                with store.lock():
                    run = store.create_run([self.book], {})

                    def fault(actual, expected=step):
                        if actual == expected:
                            raise Crash()

                    store.fault_hook = fault
                    with self.assertRaises(Crash):
                        self.source(store, run)
                with Store(root).lock() as recovered:
                    asset = recovered.find_source(self.book.id, self.chapter)
                    self.assertIsNotNone(asset)
                    self.assertEqual(asset.frames, 60000)
                    self.assertEqual(recovered.load_run(run)["status"], "Resumable")
                    self.assertEqual(list((Store(root).root / "adoptions").glob("*.json")), [])
                    self.assertEqual(recovered.cleanup()["assets"], 0)
                    self.assertEqual(recovered.asset_path(asset).stat().st_nlink, 1)
                    self.assertFalse((Store(root).root / "staging" / run / "b1/source.part").exists())
                    self.assertEqual(recovered.find_run_source(run, "b1", self.chapter), asset)

    def test_run_sources_are_captured_separately_from_global_reuse_and_other_runs(self):
        with Store(self.root).lock() as store:
            first = store.create_run([self.book], {})
            original = self.source(store, first, b"first capture")
            refreshed_run = store.create_run([self.book], {"refresh_sources": True})
            self.assertIsNone(store.find_run_source(refreshed_run, "b1", self.chapter))
            refreshed = self.source(store, refreshed_run, b"refreshed capture")
            self.assertEqual(store.find_source("b1", self.chapter), refreshed)
            self.assertEqual(store.find_run_source(first, "b1", self.chapter), original)
            self.assertEqual(store.find_run_source(refreshed_run, "b1", self.chapter), refreshed)
            self.assertIsNone(store.find_run_source(first, "other", self.chapter))
            self.assertIsNone(
                store.find_run_source(first, "b1", Chapter(id="other", title="Other", duration_seconds=1.0))
            )
            reused_run = store.create_run([self.book], {})
            store.capture_source(reused_run, "b1", self.chapter, original)
            self.assertEqual(store.find_run_source(reused_run, "b1", self.chapter), original)
            with self.assertRaises(IntegrityFailure):
                store.capture_source(first, "b1", self.chapter, refreshed)
            with self.assertRaises(IntegrityFailure):
                store.capture_source(
                    first, "b1", Chapter(id="other", title="Other", duration_seconds=1.0), original
                )
            with self.assertRaises(IntegrityFailure):
                self.source(store, first, b"cannot replace frozen capture")
            updated = store.update_evidence(
                original, AudioEvidence(frames=60001, normalization="normalization-v2")
            )
            self.assertEqual(store.find_run_source(first, "b1", self.chapter), updated)
            self.assertEqual(store.find_run_source(reused_run, "b1", self.chapter), updated)
            self.assertEqual(store.find_run_source(refreshed_run, "b1", self.chapter), refreshed)
        with Store(self.root).lock() as recovered:
            self.assertEqual(recovered.find_run_source(first, "b1", self.chapter), updated)
            recovered.asset_path(updated).write_bytes(b"corruption")
            with self.assertRaises(IntegrityFailure):
                recovered.find_run_source(first, "b1", self.chapter)

    def test_adoption_and_publication_consume_scratch_without_full_file_copies(self):
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            scratch = store.stage(run, "b1") / "source.part"
            scratch.write_bytes(b"original mp3 bytes")
            source_inode = scratch.stat().st_ino
            with (
                patch("soundbooth_backup.storage.copy_file", side_effect=AssertionError("unexpected copy")),
                patch.object(store, "expose_audiobook"),
            ):
                asset = store.adopt(scratch, "b1", self.chapter, "source", self.evidence, run)
                self.assertEqual(store.asset_path(asset).stat().st_ino, source_inode)
                self.assertEqual(store.asset_path(asset).stat().st_nlink, 1)
                self.assertFalse(scratch.exists())
                output = store.stage(run, "b1") / "output.m4b"
                output.write_bytes(b"validated audiobook")
                output_inode = output.stat().st_ino
                manifest = store.publish(
                    self.book, [asset], None, output, AudioSettings(), run, self.evidence.normalization
                )
                self.assertFalse(output.exists())
                installed = manifest.parent / "audiobook.m4b"
                self.assertEqual(installed.stat().st_ino, output_inode)
                self.assertEqual(installed.stat().st_nlink, 1)
                newer = self.publish(store, run, asset, b"newer audiobook")
                (newer.parent / "audiobook.m4b").write_bytes(b"user edit")
                self.assertEqual(installed.read_bytes(), b"validated audiobook")

    def test_owned_candidates_cannot_alias_other_files(self):
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            asset = self.source(store, run)
            scratch = store.stage(run, "b1") / "source.part"
            os.link(store.asset_path(asset), scratch)
            with self.assertRaises(IntegrityFailure):
                store.adopt(scratch, "b1", self.chapter, "source", self.evidence, run)
            scratch.unlink()
            old = self.publish(store, run, asset)
            output = store.stage(run, "b1") / "output.m4b"
            os.link(old.parent / "audiobook.m4b", output)
            with self.assertRaises(IntegrityFailure):
                store.publish(
                    self.book, [asset], None, output, AudioSettings(), run, self.evidence.normalization
                )
            self.assertEqual(store.current("b1"), old)

    def test_publication_recovery_at_every_durable_boundary(self):
        steps = (
            "publication_prepared",
            "publication_installed",
            "publication_available",
            "publication_current",
            "visible_file_installed",
            "publication_finalized",
        )
        for step in steps:
            with self.subTest(step=step):
                root = self.base / step
                store = Store(root)
                with store.lock():
                    run = store.create_run([self.book], {})
                    asset = self.source(store, run)
                    old = self.publish(store, run, asset, b"old valid audiobook")

                    def fault(actual, expected=step):
                        if actual == expected:
                            raise Crash()

                    store.fault_hook = fault
                    with self.assertRaises(Crash):
                        self.publish(store, run, asset, b"new valid audiobook")
                with Store(root).lock() as recovered:
                    current = recovered.current(self.book.id)
                    value = verify_files(current)
                    self.assertNotEqual(current, old)
                    self.assertEqual(value.previous_generation, old.parent.name)
                    self.assertTrue(old.exists())
                    self.assertEqual(list((Store(root).root / "publications").glob("*.json")), [])

    def test_conflicting_later_pointer_never_rewinds(self):
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            asset = self.source(store, run)
            old = self.publish(store, run, asset, b"old")
            later = self.publish(store, run, asset, b"later")
            # Create an interrupted candidate whose prior was old. CURRENT was
            # subsequently advanced by another completed publication.
            (Store(self.root).root / "books/b1/CURRENT").write_text(old.parent.name + "\n")

            def fault(step):
                if step == "publication_installed":
                    raise Crash()

            store.fault_hook = fault
            with self.assertRaises(Crash):
                self.publish(store, run, asset, b"candidate")
            (Store(self.root).root / "books/b1/CURRENT").write_text(later.parent.name + "\n")
        with Store(self.root).lock() as recovered:
            self.assertEqual(recovered.current("b1"), later)
            self.assertTrue(any("conflict" in warning for warning in recovered.warnings))
            value = read_manifest(later)
            self.assertEqual(value.previous_generation, old.parent.name)

    def test_completed_generation_survives_later_publication_and_shared_read(self):
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            asset = self.source(store, run)
            completed = self.publish(store, run, asset)
            later_run = store.create_run([self.book], {})
            later = self.publish(store, later_run, asset, b"later audiobook")
            self.assertEqual(store.completed_generation(run, "b1"), completed)
            self.assertEqual(store.completed_generation(later_run, "b1"), later)
            self.assertEqual(store.current("b1"), later)
        with Store(self.root).lock(exclusive=False) as reader:
            self.assertEqual(reader.completed_generation(run, "b1"), completed)
        (completed.parent / "audiobook.m4b").write_bytes(b"corrupted")
        with Store(self.root).lock(exclusive=False) as reader:
            with self.assertRaises(IntegrityFailure):
                reader.completed_generation(run, "b1")

    def test_completed_generation_requires_successful_pointer_and_rejects_ambiguity(self):
        with Store(self.root).lock() as store:
            old_run = store.create_run([self.book], {})
            asset = self.source(store, old_run)
            old = self.publish(store, old_run, asset)
            pending_run = store.create_run([self.book], {})

            def fault(step):
                if step == "publication_available":
                    raise Crash()

            store.fault_hook = fault
            with self.assertRaises(Crash):
                self.publish(store, pending_run, asset, b"pending audiobook")
            self.assertIsNone(store.completed_generation(pending_run, "b1"))
            self.assertEqual(store.current("b1"), old)
        with Store(self.root).lock() as recovered:
            completed = recovered.completed_generation(pending_run, "b1")
            self.assertEqual(completed, recovered.current("b1"))
            self.publish(recovered, pending_run, asset, b"ambiguous audiobook")
            with self.assertRaises(IntegrityFailure):
                recovered.completed_generation(pending_run, "b1")

    def test_completed_generation_uses_current_evidence_after_ledger_loss(self):
        manifest, _ = self.ready()
        run = read_manifest(manifest).run_id
        (Store(self.root).root / "state.sqlite3").unlink()
        with Store(self.root).lock() as recovered:
            self.assertEqual(recovered.completed_generation(run, "b1"), manifest)

    def test_completed_generation_excludes_conflicting_candidate(self):
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            asset = self.source(store, run)
            old = self.publish(store, run, asset)
            later_run = store.create_run([self.book], {})
            later = self.publish(store, later_run, asset, b"later")
            pending_run = store.create_run([self.book], {})
            pointer = Store(self.root).root / "books/b1/CURRENT"
            pointer.write_text(old.parent.name + "\n")

            def fault(step):
                if step == "publication_available":
                    raise Crash()

            store.fault_hook = fault
            with self.assertRaises(Crash):
                self.publish(store, pending_run, asset, b"conflicting candidate")
            pointer.write_text(later.parent.name + "\n")
        with Store(self.root).lock() as recovered:
            self.assertIsNone(recovered.completed_generation(pending_run, "b1"))
            self.assertEqual(recovered.current("b1"), later)

    def test_dedup_checks_existing_object_and_never_overwrites(self):
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            asset = self.source(store, run)
            again = self.source(store, run)
            self.assertEqual(asset.sha256, again.sha256)
            self.assertEqual(len(list((Store(self.root).root / "objects").glob("*/*"))), 1)
            store.asset_path(asset).write_bytes(b"corrupt existing original")
            with self.assertRaises(IntegrityFailure):
                self.source(store, run)
            self.assertEqual(store.asset_path(asset).read_bytes(), b"corrupt existing original")

    def test_export_roundtrip_after_original_root_removed(self):
        manifest, asset = self.ready()
        destination = self.base / "exported"
        export_bundle(manifest, destination)
        moved = self.base / "elsewhere"
        destination.rename(moved)
        shutil.rmtree(self.root)
        value = verify_files(moved)
        self.assertEqual(value.representation, "portable")
        self.assertEqual(value.sources[0].sha256, asset.sha256)
        self.assertEqual(resolve_asset(moved, value.sources[0]).read_bytes(), b"original mp3 bytes")
        self.assertNotIn(str(self.root), (moved / "manifest.json").read_text())
        self.assertNotIn("objects/", (moved / "manifest.json").read_text())

    def test_export_refuses_existing_empty_and_nonempty_destinations(self):
        manifest, _ = self.ready()
        for contents in (False, True):
            destination = self.base / ("nonempty" if contents else "empty")
            destination.mkdir()
            if contents:
                (destination / "precious").write_text("keep me")
            with self.assertRaises(StorageFailure):
                export_bundle(manifest, destination)
            if contents:
                self.assertEqual((destination / "precious").read_text(), "keep me")

    def test_verify_is_independent_of_database(self):
        manifest, _ = self.ready()
        (Store(self.root).root / "state.sqlite3").unlink()
        value = verify_files(manifest)
        self.assertEqual(value.book.id, self.book.id)
        with Store(self.root).lock() as recovered:
            self.assertEqual(recovered.current("b1"), manifest)
            self.assertIsNotNone(recovered.find_source("b1", self.chapter))
            with self.assertRaises(StorageFailure):
                recovered.cleanup(apply=True)

    def test_database_corruption_rebuilds_inventory_conservatively(self):
        manifest, _ = self.ready()
        (Store(self.root).root / "state.sqlite3").write_bytes(b"not a database")
        with Store(self.root).lock() as recovered:
            self.assertEqual(recovered.current("b1"), manifest)
            self.assertTrue(any((Store(self.root).root / "quarantine").iterdir()))
            with self.assertRaises(StorageFailure):
                recovered.cleanup()

    def test_traversal_and_symlink_rejected(self):
        manifest, _ = self.ready()
        destination = self.base / "portable"
        export_bundle(manifest, destination)
        value = json.loads((destination / "manifest.json").read_text())
        source = value["sources"][0]
        real = destination / source["relative_path"]
        outside = self.base / "outside"
        real.rename(outside)
        try:
            real.symlink_to(outside)
        except OSError:
            self.skipTest("Creating symbolic links is unavailable for this user")
        with self.assertRaises(IntegrityFailure):
            verify_files(destination)
        real.unlink()
        outside.rename(real)
        source["relative_path"] = "assets/../../outside"
        (destination / "manifest.json").write_text(json.dumps(value))
        with self.assertRaises(IntegrityFailure):
            verify_files(destination)

    def test_managed_generation_cannot_masquerade_as_bundle(self):
        manifest, _ = self.ready()
        copy = self.base / "copy"
        shutil.copytree(manifest.parent, copy)
        with self.assertRaises(IntegrityFailure):
            verify_files(copy)

    def test_missing_current_is_not_guessed_and_cleanup_is_blocked(self):
        self.ready()
        (Store(self.root).root / "books/b1/CURRENT").unlink()
        with Store(self.root).lock() as store:
            self.assertIsNone(store.current("b1"))
            self.assertTrue(any("CURRENT missing" in x for x in store.warnings))
            with self.assertRaises(StorageFailure):
                store.cleanup(apply=True)

    def test_malformed_journal_quarantined_without_blocking_new_work(self):
        with Store(self.root).lock():
            pass
        (Store(self.root).root / "adoptions/broken.json").write_text("{")
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            self.source(store, run)
            self.assertTrue(any((Store(self.root).root / "quarantine").iterdir()))
            with self.assertRaises(StorageFailure):
                store.cleanup(apply=True)

    def test_cleanup_retains_current_previous_and_pending_assets(self):
        with Store(self.root).lock() as store:
            generations, assets = [], []
            for n in range(3):
                run = store.create_run([self.book], {})
                asset = self.source(store, run, f"source {n}".encode())
                assets.append(asset)
                generations.append(self.publish(store, run, asset, f"audiobook {n}".encode()))
                store.set_run_status(run, "Published")
            pending = store.create_run([self.book], {})
            pending_asset = self.source(store, pending, b"pending original")
            store.set_run_status(pending, "Resumable")
            preview = store.cleanup()
            self.assertEqual(preview["generations"], 1)
            self.assertEqual(preview["assets"], 1)
            self.assertTrue(generations[0].exists())
            applied = store.cleanup(apply=True)
            self.assertEqual(preview["paths"], applied["paths"])
            self.assertFalse(generations[0].exists())
            self.assertFalse(store.asset_path(assets[0]).exists())
            for generation in generations[1:]:
                verify_files(generation)
            self.assertTrue(store.asset_path(pending_asset).exists())
            store.abandon(pending)
            self.assertEqual(store.cleanup()["assets"], 1)
            store.cleanup(apply=True)
            self.assertFalse(store.asset_path(pending_asset).exists())

    def test_cleanup_preserves_completed_books_of_resumable_run_until_abandoned(self):
        with Store(self.root).lock() as store:
            partial_run = store.create_run(
                [self.book, Book(id="b2", title="Pending book", chapters=(self.chapter,))], {}
            )
            original = self.source(store, partial_run, b"partial run source")
            completed = self.publish(store, partial_run, original)
            store.set_run_status(partial_run, "Resumable")
            for n in range(2):
                run = store.create_run([self.book], {})
                asset = self.source(store, run, f"new source {n}".encode())
                self.publish(store, run, asset, f"new audiobook {n}".encode())
                store.set_run_status(run, "Published")
            self.assertEqual(store.cleanup(apply=True)["generations"], 0)
            self.assertEqual(store.completed_generation(partial_run, "b1"), completed)
            self.assertTrue(store.asset_path(original).exists())
            store.abandon(partial_run)
            result = store.cleanup(apply=True)
            self.assertEqual(result["generations"], 1)
            self.assertEqual(result["assets"], 1)
            self.assertFalse(completed.exists())
            self.assertFalse(store.asset_path(original).exists())

    def test_frozen_reuse_pins_original_and_evidence_recomputed(self):
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            asset = self.source(store, run)
            store.abandon(run)
            self.assertEqual(store.cleanup()["assets"], 1)
            pending = store.create_run([], {"selected": ["b1"]})
            store.save_frozen_books(pending, [self.book])
            self.assertEqual(store.cleanup()["assets"], 0)
            updated = store.update_evidence(
                asset, AudioEvidence(frames=60001, normalization="normalization-v2")
            )
            self.assertEqual(updated.sha256, asset.sha256)
            self.assertEqual(store.find_source("b1", self.chapter).normalization, "normalization-v2")
            with self.assertRaises(IntegrityFailure):
                store.save_frozen_books(
                    pending, [Book(id="b1", title="Changed frozen title", chapters=(self.chapter,))]
                )

    def test_unknown_objects_are_preserved(self):
        with Store(self.root).lock() as store:
            path = Store(self.root).root / "objects/aa/unknown"
            path.parent.mkdir()
            path.write_bytes(b"unknown bytes")
            result = store.cleanup(apply=True)
            self.assertEqual(result["unknown_objects_preserved"], ["objects/aa/unknown"])
            self.assertTrue(path.exists())

    def test_flush_failure_prevents_publication(self):
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            asset = self.source(store, run)
            previous = self.publish(store, run, asset)
            with patch("soundbooth_backup.storage.sync_file", side_effect=OSError("flush failed")):
                with self.assertRaises(OSError):
                    self.publish(store, run, asset, b"new output")
            self.assertEqual(store.current("b1"), previous)

    def test_candidate_must_be_in_run_owned_staging(self):
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            outside = self.base / "outside"
            outside.write_bytes(b"not owned")
            with self.assertRaises(IntegrityFailure):
                store.adopt(outside, "b1", self.chapter, "source", self.evidence, run)

    def test_cover_is_frozen_per_run_and_book(self):
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            other = store.create_run([self.book], {})
            path = store.stage(run, "b1") / "cover.jpg"
            path.write_bytes(b"captured cover")
            asset = store.adopt(path, "b1", None, "cover", None, run)
            self.assertEqual(store.find_run_cover(run, "b1"), asset)
            self.assertIsNone(store.find_run_cover(other, "b1"))
            self.assertIsNone(store.find_run_cover(run, "b2"))
            path.write_bytes(b"changed cover")
            with self.assertRaises(IntegrityFailure):
                store.adopt(path, "b1", None, "cover", None, run)
        with Store(self.root).lock() as recovered:
            self.assertEqual(recovered.find_run_cover(run, "b1"), asset)
            self.assertEqual(recovered.asset_path(asset).read_bytes(), b"captured cover")

    def test_cover_adoption_journal_restores_frozen_association(self):
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            path = store.stage(run, "b1") / "cover.jpg"
            path.write_bytes(b"captured cover")

            def fault(step):
                if step == "adoption_object":
                    raise Crash()

            store.fault_hook = fault
            with self.assertRaises(Crash):
                store.adopt(path, "b1", None, "cover", None, run)
        with Store(self.root).lock() as recovered:
            asset = recovered.find_run_cover(run, "b1")
            self.assertEqual(recovered.asset_path(asset).read_bytes(), b"captured cover")

    def test_live_orphan_writer_blocks_mutation_but_allows_read_ownership(self):
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            lock_path = store.stage(run, "b1") / ".audio-writer.lock"
            lock_path.touch()
        fd = open_writer_lock(lock_path)
        try:
            with self.assertRaises(OwnershipError):
                with Store(self.root).lock():
                    pass
            with Store(self.root).lock(exclusive=False):
                pass
            self.assertTrue(lock_path.exists())
        finally:
            os.close(fd)
        with Store(self.root).lock():
            pass

    def test_database_loss_with_only_pending_originals_disables_cleanup(self):
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            asset = self.source(store, run)
        (Store(self.root).root / "state.sqlite3").unlink()
        with Store(self.root).lock() as recovered:
            with self.assertRaises(StorageFailure):
                recovered.cleanup(apply=True)
            self.assertTrue(recovered.asset_path(asset).exists())

    def test_cleanup_replays_after_each_boundary_and_preserves_writer_lock_inode(self):
        for step in ("cleanup_prepared", "cleanup_database", "cleanup_removed"):
            with self.subTest(step=step):
                root = self.base / step
                with Store(root).lock() as store:
                    run = store.create_run([self.book], {})
                    asset = self.source(store, run)
                    lock_path = store.stage(run, "b1") / ".audio-writer.lock"
                    lock_path.touch()
                    inode = lock_path.stat().st_ino
                    store.abandon(run)

                    def fault(actual, expected=step):
                        if actual == expected:
                            raise Crash()

                    store.fault_hook = fault
                    with self.assertRaises(Crash):
                        store.cleanup(apply=True)
                with Store(root).lock() as recovered:
                    self.assertIsNone(recovered.find_source("b1", self.chapter))
                    self.assertFalse(recovered.asset_path(asset).exists())
                    self.assertEqual(lock_path.stat().st_ino, inode)
                    self.assertFalse((Store(root).root / ".cleanup.json").exists())

    def test_cleanup_replay_finishes_generation_and_asset_retirement(self):
        for step in ("cleanup_prepared", "cleanup_database", "cleanup_removed"):
            with self.subTest(step=step):
                root = self.base / step
                with Store(root).lock() as store:
                    generations, assets = [], []
                    for n in range(3):
                        run = store.create_run([self.book], {})
                        asset = self.source(store, run, f"source {n}".encode())
                        assets.append(asset)
                        generations.append(self.publish(store, run, asset, f"audio {n}".encode()))
                        store.set_run_status(run, "Published")

                    def fault(actual, expected=step):
                        if actual == expected:
                            raise Crash()

                    store.fault_hook = fault
                    with self.assertRaises(Crash):
                        store.cleanup(apply=True)
                with Store(root).lock() as recovered:
                    self.assertFalse(generations[0].exists())
                    self.assertFalse(recovered.asset_path(assets[0]).exists())
                    self.assertEqual(recovered.current("b1"), generations[-1])
                    for path in generations[1:]:
                        verify_files(path)
                    self.assertFalse((Store(root).root / ".cleanup.json").exists())

    def test_reused_generation_is_durable_and_retained_until_run_abandoned(self):
        original, asset = self.ready()
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            store.record_generation_reuse(run, self.book, original, verify_files(original))
            store.set_run_status(run, "Resumable")
            for number in range(2):
                other = store.create_run([self.book], {})
                fresh = self.source(store, other, f"replacement {number}".encode())
                self.publish(store, other, fresh)
                store.set_run_status(other, "Published")
            current = store.current(self.book.id)
            store.cleanup(apply=True)
        with Store(self.root).lock() as recovered:
            self.assertEqual(recovered.completed_generation(run, self.book.id), original)
            self.assertEqual(recovered.current(self.book.id), current)
            self.assertEqual(recovered.find_run_source(run, self.book.id, self.chapter).sha256, asset.sha256)
            recovered.abandon(run)
            recovered.cleanup(apply=True)
            self.assertFalse(original.exists())
            self.assertIsNone(recovered.completed_generation(run, self.book.id))

    def test_completed_reuse_rejects_conflicting_frozen_sources_atomically(self):
        original, asset = self.ready()
        with Store(self.root).lock() as store:
            run = store.create_run([self.book], {})
            captured = self.source(store, run, b"this run captured different source bytes")
            manifest = verify_files(original)
            self.assertFalse(store.matches_run_captures(run, self.book.id, manifest))
            pins_before = set(store.db.execute("SELECT sha FROM pins WHERE run=?", (run,)))
            with self.assertRaises(IntegrityFailure):
                store.record_generation_reuse(run, self.book, original, manifest)
            self.assertIsNone(store.completed_generation(run, self.book.id))
            self.assertEqual(store.find_run_source(run, self.book.id, self.chapter).sha256, captured.sha256)
            self.assertEqual(set(store.db.execute("SELECT sha FROM pins WHERE run=?", (run,))), pins_before)


if __name__ == "__main__":
    unittest.main()
