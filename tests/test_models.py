"""Strict boundary validation and canonical serialization using synthetic data."""

import json
import unittest

from pydantic import ValidationError

from soundbooth_backup.jobs import BudgetSettings
from soundbooth_backup.models import (
    AudioEvidence,
    AudioSettings,
    Book,
    Chapter,
    LibraryEntry,
    identifier,
)
from soundbooth_backup.network import NetworkSettings


class ModelTests(unittest.TestCase):
    def book(self):
        return Book(
            id="b1", title="Synthetic book", chapters=(Chapter(id="c1", title="Opening", duration_seconds=1),)
        )

    def test_canonical_roundtrip_accepts_json_arrays_and_keeps_immutable_values(self):
        book = self.book()
        snapshot = book.model_dump(mode="json")
        self.assertEqual(snapshot["season"], "")
        self.assertEqual(snapshot["ordinal"], "")
        loaded = Book.model_validate(json.loads(json.dumps(snapshot)))
        self.assertEqual(loaded, book)
        self.assertIsInstance(loaded.chapters, tuple)
        with self.assertRaises(ValidationError):
            loaded.title = "Changed"

    def test_primitive_values_are_not_silently_coerced(self):
        for duration in (True, "1", float("nan"), float("inf"), 0, -1):
            with self.subTest(duration=duration), self.assertRaises(ValidationError):
                Chapter(id="c1", title="Opening", duration_seconds=duration)
        for bad in ("false", 0, 1):
            with self.subTest(cover=bad), self.assertRaises(ValidationError):
                Book.model_validate({**self.book().model_dump(mode="json"), "cover_required": bad})
        with self.assertRaises(ValidationError):
            AudioEvidence(frames=True, normalization="version")
        with self.assertRaises(ValidationError):
            AudioSettings(bitrate_kbps="192")

    def test_duplicate_chapters_and_unknown_snapshot_fields_are_rejected(self):
        book = self.book()
        with self.assertRaises(ValidationError):
            Book(id="b1", title="Synthetic book", chapters=book.chapters * 2)
        with self.assertRaises(ValidationError):
            Book.model_validate({**book.model_dump(mode="json"), "unexpected": "field"})
        with self.assertRaises(ValidationError):
            Book.model_validate({**book.model_dump(mode="json"), "contributors": "not a list"})

    def test_content_identity_keeps_numeric_input_types(self):
        integer = self.book()
        floating = Book(
            id="b1",
            title="Synthetic book",
            chapters=(Chapter(id="c1", title="Opening", duration_seconds=1.0),),
        )
        self.assertIs(type(integer.chapters[0].duration_seconds), int)
        self.assertIs(type(floating.chapters[0].duration_seconds), float)
        self.assertNotEqual(integer.source_key, floating.source_key)

    def test_validation_errors_do_not_expose_input_values(self):
        private_value = "https://invalid.example/private-signed-value"
        with self.assertRaises(ValidationError) as caught:
            LibraryEntry(id=private_value, title="Synthetic book")
        self.assertNotIn(private_value, str(caught.exception))

    def test_resource_and_network_limits_use_strict_constraints(self):
        for values in ({"safety_bytes": -1}, {"backlog_count": True}, {"max_asset_bytes": "100"}):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                BudgetSettings(**values)
        for values in ({"interval": float("inf")}, {"interval": True}, {"retries": 21}, {"timeout": 0}):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                NetworkSettings(**values)

    def test_existing_instances_are_revalidated(self):
        evidence = AudioEvidence(frames=1, normalization="version")
        unvalidated = evidence.model_copy(update={"frames": -1})
        with self.assertRaises(ValidationError):
            AudioEvidence.model_validate(unvalidated)
        book = self.book()
        invalid_chapter = book.chapters[0].model_copy(update={"duration_seconds": -1})
        with self.assertRaises(ValidationError):
            Book.model_validate({**book.model_dump(), "chapters": (invalid_chapter,)})

    def test_identifier_failures_have_a_stable_message(self):
        with self.assertRaisesRegex(ValueError, "^Invalid stable identifier$"):
            identifier("not/stable")
