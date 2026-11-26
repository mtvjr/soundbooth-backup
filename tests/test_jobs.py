"""Persistence and resource boundaries independently of network/media adapters."""

from collections import namedtuple
from pathlib import Path
import os
from unittest.mock import patch
import tempfile
import unittest

from soundbooth_backup.errors import BlockedCapacity, IntegrityFailure
from soundbooth_backup.jobs import BudgetSettings, Kind, Ledger, Reservation, Resources


class JobTests(unittest.TestCase):
    def test_typed_candidate_roundtrips_without_leaking_into_generic_result(self):
        from soundbooth_backup.checkpoints import Candidate

        with Ledger(self.root / "state.sqlite3") as ledger:
            key = ledger.add("run", "book", Kind.DOWNLOAD, "chapter")
            evidence = Candidate(path="staging/run/book/source.mp3", sha256="a" * 64, size=10)
            ledger.state(key, "done", candidate=evidence)
            job = ledger.jobs("run")[0]
            self.assertEqual(job.candidate, evidence)
            self.assertIsNone(job.result)
            ledger.reset_for_resume("run")
            job = ledger.jobs("run")[0]
            self.assertEqual(job.candidate, evidence)
            self.assertEqual(job.state, "pending")

    def test_capacity_version_changes_only_when_capacity_is_released(self):
        resources = Resources(self.root, BudgetSettings(safety_bytes=0))
        initial = resources.capacity_version
        resources.add_backlog("b", "c", 10)
        self.assertEqual(resources.capacity_version, initial)
        resources.reserve("completed", 10, self.root / "completed")
        (self.root / "completed" / "data").write_bytes(b"0123456789")
        resources.release("completed")
        self.assertEqual(resources.capacity_version, initial)
        resources.remove_backlog("b", "missing")
        self.assertEqual(resources.capacity_version, initial)
        resources.remove_backlog("b", "c")
        self.assertGreater(resources.capacity_version, initial)
        version = resources.capacity_version
        resources.reserve("unused", 10, self.root / "unused")
        resources.release("unused")
        self.assertGreater(resources.capacity_version, version)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_persisted_dependencies_isolation_and_crash_resume(self):
        path = self.root / "jobs.sqlite3"
        ledger = Ledger(path)
        fetch = ledger.add("run", "book", Kind.FETCH)
        download = ledger.add("run", "book", Kind.DOWNLOAD, "c1", (fetch,))
        verify = ledger.add("run", "book", Kind.VERIFY, "c1", (download,))
        unrelated = ledger.add("other-run", "book", Kind.FETCH)
        self.assertEqual([j.id for j in ledger.ready("run")], [fetch])
        self.assertEqual(ledger.add("run", "book", Kind.FETCH), fetch)
        ledger.state(fetch, "running")
        ledger.state(fetch, "done", {"snapshot": "frozen"})
        ledger.state(download, "running")
        ledger.close()
        reopened = Ledger(path)
        try:
            self.assertEqual(reopened.jobs("run")[0].result, {"snapshot": "frozen"})
            self.assertEqual(reopened.jobs("run")[1].state, "running")
            reopened.reset_for_resume("run")
            self.assertTrue(all(j.state == "pending" and j.result is None for j in reopened.jobs("run")))
            self.assertEqual(reopened.jobs("other-run")[0].id, unrelated)
            self.assertEqual([j.id for j in reopened.ready("run")], [fetch])
            reopened.state(fetch, "done")
            self.assertEqual([j.id for j in reopened.ready("run")], [download])
            reopened.state(download, "failed", error="bad content")
            self.assertNotIn(verify, [j.id for j in reopened.ready("run")])
            self.assertEqual(
                reopened.connection.execute(
                    "SELECT attempts FROM work_jobs WHERE id=?", (download,)
                ).fetchone()[0],
                1,
            )
        finally:
            reopened.close()

    def test_reservations_reconcile_actual_bytes_without_double_counting(self):
        usage = namedtuple("Usage", "total used free")
        free = [1000]
        resources = Resources(
            self.root,
            BudgetSettings(safety_bytes=100, max_asset_bytes=500, backlog_bytes=100, backlog_count=1),
            disk_usage=lambda _: usage(2000, 0, free[0]),
        )
        scratch = self.root / "download"
        self.assertTrue(resources.reserve("a", 500, scratch))
        self.assertFalse(resources.reserve("b", 401, self.root / "other"))
        self.assertFalse((self.root / "other").exists())
        # Actual file growth reduces both filesystem free bytes and the remaining reservation equally.
        (scratch / "source.part").write_bytes(b"x" * 200)
        free[0] -= 200
        self.assertEqual(resources.status()["reserved_remaining_bytes"], 300)
        self.assertTrue(resources.reserve("b", 400, self.root / "other"))
        with self.assertRaises(IntegrityFailure):
            resources.reserve("a", 1, scratch)
        resources.release("a")
        self.assertEqual(resources.status()["reserved_remaining_bytes"], 400)
        self.assertEqual((scratch / "source.part").stat().st_size, 200)

    def test_scratch_overrun_and_backlog_bounds(self):
        resources = Resources(
            self.root, BudgetSettings(safety_bytes=0, max_asset_bytes=100, backlog_bytes=50, backlog_count=2)
        )
        self.assertTrue(resources.can_download())
        resources.admit_body(60)  # One oversized soft-budget chapter is allowed only while empty.
        resources.add_backlog("book", "one", 60)
        self.assertFalse(resources.can_download())
        resources.drop_book("book")
        resources.add_backlog("book", "one", 1)
        resources.add_backlog("book", "two", 1)
        self.assertFalse(resources.can_download())
        resources.remove_backlog("book", "one")
        self.assertTrue(resources.can_download())
        self.assertTrue(resources.reserve("job", 10, self.root / "scratch"))
        (self.root / "scratch/oversized").write_bytes(b"x" * 11)
        with self.assertRaises(BlockedCapacity):
            resources.status()
        resources.release("job")
        self.assertEqual(resources.status()["reserved_remaining_bytes"], 0)

    def test_header_admission_uses_known_length_or_hard_maximum_and_failed_book_releases_backlog(self):
        resources = Resources(
            self.root, BudgetSettings(safety_bytes=0, max_asset_bytes=100, backlog_bytes=50, backlog_count=2)
        )
        resources.add_backlog("book", "one", 20)
        resources.admit_body(30)
        with self.assertRaises(BlockedCapacity):
            resources.admit_body(31)
        with self.assertRaises(BlockedCapacity):
            resources.admit_body(None)
        resources.add_backlog("book-other", "one", 5)
        resources.drop_book("book")
        self.assertEqual(resources.status()["unverified_bytes"], 5)
        self.assertEqual(resources.backlog, {"book-other:one": 5})
        snapshot = resources.backlog
        snapshot.clear()
        self.assertEqual(resources.status()["unverified_bytes"], 5)

    def test_transfer_headers_shrink_known_reservation_and_unknown_length_requires_full_hard_limit(self):
        usage = namedtuple("Usage", "total used free")
        free_bytes = [500]
        resources = Resources(
            self.root,
            BudgetSettings(safety_bytes=100, max_asset_bytes=1000, backlog_bytes=2000, backlog_count=2),
            disk_usage=lambda _: usage(2000, 0, free_bytes[0]),
        )
        self.assertTrue(resources.reserve("known", 100, self.root / "known"))
        resources.admit_transfer("known", 60)
        self.assertEqual(resources.status()["reserved_remaining_bytes"], 60)
        self.assertEqual(resources.reservations["known"].maximum, 60)
        resources.release("known")
        self.assertTrue(resources.reserve("unknown", 100, self.root / "unknown"))
        with self.assertRaisesRegex(BlockedCapacity, "disk capacity"):
            resources.admit_transfer("unknown", None)
        self.assertEqual(resources.reservations["unknown"].maximum, 100)
        free_bytes[0] = 1200
        resources.admit_transfer("unknown", None)
        self.assertEqual(resources.status()["reserved_remaining_bytes"], 1000)
        with self.assertRaisesRegex(BlockedCapacity, "hard source-asset limit"):
            resources.admit_transfer("unknown", 1001)
        self.assertEqual(resources.reservations["unknown"].maximum, 1000)

    def test_capacity_monitor_rechecks_free_space_against_safety_plus_remaining_reservations(self):
        usage = namedtuple("Usage", "total used free")
        free_bytes = [300]
        resources = Resources(
            self.root,
            BudgetSettings(safety_bytes=100, max_asset_bytes=1000, backlog_bytes=2000, backlog_count=2),
            disk_usage=lambda _: usage(2000, 0, free_bytes[0]),
        )
        self.assertTrue(resources.reserve("build", 200, self.root / "build"))
        self.assertEqual(resources.status()["reserved_remaining_bytes"], 200)
        free_bytes[0] = 299
        with self.assertRaisesRegex(BlockedCapacity, "admitted worker reservations"):
            resources.status()
        resources.release("build")
        self.assertEqual(resources.status()["reserved_remaining_bytes"], 0)
        free_bytes[0] = 99
        with self.assertRaises(BlockedCapacity):
            resources.status()

    def test_scratch_accounting_counts_hardlinked_output_once(self):
        scratch = self.root / "links"
        scratch.mkdir()
        candidate = scratch / "candidate"
        candidate.write_bytes(b"x" * 60)
        os.link(candidate, scratch / "output")
        reservation = Reservation(100, scratch)
        self.assertEqual(reservation.remaining, 40)
        (scratch / "distinct").write_bytes(b"x" * 41)
        with self.assertRaises(BlockedCapacity):
            _ = reservation.remaining

    def test_scratch_accounting_tolerates_removed_temporary_entries(self):
        retained = self.root / "retained"
        retained.write_bytes(b"x" * 60)
        disappeared = self.root / "already-removed"
        with patch.object(Path, "rglob", return_value=iter([disappeared, retained])):
            self.assertEqual(Reservation(100, self.root).remaining, 40)

    def test_reuse_check_gates_older_pending_download_graphs(self):
        ledger = Ledger(self.root / "ledger.sqlite3")
        try:
            fetch = ledger.add("run", "book", Kind.FETCH)
            download = ledger.add("run", "book", Kind.DOWNLOAD, "chapter", (fetch,))
            ledger.state(fetch, "done")
            gate = ledger.add("run", "book", Kind.CHECK_EXISTING, dependencies=(fetch,))
            ledger.require_dependency(download, gate)
            self.assertEqual([job.id for job in ledger.ready("run")], [gate])
            ledger.state(gate, "done")
            self.assertEqual([job.id for job in ledger.ready("run")], [download])
            ledger.state(download, "running")
            with self.assertRaises(IntegrityFailure):
                ledger.require_dependency(download, "other")
        finally:
            ledger.close()
