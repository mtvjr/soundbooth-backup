"""End-to-end scheduler tests using generated media and a credential-free provider."""

from __future__ import annotations

from collections import namedtuple
from contextlib import redirect_stdout
from dataclasses import replace
import io
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from soundbooth_backup.manifests import read_manifest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from soundbooth_backup import cli
from soundbooth_backup.audio import AudioTools
from soundbooth_backup.errors import (
    BlockedCapacity,
    Cancelled,
    IntegrityFailure,
    InvalidMedia,
    StorageFailure,
    UnavailableContent,
)
from soundbooth_backup.jobs import BudgetSettings, Kind, Ledger, Resources
from soundbooth_backup.models import Asset, AudioEvidence, Book, Chapter, LibraryEntry
from soundbooth_backup.provider import RemoteBook
from soundbooth_backup.service import (
    BackupService,
    Options,
    _build_with_monitor,
    validate_source_duration,
    rebuild,
    verify_backup,
)
from soundbooth_backup.storage import Store
from soundbooth_backup.bundles import export_bundle
from soundbooth_backup.manifests import resolve_asset

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"


class DurationPolicyTests(unittest.TestCase):
    def test_warning_and_failure_boundaries_for_shorter_and_longer_sources(self):
        chapter = Chapter(id="c", title="Scene 1", duration_seconds=100.0)
        for direction in (-1, 1):
            for difference in (0, 2 * 48000, 2 * 48000 + 1, 60 * 48000 - 1, 60 * 48000, 61 * 48000):
                with self.subTest(direction=direction, difference=difference):
                    evidence = AudioEvidence(frames=100 * 48000 + direction * difference, normalization="v1")
                    if difference >= 60 * 48000:
                        with self.assertRaisesRegex(InvalidMedia, "60s failure limit"):
                            validate_source_duration(chapter, evidence)
                    elif difference > 2 * 48000:
                        warning = validate_source_duration(chapter, evidence)
                        self.assertIn("Scene 1", warning)
                        self.assertIn("expected 100.000s", warning)
                        self.assertIn("using decoded duration", warning)
                    else:
                        self.assertIsNone(validate_source_duration(chapter, evidence))


class FakeClient:
    def __init__(self, payloads):
        self.payloads = payloads
        self.calls = []
        self.intervals = []
        self.failures = set()
        self.active = 0
        self.maximum_active = 0
        self.mutex = threading.Lock()
        self.before_download = lambda url: None

    def download(
        self,
        url,
        destination,
        authenticated=True,
        expected_types=None,
        max_bytes=None,
        on_headers=None,
        refresh_url=None,
    ):
        started = time.monotonic()
        with self.mutex:
            self.calls.append((url, authenticated))
            self.active += 1
            self.maximum_active = max(self.maximum_active, self.active)
        try:
            if url in self.failures:
                raise UnavailableContent("Synthetic unavailable chapter")
            data = self.payloads[url]
            if on_headers:
                on_headers(len(data))
            if max_bytes is not None and len(data) > max_bytes:
                raise InvalidMedia("Synthetic payload exceeds transfer bound")
            self.before_download(url)
            destination.write_bytes(data)
        finally:
            with self.mutex:
                self.active -= 1
                self.intervals.append((url, started, time.monotonic()))


class FakeProvider:
    def __init__(self, books, payloads):
        self.books = {book.id: book for book in books}
        self.client = FakeClient(payloads)
        self.fetches = []

    def book(self, book_id, entry=None, no_cover=False):
        self.fetches.append(book_id)
        book = self.books[book_id]
        if no_cover:
            book = book.model_copy(update={"cover_required": False})
        return RemoteBook(
            book,
            {c.id: f"{book.id}/{c.id}" for c in book.chapters},
            f"{book.id}/cover" if book.cover_required else None,
        )

    def refresh(self, frozen, entry=None):
        remote = self.book(frozen.id, entry, not frozen.cover_required)
        return replace(remote, book=frozen)


class ObservedAudio(AudioTools):
    def __init__(self):
        super().__init__(FFMPEG, FFPROBE)
        self.inspections = []
        self.before_inspection = lambda: None

    def inspect_source(self, path, cancel=None):
        start = time.monotonic()
        try:
            self.before_inspection()
            return super().inspect_source(path, cancel)
        finally:
            self.inspections.append((start, time.monotonic()))


@unittest.skipUnless(
    shutil.which(FFMPEG) is not None and shutil.which(FFPROBE) is not None, "FFmpeg tools required"
)
class ServiceTests(unittest.TestCase):
    def test_cancel_during_checkpoint_check_does_not_reschedule_download(self):
        from soundbooth_backup.filesystem import hash_file

        first_cancel = threading.Event()
        download = self.provider.client.download

        def finish(*args, **kwargs):
            path = download(*args, **kwargs)
            first_cancel.set()
            return path

        with patch.object(self.provider.client, "download", side_effect=finish):
            stopped = self.run_backup(self.entries[:1], cancel=first_cancel)
        cancel = threading.Event()

        def reject_after_cancel(path):
            _, size = hash_file(path)
            cancel.set()
            return "0" * 64, size

        with patch("soundbooth_backup.service.hash_file", side_effect=reject_after_cancel):
            report = self.run_backup(self.entries[:1], resume=stopped.run_id, cancel=cancel)
        self.assertTrue(report.cancelled)
        self.assertTrue(all("BlockedCapacity" not in message for message in report.failures.values()))
        with Store(self.root).lock(exclusive=False) as store:
            with Ledger(store.db_path) as ledger:
                self.assertFalse(
                    any(job.state in ("pending", "running") for job in ledger.jobs(stopped.run_id))
                )

    def test_missing_checkpoint_candidate_is_downloaded_again_on_resume(self):
        cancel = threading.Event()
        download = self.provider.client.download

        def finish(*args, **kwargs):
            path = download(*args, **kwargs)
            cancel.set()
            return path

        with patch.object(self.provider.client, "download", side_effect=finish):
            stopped = self.run_backup(self.entries[:1], cancel=cancel)
        with Store(self.root).lock(exclusive=False) as store:
            with Ledger(store.db_path) as ledger:
                job = next(job for job in ledger.jobs(stopped.run_id) if job.candidate)
                (store.root / job.candidate.path).unlink()
        first_request = self.provider.client.calls[-1]
        report = self.run_backup(self.entries[:1], resume=stopped.run_id)
        self.assertFalse(report.failures)
        self.assertEqual(len(report.outputs), 1)
        self.assertEqual(self.provider.client.calls.count(first_request), 2)

    def test_candidate_hashes_run_in_workers_not_the_coordinator(self):
        from soundbooth_backup.filesystem import hash_file

        threads = []

        def measured(path):
            threads.append(threading.current_thread().name)
            return hash_file(path)

        with patch("soundbooth_backup.service.hash_file", side_effect=measured):
            report = self.run_backup(self.entries[:1])
        self.assertFalse(report.failures)
        self.assertTrue(any(name.startswith("download") for name in threads))
        self.assertTrue(any(name.startswith("build") for name in threads))
        self.assertNotIn(threading.current_thread().name, threads)

    def test_finished_build_is_reused_after_cancellation(self):
        cancel = threading.Event()
        build = self.audio.build

        def finish(*args, **kwargs):
            output = build(*args, **kwargs)
            cancel.set()
            return output

        with patch.object(self.audio, "build", side_effect=finish) as built:
            cancelled = self.run_backup(self.entries[:1], cancel=cancel)
            self.assertTrue(cancelled.cancelled)
            report = self.run_backup(self.entries[:1], resume=cancelled.run_id)
            self.assertFalse(report.failures)
            self.assertEqual(len(report.outputs), 1)
            self.assertEqual(built.call_count, 1)

    def test_damaged_completed_generation_fails_only_its_book(self):
        first = self.run_backup(self.entries[:1])
        (first.outputs[0].parent / "audiobook.m4b").write_bytes(b"corrupted generation")
        report = self.run_backup()
        self.assertEqual(set(report.failures), {"b1"})
        self.assertFalse(report.cancelled)
        self.assertEqual(len(report.outputs), 1)
        self.assertEqual(read_manifest(report.outputs[0]).book.id, "b2")

    def test_verify_checks_visible_bytes_in_addition_to_hidden_generation(self):
        from soundbooth_backup.service import verify_completed_audiobook

        report = self.run_backup(self.entries[:1])
        with Store(self.root).lock() as store:
            visible = store.visible_audiobook(report.outputs[0])
        data = visible.read_bytes()
        visible.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        with self.assertRaisesRegex(IntegrityFailure, "checksum"):
            verify_completed_audiobook(report.outputs[0], self.audio, audiobook=visible)
        with Store(self.root).lock() as store:
            # The inventory is a cheap listing; trust decisions still hash bytes.
            with self.assertRaises(IntegrityFailure):
                store.visible_audiobook(report.outputs[0])

    def test_capacity_deferred_first_book_does_not_starve_later_books(self):
        download = self.provider.client.download

        def limited(url, *args, **kwargs):
            if url == "b1/c1":
                raise BlockedCapacity("Synthetic large source")
            return download(url, *args, **kwargs)

        with patch.object(self.provider.client, "download", side_effect=limited):
            report = self.run_backup()
        self.assertEqual(set(report.failures), {"b1"})
        self.assertEqual(len(report.outputs), 1)
        self.assertEqual(read_manifest(report.outputs[0]).book.id, "b2")
        self.assertFalse(report.cancelled)

    def test_public_cover_failure_does_not_open_provider_circuit(self):
        from soundbooth_backup.errors import PersistentNetworkFailure

        download = self.provider.client.download

        def failing_cover(url, *args, **kwargs):
            if url == "b1/cover":
                raise PersistentNetworkFailure("Synthetic public CDN failure")
            return download(url, *args, **kwargs)

        with patch.object(self.provider.client, "download", side_effect=failing_cover):
            report = self.run_backup()
        self.assertEqual(set(report.failures), {"b1"})
        self.assertEqual(len(report.outputs), 1)
        self.assertEqual(read_manifest(report.outputs[0]).book.id, "b2")
        self.assertFalse(report.cancelled)

    def test_publish_capacity_defers_without_cancelling_other_books(self):
        reserve = Resources.reserve
        deferred = []

        def limited(resources, key, maximum, directory):
            if key == "visible-b1" and not deferred:
                deferred.append(key)
                return False
            return reserve(resources, key, maximum, directory)

        with patch.object(Resources, "reserve", limited):
            report = self.run_backup()
        self.assertEqual(deferred, ["visible-b1"])
        self.assertFalse(report.cancelled)
        self.assertFalse(report.failures)
        self.assertEqual(len(report.outputs), 2)

    def test_completed_download_is_retained_when_cancellation_arrives_at_return(self):
        cancel = threading.Event()
        download = self.provider.client.download

        def finishing(url, *args, **kwargs):
            result = download(url, *args, **kwargs)
            cancel.set()
            return result

        with patch.object(self.provider.client, "download", side_effect=finishing):
            report = self.run_backup(self.entries[:1], cancel=cancel)
        with Store(self.root).lock(exclusive=False) as store:
            with Ledger(store.db_path) as ledger:
                finished = [
                    job
                    for job in ledger.jobs(report.run_id)
                    if job.kind == Kind.DOWNLOAD and job.state == "done"
                ]
                self.assertEqual(len(finished), 1)
        calls = list(self.provider.client.calls)
        resumed = self.run_backup(self.entries[:1], resume=report.run_id)
        self.assertFalse(resumed.failures)
        self.assertEqual(self.provider.client.calls.count(calls[-1]), 1)

    @classmethod
    def setUpClass(cls):
        cls.media_directory = tempfile.TemporaryDirectory(prefix="service-media-")
        media = Path(cls.media_directory.name)
        cls.source_bytes = []
        for number, (rate, channels) in enumerate(((22050, 1), (48000, 2))):
            source = media / f"{number}.mp3"
            subprocess.run(
                [
                    FFMPEG,
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    f"sine=frequency={440 + number * 440}:duration=0.3:sample_rate={rate}",
                    "-threads",
                    "1",
                    "-ac",
                    str(channels),
                    "-c:a",
                    "libmp3lame",
                    "-q:a",
                    "4",
                    str(source),
                ],
                check=True,
                capture_output=True,
            )
            cls.source_bytes.append(source.read_bytes())
        cover = media / "cover.jpg"
        subprocess.run(
            [
                FFMPEG,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:s=64x64",
                "-threads",
                "1",
                "-filter_threads",
                "1",
                "-frames:v",
                "1",
                str(cover),
            ],
            check=True,
            capture_output=True,
        )
        cls.cover_bytes = cover.read_bytes()

    @classmethod
    def tearDownClass(cls):
        cls.media_directory.cleanup()

    def setUp(self):
        # Archive/export tests deliberately retain chapter fixtures. Production
        # reclamation is exercised separately with keep_originals set to False.
        reclaim_originals = Store.reclaim_originals
        self.keep_originals = True
        cleanup = patch.object(
            Store,
            "reclaim_originals",
            new=lambda store, book: 0 if self.keep_originals else reclaim_originals(store, book),
        )
        cleanup.start()
        self.addCleanup(cleanup.stop)
        self.temporary = tempfile.TemporaryDirectory(prefix="service-test-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.root = self.base / "root"
        self.books = [
            Book(
                id=f"b{i}",
                title=f"Book {i} 雪",
                chapters=(
                    Chapter(id="c1", title="Opening", duration_seconds=0.3),
                    Chapter(id="c2", title="Finale", duration_seconds=0.3),
                ),
                author="An author",
                series="A series",
                contributors=("A narrator",),
                description="Saved description",
                cover_required=True,
            )
            for i in (1, 2)
        ]
        payloads = {
            f"{b.id}/{c.id}": self.source_bytes[i] for b in self.books for i, c in enumerate(b.chapters)
        }
        payloads.update({f"{b.id}/cover": self.cover_bytes for b in self.books})
        self.provider = FakeProvider(self.books, payloads)
        self.entries = [LibraryEntry(id=b.id, title=b.title) for b in self.books]
        self.audio = ObservedAudio()
        self.options = Options(
            budget=BudgetSettings(
                safety_bytes=0, max_asset_bytes=1024**2, backlog_bytes=1024**2, backlog_count=1
            )
        )

    def run_backup(
        self,
        entries=None,
        *,
        audio=None,
        options=None,
        resume=None,
        cancel=None,
        observer=None,
        messages=None,
    ):
        with Store(self.root).lock() as store:
            return BackupService(
                store,
                self.provider,
                audio or self.audio,
                options or self.options,
                cancel=cancel,
                progress=messages.append if messages is not None else lambda _: None,
                on_progress=observer,
            ).run(entries or self.entries, resume)

    def test_transfers_follow_submitted_book_order_even_when_saved_jobs_have_another_order(self):
        with Store(self.root).lock() as store:
            run_id = store.create_run(
                [],
                {
                    "options": self.options.to_dict(),
                    "entries": [entry.model_dump(mode="json") for entry in self.entries],
                },
            )
            with Ledger(store.db_path) as ledger:
                for entry in self.entries:
                    ledger.add(run_id, entry.id, Kind.FETCH)
            store.set_run_status(run_id, "Resumable")
        report = self.run_backup(list(reversed(self.entries)), resume=run_id)
        self.assertFalse(report.failures)
        books = [url.split("/")[0] for url, _ in self.provider.client.calls]
        self.assertEqual(set(books), {"b1", "b2"})
        self.assertEqual(books, sorted(books, key={"b2": 0, "b1": 1}.get))

    def test_source_duration_compiles_actual_timing_and_survives_reuse_and_offline_build(self):
        book = self.books[0]
        book = book.model_copy(
            update={
                "chapters": (book.chapters[0].model_copy(update={"duration_seconds": 3.3}), book.chapters[1])
            }
        )
        self.provider.books[book.id] = book
        messages = []
        report = self.run_backup(self.entries[:1], messages=messages)
        self.assertFalse(report.failures)
        self.assertTrue(any("Warning:" in line and "difference 3.000s" in line for line in messages))
        path = report.outputs[0]
        manifest = verify_backup(path, self.audio)
        probe = json.loads(
            subprocess.run(
                [
                    FFPROBE,
                    "-v",
                    "error",
                    "-show_chapters",
                    "-show_format",
                    "-of",
                    "json",
                    str(path.parent / "audiobook.m4b"),
                ],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )
        measured = manifest.sources[0].frames / 48000
        self.assertAlmostEqual(float(probe["chapters"][0]["end_time"]), measured, places=3)
        self.assertAlmostEqual(float(probe["chapters"][1]["start_time"]), measured, places=3)
        self.assertLess(float(probe["format"]["duration"]), 1)
        self.assertEqual(manifest.book.chapters[0].duration_seconds, 3.3)
        again = []
        with patch.object(self.audio, "build", side_effect=AssertionError("Reuse the completed M4B")):
            reused = self.run_backup(self.entries[:1], messages=again)
        self.assertFalse(reused.failures)
        self.assertTrue(any("Warning:" in line and "difference 3.000s" in line for line in again))
        bundle = export_bundle(path, self.base / "duration-bundle")
        offline = []
        with Store(self.base / "duration-offline").lock() as destination:
            output = rebuild(destination, bundle, self.audio, self.options, progress=offline.append)
        verify_backup(output, self.audio)
        self.assertTrue(any("Warning:" in line and "difference 3.000s" in line for line in offline))

    def test_one_minute_duration_difference_fails_before_encoding(self):
        book = self.books[0]
        self.provider.books[book.id] = book.model_copy(
            update={
                "chapters": (book.chapters[0].model_copy(update={"duration_seconds": 60.3}), book.chapters[1])
            }
        )
        with patch.object(self.audio, "build", side_effect=AssertionError("Invalid input must not encode")):
            report = self.run_backup(self.entries[:1])
        self.assertFalse(report.outputs)
        self.assertIn("60s failure limit", report.failures[book.id])

    def test_two_books_publish_originals_cover_metadata_and_valid_m4b_with_overlap(self):
        snapshots = []
        verifying, downloading = threading.Event(), threading.Event()

        def before_download(url):
            if url == "b1/cover":
                downloading.set()
                if not verifying.wait(3):
                    raise AssertionError("Verification did not overlap the cover transfer")

        def before_inspection():
            verifying.set()
            if not downloading.wait(3):
                raise AssertionError("Cover transfer did not overlap verification")

        self.provider.client.before_download = before_download
        self.audio.before_inspection = before_inspection
        report = self.run_backup(observer=snapshots.append)
        self.assertTrue(all(row.total_steps is None for row in snapshots[0]))
        for step in ("fetch", "download", "verify", "build", "validate", "publish"):
            self.assertTrue(any(step in row.active_steps for rows in snapshots for row in rows), step)
        self.assertTrue(any(sum(row.status == "published" for row in rows) == 1 for rows in snapshots))
        for book in self.books:
            history = [next(row for row in rows if row.book_id == book.id) for rows in snapshots]
            counts = [row.completed_steps for row in history]
            self.assertEqual(counts, sorted(counts))
            self.assertEqual(
                (history[-1].completed_steps, history[-1].total_steps, history[-1].status),
                (11, 11, "published"),
            )
            self.assertTrue(all(row.completed_steps <= row.total_steps for row in history if row.total_steps))
        self.assertFalse(report.failures)
        self.assertEqual(len(report.outputs), 2)
        self.assertEqual(self.provider.client.maximum_active, 1)
        for path in report.outputs:
            manifest = verify_backup(path, self.audio)
            self.assertEqual(manifest.book.description, "Saved description")
            self.assertEqual(manifest.book.contributors, ("A narrator",))
            self.assertIsNotNone(manifest.cover)
            for index, source in enumerate(manifest.sources):
                self.assertEqual(resolve_asset(path, source).read_bytes(), self.source_bytes[index])
                self.assertGreater(source.frames, 0)
        self.assertTrue(
            any(
                max(start, vstart) < min(end, vend)
                for _, start, end in self.provider.client.intervals
                for vstart, vend in self.audio.inspections
            ),
            "An actual download interval must overlap an actual source inspection",
        )
        self.assertTrue(
            all(
                not authenticated
                for url, authenticated in self.provider.client.calls
                if url.endswith("/cover")
            )
        )
        with Store(self.root).lock(exclusive=False) as store:
            self.assertEqual(store.load_run(report.run_id)["status"], "Published")

    def test_export_move_remove_original_root_verify_and_rebuild_without_login_or_database(self):
        report = self.run_backup(self.entries[:1])
        bundle = export_bundle(report.outputs[0], self.base / "portable")
        moved = self.base / "moved"
        bundle.rename(moved)
        shutil.rmtree(self.root)
        self.assertFalse(self.root.exists())
        manifest = verify_backup(moved / "manifest.json", self.audio)
        self.assertEqual(manifest.representation, "portable")
        # Neither operation can accidentally fall back to the provider or a prior job database.
        with patch.object(FakeProvider, "book", side_effect=AssertionError("offline must not log in")):
            with Store(self.base / "new-root").lock() as destination:
                rebuilt = rebuild(
                    destination, moved / "manifest.json", self.audio, self.options, progress=lambda _: None
                )
            verified = verify_backup(rebuilt, self.audio)
        self.assertEqual([a.sha256 for a in verified.sources], [a.sha256 for a in manifest.sources])

        self.assertEqual(verified.book, manifest.book)
        self.assertEqual(verified.cover.sha256, manifest.cover.sha256)

    def test_new_run_reuses_verified_completed_generation_without_download_or_encoding(self):
        first = self.run_backup(self.entries[:1])
        original = first.outputs[0]
        before = {
            path: (path.stat().st_ino, path.stat().st_mtime_ns)
            for path in original.parent.iterdir()
            if path.is_file()
        }
        snapshots = []
        with (
            patch.object(self.audio, "build", side_effect=AssertionError("Do not re-encode completed books")),
            patch.object(self.provider.client, "download", side_effect=AssertionError("Do not redownload")),
            patch.object(Store, "publish", side_effect=AssertionError("Do not republish")),
        ):
            second = self.run_backup(self.entries[:1], observer=snapshots.append)
        self.assertFalse(second.failures)
        self.assertNotEqual(first.run_id, second.run_id)
        self.assertEqual(second.outputs, first.outputs)
        self.assertEqual(before, {path: (path.stat().st_ino, path.stat().st_mtime_ns) for path in before})
        self.assertTrue(any("check_existing" in row.active_steps for rows in snapshots for row in rows))
        self.assertFalse(any("build" in row.active_steps for rows in snapshots for row in rows))
        self.assertEqual(snapshots[-1][0].status, "reused")
        with Store(self.root).lock() as store:
            self.assertEqual(store.completed_generation(second.run_id, "b1"), original)
            self.assertIsNotNone(store.find_run_cover(second.run_id, "b1"))
            self.assertEqual(len(list((Store(self.root).root / "books/b1/generations").iterdir())), 1)

    def test_completed_reuse_does_not_redecode_or_reencode_after_tool_updates(self):
        original = self.run_backup(self.entries[:1])
        with (
            patch.object(self.audio, "_normalization", "new-decoder-measurement-identity"),
            patch.object(self.audio, "inspect_source", side_effect=AssertionError("No repeated deep decode")),
            patch.object(
                self.audio, "validate_m4b", side_effect=AssertionError("Already validated artifact")
            ),
            patch.object(
                self.audio, "build", side_effect=AssertionError("Do not rebuild unchanged artifacts")
            ),
            patch.object(self.provider.client, "download", side_effect=AssertionError("No redownload")),
        ):
            reused = self.run_backup(self.entries[:1])
        self.assertFalse(reused.failures)
        self.assertEqual(reused.outputs, original.outputs)

    def test_replacement_clears_before_metadata_and_is_not_cleared_again_on_resume(self):
        from soundbooth_backup.previews import Preview, PreviewCache
        from soundbooth_backup.filesystem import write_json

        original = self.run_backup()
        old = original.outputs[0]
        other = original.outputs[1]
        with Store(self.root).lock() as store:
            visible = store.visible_audiobook(old)
            catalog = store.root / "library.json"
            write_json(catalog, {"entries": [entry.model_dump(mode="json") for entry in self.entries]})
        catalog_bytes = catalog.read_bytes()
        PreviewCache(self.root).save(self.entries[0], Preview(self.books[0], self.cover_bytes))
        original_book = self.provider.book

        def fetch(book_id, entry=None, no_cover=False):
            if book_id == "b1":
                self.assertFalse(old.exists())
                self.assertFalse(visible.exists())
                self.assertTrue(other.exists())
                self.assertEqual(catalog.read_bytes(), catalog_bytes)
                self.assertEqual(PreviewCache(self.root).read(self.entries[0]).cover, self.cover_bytes)
            return original_book(book_id, entry, no_cover)

        snapshots = []
        with (
            patch.object(self.provider, "book", side_effect=fetch),
            patch.object(self.audio, "build", side_effect=InvalidMedia("Synthetic encoder interruption")),
        ):
            first = self.run_backup(
                self.entries[:1],
                options=replace(self.options, replace_backups=True, no_cover=True),
                observer=snapshots.append,
            )
        self.assertIn("b1", first.failures)
        self.assertTrue(any("clear_cache" in row.active_steps for rows in snapshots for row in rows))
        with Store(self.root).lock() as store:
            saved = store.load_run(first.run_id)
            for field in ("no_cover", "refresh_sources", "replace_backups"):
                self.assertNotIn(field, saved["settings"]["options"])
            with Ledger(store.db_path) as ledger:
                tasks = ledger.jobs(first.run_id)
                clear = next(job for job in tasks if job.kind == Kind.CLEAR_CACHE)
                metadata = next(job for job in tasks if job.kind == Kind.FETCH)
                self.assertEqual(clear.state, "done")
                self.assertIn(clear.id, metadata.dependencies)
        with (
            patch(
                "soundbooth_backup.storage.Store.prepare_fresh_backup",
                side_effect=AssertionError("Do not repeat a completed clear task"),
            ),
            patch.object(
                self.provider.client,
                "download",
                side_effect=AssertionError("Reuse this run's captured inputs"),
            ),
        ):
            finished = self.run_backup(self.entries[:1], resume=first.run_id)
        self.assertFalse(finished.failures)
        result = verify_backup(finished.outputs[0], self.audio)
        self.assertIsNone(result.cover)
        self.assertTrue(other.exists())
        self.assertEqual(catalog.read_bytes(), catalog_bytes)

    def test_completed_audiobook_reuse_does_not_require_cached_chapters(self):
        first = self.run_backup(self.entries[:1])
        self.assertFalse(first.failures)
        manifest = read_manifest(first.outputs[0])
        for source in manifest.sources:
            resolve_asset(first.outputs[0], source).unlink()
        progress = []
        with (
            patch.object(self.audio, "build", side_effect=AssertionError("No encoding")),
            patch.object(self.provider.client, "download", side_effect=AssertionError("No downloads")),
        ):
            second = self.run_backup(self.entries[:1], observer=progress.append)
        self.assertFalse(second.failures)
        self.assertEqual(first.outputs, second.outputs)
        self.assertEqual(progress[-1][0].status, "reused")
        with self.assertRaises(IntegrityFailure):
            verify_backup(first.outputs[0], self.audio)

    def test_checked_subset_can_resume_without_processing_or_losing_unchecked_book(self):
        self.provider.client.failures = {"b1/c2", "b2/c2"}
        initial = self.run_backup()
        self.assertEqual(set(initial.failures), {"b1", "b2"})
        self.provider.client.failures.clear()
        with Store(self.root).lock() as store:
            before = store.load_run(initial.run_id)
            partial = store.stage(initial.run_id, "b2") / "untouched.partial"
            partial.write_bytes(b"unfinished bytes")
            selected = store.split_run(initial.run_id, {"b1"})
            remaining = next(
                run
                for run in store.list_runs()
                if run["id"] != initial.run_id
                and [entry["id"] for entry in run["settings"]["entries"]] == ["b2"]
            )
            self.assertEqual(store.load_run(initial.run_id)["status"], "Abandoned")
            self.assertEqual(store.load_run(selected)["books"], [before["books"][0]])
            self.assertEqual(remaining["books"], [before["books"][1]])
            self.assertEqual(store.load_run(selected)["settings"]["options"], before["settings"]["options"])
            self.assertEqual(
                (store.stage(remaining["id"], "b2") / "untouched.partial").read_bytes(), b"unfinished bytes"
            )
            self.assertIsNotNone(store.find_run_source(remaining["id"], "b2", self.books[1].chapters[0]))
        calls = len(self.provider.client.calls)
        finished = self.run_backup(self.entries[:1], resume=selected)
        self.assertFalse(finished.failures)
        self.assertEqual(len(finished.outputs), 1)
        self.assertTrue(all(url.startswith("b1/") for url, _ in self.provider.client.calls[calls:]))
        with Store(self.root).lock() as store:
            self.assertIsNone(store.current("b2"))
            self.assertEqual(store.load_run(remaining["id"])["status"], "Resumable")
        rest = self.run_backup(self.entries[1:], resume=remaining["id"])
        self.assertFalse(rest.failures)
        self.assertEqual(verify_backup(rest.outputs[0], self.audio).book.id, "b2")

    def test_splitting_checked_work_preserves_unchecked_cleanup_failure(self):
        from soundbooth_backup.inventory import read_inventory
        from soundbooth_backup.maintenance import clear_book_cache

        self.provider.client.failures = {"b1/c2"}

        def cleanup(root, run_id, book_id):
            if book_id == "b2":
                raise OSError("Synthetic cleanup failure")
            return clear_book_cache(root, run_id, book_id)

        with patch("soundbooth_backup.service.clear_book_cache", side_effect=cleanup):
            initial = self.run_backup()
        self.assertEqual(set(initial.failures), {"b1", "b2"})
        with Store(self.root).lock() as store:
            store.split_run(initial.run_id, {"b1"})
            other = next(row for row in read_inventory(store) if row.entry.id == "b2")
            self.assertEqual(other.status, "failed")
            self.assertIsNotNone(other.run_id)
            self.assertIn("Cleanup failed", other.message)
        with patch.object(self.provider.client, "download", side_effect=AssertionError("No downloads")):
            recovered = self.run_backup(self.entries[1:], resume=other.run_id)
        self.assertFalse(recovered.failures)

    def test_default_cleanup_reclaims_chapters_keeps_metadata_cover_and_reuses_finished_book(self):
        from soundbooth_backup.service import verify_completed_audiobook

        self.keep_originals = False
        with Store(self.root).lock() as store:
            other_run = store.create_run(
                [], {"entries": [LibraryEntry(id="other", title="Other").model_dump(mode="json")]}
            )
            other = store.stage(other_run, "other") / "chapter.partial"
            other.write_bytes(b"unfinished unrelated book")
        snapshots = []
        first = self.run_backup(self.entries[:1], observer=snapshots.append)
        self.assertFalse(first.failures)
        manifest = verify_completed_audiobook(first.outputs[0], self.audio)
        self.assertTrue(any("cleanup" in row.active_steps for rows in snapshots for row in rows))
        self.assertTrue(other.exists())
        self.assertTrue(resolve_asset(first.outputs[0], manifest.cover).exists())
        self.assertTrue(
            all(not resolve_asset(first.outputs[0], source).exists() for source in manifest.sources)
        )
        with Store(self.root).lock() as store:
            self.assertTrue(store.visible_audiobook(first.outputs[0]).exists())
            self.assertEqual(store.current("b1"), first.outputs[0])
        with (
            patch.object(self.provider.client, "download", side_effect=AssertionError("No downloads")),
            patch.object(self.audio, "build", side_effect=AssertionError("No encoding")),
        ):
            second = self.run_backup(self.entries[:1])
        self.assertFalse(second.failures)
        self.assertEqual(first.outputs, second.outputs)

    def test_cleanup_failure_reports_finishes_and_can_resume_without_rebuilding(self):
        self.keep_originals = False
        with patch(
            "soundbooth_backup.service.clear_book_cache", side_effect=OSError("Synthetic cleanup failure")
        ):
            report = self.run_backup(self.entries[:1])
        self.assertEqual(len(report.outputs), 1)
        self.assertIn("Cleanup failed", report.failures["b1"])
        with Store(self.root).lock() as store:
            self.assertEqual(store.load_run(report.run_id)["status"], "Resumable")
        with (
            patch.object(self.provider.client, "download", side_effect=AssertionError("No downloads")),
            patch.object(self.audio, "build", side_effect=AssertionError("No encoding")),
        ):
            resumed = self.run_backup(self.entries[:1], resume=report.run_id)
        self.assertFalse(resumed.failures)
        self.assertEqual(report.outputs, resumed.outputs)

    def test_visible_copy_reservation_accounts_for_its_actual_working_file(self):
        from soundbooth_backup.filesystem import copy_file

        reserve = Resources.reserve
        admitted, copied = [], []

        def reserve_visible(resources, key, maximum, directory):
            accepted = reserve(resources, key, maximum, directory)
            if accepted and key.startswith("visible-"):
                admitted.append(resources.reservations[key])
            return accepted

        def copy(source, target):
            copy_file(source, target)
            if target.name == "audiobook.tmp":
                self.assertEqual(target.parent, admitted[-1].directory)
                self.assertEqual(admitted[-1].remaining, 0)
                copied.append(target)

        with (
            patch.object(Resources, "reserve", new=reserve_visible),
            patch("soundbooth_backup.storage.copy_file", side_effect=copy),
        ):
            report = self.run_backup(self.entries[:1])
        self.assertFalse(report.failures)
        self.assertEqual(len(copied), 1)
        manifest = verify_backup(report.outputs[0], self.audio)
        self.assertIn("ffmpeg", manifest.tools)
        self.assertIn("ffprobe", manifest.tools)

    def test_new_run_reuse_persists_across_interrupted_reuse_and_resume(self):
        first = self.run_backup(self.entries[:1])
        record = Store.record_generation_reuse

        def interrupted(store, *args):
            record(store, *args)
            raise Cancelled("Synthetic interruption after reuse capture")

        with patch.object(Store, "record_generation_reuse", interrupted):
            stopped = self.run_backup(self.entries[:1])
        self.assertTrue(stopped.failures)
        with (
            patch.object(self.audio, "build", side_effect=AssertionError("Captured completed generation")),
            patch.object(self.provider.client, "download", side_effect=AssertionError("No transfers")),
        ):
            resumed = self.run_backup(self.entries[:1], resume=stopped.run_id)
        self.assertFalse(resumed.failures)
        self.assertEqual(resumed.outputs, first.outputs)

    def test_changed_metadata_encoding_or_explicit_refresh_rebuild_completed_books(self):
        self.run_backup(self.entries[:1])
        self.provider.books["b1"] = self.books[0].model_copy(update={"description": "Updated description"})
        with patch.object(self.audio, "build", wraps=self.audio.build) as encode:
            updated = self.run_backup(self.entries[:1])
            self.assertFalse(updated.failures)
            encode.assert_called_once()
        with patch.object(self.audio, "build", wraps=self.audio.build) as encode:
            refreshed = self.run_backup(self.entries[:1], options=replace(self.options, refresh_sources=True))
            self.assertFalse(refreshed.failures)
            encode.assert_called_once()
        options = replace(self.options, audio=self.options.audio.model_copy(update={"bitrate_kbps": 128}))
        with patch.object(self.audio, "build", wraps=self.audio.build) as encode:
            changed = self.run_backup(self.entries[:1], options=options)
            self.assertFalse(changed.failures)
            encode.assert_called_once()

    def test_invalid_chapter_does_not_pin_backlog_or_block_independent_title(self):
        self.provider.client.payloads["b1/c1"] = b"not an MP3"
        report = self.run_backup()
        self.assertEqual(set(report.failures), {"b1"})
        self.assertEqual(len(report.outputs), 1)
        self.assertEqual(verify_backup(report.outputs[0], self.audio).book.id, "b2")

    def test_task_failures_finish_other_books_and_leave_no_running_or_pending_jobs(self):
        original_build = self.audio.build
        for stage, all_failed in (("download", False), ("verify", False), ("build", False), ("verify", True)):
            with self.subTest(stage=stage, all_failed=all_failed):
                self.root = self.base / f"{stage}-{all_failed}"
                payloads = {
                    f"{b.id}/{c.id}": self.source_bytes[i]
                    for b in self.books
                    for i, c in enumerate(b.chapters)
                }
                payloads.update({f"{b.id}/cover": self.cover_bytes for b in self.books})
                self.provider = FakeProvider(self.books, payloads)
                failed_ids = {b.id for b in self.books} if all_failed else {"b1"}
                if stage == "download":
                    self.provider.client.failures = {f"{book}/c1" for book in failed_ids}
                elif stage == "verify":
                    for book_id in failed_ids:
                        book = self.provider.books[book_id]
                        self.provider.books[book_id] = book.model_copy(
                            update={
                                "chapters": (
                                    book.chapters[0].model_copy(update={"duration_seconds": 60.3}),
                                    book.chapters[1],
                                )
                            }
                        )

                def build(book, *args, _stage=stage, _failed_ids=frozenset(failed_ids), **kwargs):
                    if _stage == "build" and book.id in _failed_ids:
                        raise InvalidMedia("Synthetic encoding failure")
                    return original_build(book, *args, **kwargs)

                done, cancel = threading.Event(), threading.Event()
                reports, errors, snapshots = [], [], []

                def run(reports=reports, errors=errors, cancel=cancel, snapshots=snapshots, done=done):
                    try:
                        reports.append(self.run_backup(cancel=cancel, observer=snapshots.append))
                    except BaseException as exc:
                        errors.append(exc)
                    finally:
                        done.set()

                with patch.object(self.audio, "build", side_effect=build):
                    worker = threading.Thread(target=run, daemon=True)
                    worker.start()
                    finished = done.wait(15)
                    if not finished:
                        cancel.set()
                        done.wait(3)
                    self.assertTrue(finished, "Scheduler stalled after a task failure")
                    worker.join()
                self.assertFalse(errors, errors)
                report = reports[0]
                self.assertEqual(set(report.failures), failed_ids)
                self.assertEqual(len(report.outputs), len(self.books) - len(failed_ids))
                self.assertFalse(report.cancelled)
                self.assertTrue(all(row.status in ("failed", "published") for row in snapshots[-1]))
                with Store(self.root).lock() as store:
                    self.assertEqual(store.load_run(report.run_id)["status"], "Resumable")
                    unfinished = store.db.execute(
                        "SELECT count(*) FROM work_jobs WHERE run_id=? AND state IN ('pending','running')",
                        (report.run_id,),
                    ).fetchone()[0]
                    self.assertEqual(unfinished, 0)

    def test_offline_rebuild_capacity_blocks_import_and_encode_before_unsafe_work(self):
        report = self.run_backup(self.entries[:1])
        bundle = export_bundle(report.outputs[0], self.base / "portable")
        usage = namedtuple("Usage", "total used free")
        for free_bytes, expected_message in ((0, "import"), (1024**2, "M4B build")):
            with self.subTest(free_bytes=free_bytes):

                def bounded_resources(root, settings, free=free_bytes):
                    return Resources(root, settings, disk_usage=lambda _: usage(10**9, 0, free))

                root = self.base / f"limited-{free_bytes}"
                with Store(root).lock() as store:
                    with (
                        patch("soundbooth_backup.service.Resources", side_effect=bounded_resources),
                        patch.object(self.audio, "build") as encode,
                    ):
                        with self.assertRaisesRegex(BlockedCapacity, expected_message):
                            rebuild(store, bundle, self.audio, self.options, progress=lambda _: None)
                    encode.assert_not_called()
                    runs = store.list_runs()
                    self.assertEqual(len(runs), 1)
                    self.assertEqual(runs[0]["status"], "Resumable")
                    self.assertIsNone(store.current("b1"))
                    self.assertFalse(list(root.rglob("*.m4b")))
                    if free_bytes == 0:
                        self.assertIsNone(store.find_source("b1", self.books[0].chapters[0]))
                    else:
                        self.assertIsNotNone(store.find_source("b1", self.books[0].chapters[0]))

    def test_offline_import_rejects_source_mutated_after_verification_and_removes_partial_copy(self):
        report = self.run_backup(self.entries[:1])
        bundle = export_bundle(report.outputs[0], self.base / "portable")
        verified = verify_backup(bundle, self.audio)
        source = resolve_asset(bundle, verified.sources[0])
        before = source.read_bytes()

        def verify_then_mutate(path, audio):
            value = verify_backup(path, audio)
            source.write_bytes(before[:-1] + bytes((before[-1] ^ 1,)))
            return value

        root = self.base / "import-root"
        with Store(root).lock() as store:
            with (
                patch("soundbooth_backup.service.verify_backup", side_effect=verify_then_mutate),
                patch.object(self.audio, "build") as encode,
            ):
                with self.assertRaisesRegex(IntegrityFailure, "changed while being imported"):
                    rebuild(store, bundle, self.audio, self.options, progress=lambda _: None)
            encode.assert_not_called()
            self.assertIsNone(store.find_source("b1", self.books[0].chapters[0]))
            self.assertIsNone(store.current("b1"))
            self.assertEqual(store.list_runs()[0]["status"], "Resumable")
            self.assertFalse(list(root.rglob("source.mp3")))

    def test_failed_offline_encode_resumes_via_cli_without_credentials_network_or_recopies(self):
        report = self.run_backup(self.entries[:1])
        bundle = export_bundle(report.outputs[0], self.base / "portable")
        root = self.base / "offline-root"
        with Store(root).lock() as store:
            with patch.object(self.audio, "build", side_effect=InvalidMedia("Synthetic encoder failure")):
                with self.assertRaisesRegex(InvalidMedia, "Synthetic encoder failure"):
                    rebuild(store, bundle, self.audio, self.options, progress=lambda _: None)
            runs = store.list_runs()
            self.assertEqual(len(runs), 1)
            saved = runs[0]
            self.assertEqual(saved["status"], "Resumable")
            self.assertEqual(saved["settings"]["mode"], "offline")
            run_id = saved["id"]
            sources = [store.find_source("b1", chapter) for chapter in self.books[0].chapters]
            cover = store.find_run_cover(run_id, "b1")
            self.assertTrue(all(sources))
            self.assertIsNotNone(cover)
            before = {
                asset.relative_path: store.asset_path(asset).stat().st_ino for asset in [*sources, cover]
            }
        shutil.rmtree(self.root)
        with (
            patch.object(
                cli, "_token", side_effect=AssertionError("Offline resume must not request a token")
            ),
            patch.object(
                cli, "NetworkClient", side_effect=AssertionError("Offline resume must not use HTTP")
            ),
            patch(
                "soundbooth_backup.service._copy_checked",
                side_effect=AssertionError("Reuse captured originals"),
            ),
            redirect_stdout(io.StringIO()),
        ):
            exit_code = cli.main(
                ["resume", "--root", str(root), "--run", run_id, "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE]
            )
        self.assertEqual(exit_code, 0)
        with Store(root).lock(exclusive=False) as store:
            self.assertEqual(store.load_run(run_id)["status"], "Published")
            self.assertEqual(len(store.list_runs()), 1)
            result = store.current("b1")
            self.assertIsNotNone(result)
            for relative_path, inode in before.items():
                self.assertEqual((Store(root).root / relative_path).stat().st_ino, inode)
        self.assertEqual(verify_backup(result, self.audio).book, self.books[0])

    def test_resume_skips_published_book_and_reuses_completed_source_and_frozen_cover(self):
        class FailSecondBuild(ObservedAudio):
            def build(self, book, *args, **kwargs):
                if book.id == "b2":
                    raise InvalidMedia("Synthetic encoder failure")
                return super().build(book, *args, **kwargs)

        failed_progress = []
        initial = self.run_backup(audio=FailSecondBuild(), observer=failed_progress.append)
        failed = next(row for row in failed_progress[-1] if row.book_id == "b2")
        self.assertEqual(failed.status, "failed")
        self.assertLess(failed.completed_steps, failed.total_steps)
        self.assertEqual(set(initial.failures), {"b2"})
        published = initial.outputs[0]
        before_bytes = published.read_bytes()
        before_calls = list(self.provider.client.calls)
        with Store(self.root).lock() as store:
            captured_cover = store.find_run_cover(initial.run_id, "b2")
        self.assertIsNotNone(captured_cover)
        # Upstream artwork can change; a resumable run retains its captured bytes.
        self.provider.client.payloads["b2/cover"] = b"replacement artwork must not be fetched"
        resumed_progress = []
        with patch(
            "soundbooth_backup.service.verify_backup",
            side_effect=AssertionError("Do not deeply decode already completed books on resume"),
        ):
            resumed = self.run_backup(resume=initial.run_id, observer=resumed_progress.append)
        retained = next(row for row in resumed_progress[0] if row.book_id == "b1")
        self.assertEqual(
            (retained.completed_steps, retained.total_steps, retained.status), (10, 11, "queued")
        )
        self.assertEqual(
            {row.book_id: row.status for row in resumed_progress[-1]}, {"b1": "published", "b2": "published"}
        )
        self.assertFalse(resumed.failures)
        self.assertEqual(self.provider.client.calls, before_calls)
        self.assertEqual(published.read_bytes(), before_bytes)
        with Store(self.root).lock(exclusive=False) as store:
            self.assertEqual(store.current("b1"), published, "Resume must not republish a completed title")
            second_path = store.current("b2")
            second = verify_backup(second_path, self.audio)
        self.assertEqual(second.cover.sha256, captured_cover.sha256)
        self.assertEqual(resolve_asset(second_path, second.cover).read_bytes()[:2], b"\xff\xd8")
        self.assertEqual(len(list((Store(self.root).root / "books/b1/generations").iterdir())), 1)

    def test_refresh_run_resume_reuses_its_captures_after_interleaved_newer_same_id_backup(self):
        refresh = replace(self.options, refresh_sources=True)
        with patch.object(self.audio, "build", side_effect=InvalidMedia("Synthetic encoder failure")):
            first = self.run_backup(self.entries[:1], options=refresh)
        self.assertEqual(set(first.failures), {"b1"})
        original_hashes = [hashlib.sha256(data).hexdigest() for data in self.source_bytes]
        with Store(self.root).lock() as store:
            captured = [
                store.find_run_source(first.run_id, "b1", chapter) for chapter in self.books[0].chapters
            ]
            self.assertEqual([asset.sha256 for asset in captured], original_hashes)
            self.assertNotIn("refresh_sources", store.load_run(first.run_id)["settings"]["options"])
            with Ledger(store.db_path) as ledger:
                self.assertTrue(
                    any(
                        job.kind == Kind.CLEAR_CACHE and job.state == "done"
                        for job in ledger.jobs(first.run_id)
                    )
                )
        # A second explicit refresh observes changed publisher bytes under unchanged source IDs.
        self.provider.client.payloads["b1/c1"] = self.source_bytes[1]
        self.provider.client.payloads["b1/c2"] = self.source_bytes[0]
        later = self.run_backup(self.entries[:1], options=refresh)
        self.assertFalse(later.failures)
        self.assertEqual(
            [a.sha256 for a in verify_backup(later.outputs[0], self.audio).sources],
            list(reversed(original_hashes)),
        )
        before_calls = list(self.provider.client.calls)
        resumed = self.run_backup(self.entries[:1], resume=first.run_id)
        self.assertFalse(resumed.failures)
        self.assertEqual(
            self.provider.client.calls,
            before_calls,
            "Resuming --refresh-sources must reuse that run's already verified captures",
        )
        self.assertEqual(
            [a.sha256 for a in verify_backup(resumed.outputs[0], self.audio).sources], original_hashes
        )
        self.assertTrue(later.outputs[0].exists())

    def test_offline_resume_recovers_finalized_publication_after_status_failure_without_export(self):
        report = self.run_backup(self.entries[:1])
        bundle = export_bundle(report.outputs[0], self.base / "portable")
        root = self.base / "offline-root"
        with Store(root).lock() as store:
            set_status = store.set_run_status

            def fail_after_publication(run_id, status):
                if status == "Published":
                    raise OSError("Synthetic crash after publication finalized")
                return set_status(run_id, status)

            with patch.object(store, "set_run_status", side_effect=fail_after_publication):
                with self.assertRaisesRegex(OSError, "after publication finalized"):
                    rebuild(store, bundle, self.audio, self.options, progress=lambda _: None)
            saved = store.list_runs()[0]
            self.assertEqual(saved["status"], "Resumable")
            run_id = saved["id"]
            original = store.current("b1")
            self.assertIsNotNone(original)
            self.assertEqual(store.completed_generation(run_id, "b1"), original)
            before = original.read_bytes()
        shutil.rmtree(bundle)
        shutil.rmtree(self.root)
        with (
            patch.object(cli, "_token", side_effect=AssertionError("Recovered build needs no credentials")),
            patch.object(cli, "NetworkClient", side_effect=AssertionError("Recovered build needs no HTTP")),
            patch.object(cli, "_source_lock", side_effect=AssertionError("Export is no longer present")),
            patch("soundbooth_backup.service._copy_checked", side_effect=AssertionError("Already published")),
            patch.object(
                AudioTools, "build", side_effect=AssertionError("Must preserve completed generation")
            ),
            redirect_stdout(io.StringIO()),
        ):
            result = cli.main(
                ["resume", "--root", str(root), "--run", run_id, "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE]
            )
        self.assertEqual(result, 0)
        with Store(root).lock(exclusive=False) as store:
            self.assertEqual(store.current("b1"), original)
            self.assertEqual(store.load_run(run_id)["status"], "Published")
            self.assertEqual(len(store.list_runs()), 1)
        self.assertEqual(original.read_bytes(), before)
        self.assertEqual(len(list((Store(root).root / "books/b1/generations").iterdir())), 1)
        self.assertEqual(verify_backup(original, self.audio).book, self.books[0])

    def test_corrupted_original_fails_full_archive_verification_but_not_finished_audiobook_reuse(self):
        report = self.run_backup(self.entries[:1])
        path = report.outputs[0]
        manifest = verify_backup(path, self.audio)
        source = resolve_asset(path, manifest.sources[0])
        original = source.read_bytes()
        source.write_bytes(original[:-1] + bytes((original[-1] ^ 1,)))
        with self.assertRaises(IntegrityFailure):
            verify_backup(path, self.audio)
        calls = list(self.provider.client.calls)
        reused = self.run_backup(self.entries[:1])
        self.assertFalse(reused.failures)
        self.assertEqual(reused.outputs, report.outputs)
        self.assertEqual(self.provider.client.calls, calls)

    def test_capacity_blocked_exits_with_resumable_report(self):
        impossible = replace(
            self.options, budget=self.options.budget.model_copy(update={"safety_bytes": 10**30})
        )
        started = time.monotonic()
        report = self.run_backup(options=impossible)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(set(report.failures), {"b1", "b2"})
        self.assertTrue(all("BlockedCapacity" in message for message in report.failures.values()))
        self.assertFalse(self.provider.client.calls)
        with Store(self.root).lock(exclusive=False) as store:
            self.assertEqual(store.load_run(report.run_id)["status"], "Resumable")

    def test_fatal_publication_failure_marks_run_resumable_before_releasing_root(self):
        for error_type in (StorageFailure, OSError):
            with self.subTest(error=error_type.__name__):
                snapshots = []
                with Store(self.base / error_type.__name__).lock() as store:
                    with patch.object(
                        store, "publish", side_effect=error_type("Synthetic publication failure")
                    ):
                        with self.assertRaisesRegex(error_type, "Synthetic publication failure"):
                            BackupService(
                                store,
                                self.provider,
                                self.audio,
                                self.options,
                                progress=lambda _: None,
                                on_progress=snapshots.append,
                            ).run(self.entries[:1])
                    # Check before a new exclusive open can repair stale Active state.
                    run = store.list_runs()[0]
                    self.assertEqual(run["status"], "Resumable")
                    unfinished = store.db.execute(
                        "SELECT count(*) FROM work_jobs WHERE run_id=? AND state IN ('pending','running')",
                        (run["id"],),
                    ).fetchone()[0]
                    self.assertEqual(unfinished, 0)
                    self.assertEqual(snapshots[-1][0].status, "failed")
                    self.assertIn("Synthetic publication failure", snapshots[-1][0].activity)

    def test_cancellation_reaps_real_audio_children_before_return_and_unlock(self):
        cancel = threading.Event()
        started_decode = threading.Event()
        processes = []
        real_popen = subprocess.Popen

        def record(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            if "pipe:1" in args[0]:
                started_decode.set()
                cancel.set()
            return process

        # Probe version identity before interception, so cancellation targets an audio child.
        _ = self.audio.normalization
        with patch("soundbooth_backup.audio.subprocess.Popen", record):
            report = self.run_backup(self.entries[:1], cancel=cancel)
        self.assertTrue(started_decode.is_set())
        self.assertTrue(report.cancelled)
        self.assertFalse(report.outputs)
        self.assertTrue(processes)
        self.assertTrue(all(process.poll() is not None for process in processes))
        self.assertEqual(self.provider.client.active, 0)
        with Store(self.root).lock() as store:
            self.assertEqual(store.load_run(report.run_id)["status"], "Resumable")
            ledger = Ledger(store.db_path)
            try:
                self.assertFalse(any(j.state == "running" for j in ledger.jobs(report.run_id)))
            finally:
                ledger.close()

    def test_resume_retires_reuse_gate_when_current_metadata_changed(self):
        self.run_backup(self.entries[:1])
        execute = BackupService._execute

        def stop_check(service, job, *args):
            if job.kind == Kind.CHECK_EXISTING:
                raise Cancelled("Stop before reuse capture")
            return execute(service, job, *args)

        with patch.object(BackupService, "_execute", new=stop_check):
            stopped = self.run_backup(self.entries[:1])
        self.assertTrue(stopped.failures)
        self.provider.books["b1"] = self.books[0].model_copy(update={"description": "New upstream metadata"})
        updated = self.run_backup(self.entries[:1], options=replace(self.options, refresh_sources=True))
        self.assertFalse(updated.failures)
        resumed = self.run_backup(self.entries[:1], resume=stopped.run_id)
        self.assertFalse(resumed.failures)
        self.assertEqual(
            verify_backup(resumed.outputs[0], self.audio).book.description, self.books[0].description
        )


class BuildMonitorTests(unittest.TestCase):
    def test_resource_failure_cancels_active_worker_waits_and_preserves_capacity_error(self):
        started = threading.Event()
        finished = threading.Event()
        parent_cancel = threading.Event()
        observed_cancel = []
        capacity_error = BlockedCapacity("Synthetic reservation overrun")

        def build(*args, cancel, **kwargs):
            observed_cancel.append(cancel)
            started.set()
            try:
                if not cancel.wait(2):
                    raise AssertionError("Monitor failed to cancel its worker")
                raise Cancelled("Worker acknowledged child cancellation")
            finally:
                finished.set()

        def capacity_changed():
            self.assertTrue(started.wait(2), "The fake worker must be active before capacity changes")
            raise capacity_error

        audio = SimpleNamespace(cancel=parent_cancel, build=build)
        resources = MagicMock()
        resources.status.side_effect = capacity_changed
        store = MagicMock()
        store.asset_path.return_value = Path("unused-source.mp3")
        book = Book(
            id="book", title="Book", chapters=(Chapter(id="c1", title="Chapter", duration_seconds=0.1),)
        )
        source = Asset(
            sha256="a" * 64,
            size=10,
            relative_path="unused-source.mp3",
            kind="source",
            frames=4800,
            normalization="normalization",
        )
        with self.assertRaises(BlockedCapacity) as caught:
            _build_with_monitor(
                audio, book, [source], None, Path("unused-output.m4b"), Options(), resources, store
            )
        self.assertIs(caught.exception, capacity_error)
        self.assertTrue(finished.is_set(), "Resource failure must wait for its cancelled worker")
        self.assertEqual(len(observed_cancel), 1)
        self.assertIsNot(observed_cancel[0], parent_cancel)
        self.assertTrue(observed_cancel[0].is_set())
        self.assertFalse(parent_cancel.is_set())
