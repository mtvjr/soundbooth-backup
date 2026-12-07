"""Offline attribution integrity and production dependency selection."""

import hashlib
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pydantic import ValidationError

from soundbooth_backup.attributions import (
    Attribution,
    AttributionManifest,
    AttributionLibrary,
    AttributionText,
    DocumentSource,
)


def fixture_library(directory: Path) -> AttributionLibrary:
    text = b"Copyright Synthetic Authors\n<plain text>\nPermission granted for this test.\n"
    (directory / "licenses").mkdir()
    (directory / "licenses/example.txt").write_bytes(text)
    component = Attribution(
        id="example",
        name="Example <Component>",
        version="1.0",
        license_expression="MIT",
        project_url="https://example.org/project",
        source_url="https://example.org/source",
        texts=(AttributionText(path="licenses/example.txt", sha256=hashlib.sha256(text).hexdigest()),),
    )
    inventory = b"[]\n"
    (directory / "python-licenses.json").write_bytes(inventory)
    manifest = AttributionManifest(
        inventory=AttributionText(path="python-licenses.json", sha256=hashlib.sha256(inventory).hexdigest()),
        supplemental=(component,),
    )
    (directory / "manifest.json").write_text(manifest.model_dump_json(), encoding="utf-8")
    library = AttributionLibrary(directory)
    (directory / "THIRD_PARTY_NOTICES.txt").write_text(library.notices(), encoding="utf-8")
    return library


class AttributionTests(unittest.TestCase):
    def test_bundled_notices_are_offline_complete_as_recorded_and_exclude_developer_tools(self):
        library = AttributionLibrary()
        library.validate()
        names = {component.id for component in library.components}
        self.assertIn("httpx", names)
        self.assertIn("pyside6-essentials", names)
        self.assertFalse(names & {"pip-licenses", "prettytable", "types-pywin32", "ruff", "mypy"})
        self.assertNotIn("ffmpeg", names)
        self.assertNotIn("Native-component review", library.notices())
        self.assertNotIn("If bundled later", library.notices())
        self.assertNotIn("Not bundled at present", library.notices())

    def test_changed_text_is_detected_without_accessing_the_network(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            library = fixture_library(directory)
            library.validate()
            (directory / "licenses/example.txt").write_text("changed")
            with self.assertRaisesRegex(ValueError, "checksum"):
                library.validate()

    def test_combined_notices_cannot_drift_from_component_texts(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            library = fixture_library(directory)
            (directory / "THIRD_PARTY_NOTICES.txt").write_text("stale")
            with self.assertRaisesRegex(ValueError, "out of date"):
                library.validate()

    def test_unsafe_resource_paths_and_non_web_links_are_rejected(self):
        for path in ("../outside", "/absolute", "licenses/../outside", "licenses\\outside"):
            with self.subTest(path=path), self.assertRaises(ValidationError):
                AttributionText(path=path, sha256="a" * 64)
        for url in ("javascript:alert(1)", "file:///tmp/example", "https://user:secret@example.org"):
            with self.subTest(url=url), self.assertRaises(ValidationError):
                Attribution(
                    id="example",
                    name="Example",
                    version="1",
                    license_expression="MIT",
                    project_url=url,
                )

    def test_internal_notes_and_metadata_overrides_are_not_part_of_the_shipped_schema(self):
        with self.assertRaises(ValidationError):
            Attribution(
                id="example", name="Example", version="1", license_expression="MIT", notes="review pending"
            )
        with self.assertRaises(ValidationError):
            DocumentSource(
                version="1",
                source_url="https://example.org",
                texts=(),
                license_expression="a manual override",
            )

    @unittest.skipUnless(importlib.util.find_spec("packaging"), "attributions dependency group required")
    def test_dependency_walk_honors_platform_markers_and_transitive_extras(self):
        from types import SimpleNamespace
        from tools.collect_attributions import runtime_distributions

        project = {
            "dependencies": ["root[secure]", "windows-only; sys_platform == 'win32'"],
            "optional-dependencies": {"gui": ["gui"]},
        }
        distributions = {
            "root": SimpleNamespace(
                version="1", requires=["child; extra == 'secure'", "unselected; extra == 'other'"]
            ),
            "child": SimpleNamespace(version="1", requires=[]),
            "gui": SimpleNamespace(version="1", requires=[]),
            "windows-only": SimpleNamespace(version="1", requires=[]),
        }
        with (
            patch("tools.collect_attributions.default_environment", return_value={"sys_platform": "linux"}),
            patch("tools.collect_attributions.metadata.distribution", side_effect=distributions.__getitem__),
        ):
            self.assertEqual(set(runtime_distributions(project)), {"root", "child", "gui"})
