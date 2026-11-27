from pathlib import Path
import json
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

from soundbooth_backup.preferences import (
    PreferencesSession,
    PreferencesStore,
    PreferenceWarnings,
    default_download_root,
)


@unittest.skipUnless(importlib.util.find_spec("PySide6") is not None, "Qt GUI extra required")
class PreferencesTests(unittest.TestCase):
    def test_failed_credential_read_never_deletes_untouched_token(self):
        self.credentials.load.side_effect = RuntimeError("locked")
        self.store.load()
        self.store.save("/books", [], "")
        self.store.save("/books", [100], None)
        self.credentials.save.assert_not_called()
        self.store.save("/books", [], "replacement")
        self.credentials.save.assert_called_once_with("replacement")
        self.store.save("/books", [], "", clear_token=True)
        self.assertEqual(self.credentials.save.call_args.args, ("",))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / "app-data"
        self.credentials = Mock()
        self.credentials.load.return_value = "saved-secret"
        self.store = PreferencesStore(self.directory, self.credentials)

    def test_default_download_root_uses_configured_downloads_folder(self):
        self.assertEqual(default_download_root(self.directory), self.directory / "Soundbooth Theater")

    def test_default_download_folder(self):
        self.assertEqual(default_download_root(), Path.home() / "Downloads" / "Soundbooth Theater")

    def test_roundtrip_settings_excludes_token_and_unchanged_secret_is_not_written(self):
        self.assertEqual(self.store.load(), ({}, "saved-secret", PreferenceWarnings(credentials="")))
        self.assertEqual(
            self.store.save(
                "/my/books",
                [36, 400, 150, 90, 140],
                "saved-secret",
                include_cover=False,
                splitter_sizes=[880, 320],
            ),
            PreferenceWarnings(),
        )
        self.credentials.save.assert_not_called()
        raw = (self.directory / "settings.ini").read_text(encoding="utf-8")
        self.assertNotIn("secret", raw)
        self.assertEqual(self.store.load()[0]["download_root"], "/my/books")
        loaded = self.store.load()
        self.assertEqual(loaded[0]["splitter_sizes"], [880, 320])
        self.assertEqual(loaded[0]["column_widths"], [36, 400, 150, 90, 140])
        self.assertEqual(loaded[1], "saved-secret")
        self.assertIs(loaded[0]["include_cover_art"], False)
        self.store.save("/my/books", [], None, include_cover=True)
        self.assertIs(self.store.load()[0]["include_cover_art"], True)

    def test_replace_clear_and_invalid_edit_preserves_saved_session(self):
        self.store.load()
        self.store.save("/books", [], None)
        self.credentials.save.assert_not_called()
        self.store.save("/books", [], "new-secret")
        self.credentials.save.assert_called_once_with("new-secret")
        self.store.save("/books", [], "", clear_token=True)
        self.assertEqual(self.credentials.save.call_args.args, ("",))

    def test_unavailable_keychain_never_falls_back_to_plaintext(self):
        self.credentials.load.side_effect = RuntimeError("private details")
        self.credentials.save.side_effect = RuntimeError("private details")
        self.assertIn("could not be restored", self.store.load()[2].message)
        warning = self.store.save("/books", [], "secret-token")
        self.assertIn("memory only", warning.credentials)
        self.assertNotIn("private details", warning.message)
        self.assertNotIn("secret-token", (self.directory / "settings.ini").read_text(encoding="utf-8"))

    def test_corrupt_settings_recover_and_background_saves_keep_latest_edit(self):
        self.directory.mkdir()
        (self.directory / "settings.ini").write_text("[broken", encoding="utf-8")
        session = PreferencesSession(self.store)
        self.assertIn("defaults", session.restore.result()[2].message)
        session.schedule("/first", [], None)
        session.schedule("/latest", [100], None)
        session.close()
        self.assertEqual(self.store.load()[0]["download_root"], "/latest")

    def test_settings_keep_types_and_unicode_across_processes(self):
        from PySide6.QtCore import QByteArray

        geometry = QByteArray(b"\x00\x01example geometry")
        self.store.save(
            "/books/雪",
            [36, 400],
            None,
            {"activity": geometry},
            include_cover=False,
            group_expansion=[["Example Series", "Season 1", False]],
        )
        code = """
import json, sys
from pathlib import Path
from unittest.mock import Mock
from soundbooth_backup.preferences import PreferencesStore
settings, _, warning = PreferencesStore(Path(sys.argv[1]), Mock()).load()
assert not warning, warning
print(json.dumps([settings["download_root"], settings["column_widths"], bytes(settings["window_geometry"]["activity"]).hex(), settings["include_cover_art"], settings["group_expansion"]]))
"""
        result = subprocess.check_output([sys.executable, "-c", code, str(self.directory)], text=True)
        self.assertEqual(
            json.loads(result),
            ["/books/雪", [36, 400], bytes(geometry).hex(), False, [["Example Series", "Season 1", False]]],
        )
