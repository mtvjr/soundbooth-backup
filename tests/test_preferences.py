from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import Mock

from soundbooth_backup.preferences import PreferencesSession, PreferencesStore, default_download_root


class PreferencesTests(unittest.TestCase):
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
        self.assertEqual(self.store.load(), ({}, "saved-secret", ""))
        self.assertEqual(self.store.save("/my/books", [36, 400, 150, 90, 140], "saved-secret"), "")
        self.credentials.save.assert_not_called()
        raw = (self.directory / "settings.json").read_text()
        self.assertNotIn("secret", raw)
        self.assertEqual(json.loads(raw)["download_root"], "/my/books")
        loaded = self.store.load()
        self.assertEqual(loaded[0]["column_widths"], [36, 400, 150, 90, 140])
        self.assertEqual(loaded[1], "saved-secret")

    def test_replace_clear_and_invalid_edit_preserves_saved_session(self):
        self.store.load()
        self.store.save("/books", [], None)
        self.credentials.save.assert_not_called()
        self.store.save("/books", [], "new-secret")
        self.credentials.save.assert_called_once_with("new-secret")
        self.store.save("/books", [], "")
        self.assertEqual(self.credentials.save.call_args.args, ("",))

    def test_unavailable_keychain_never_falls_back_to_plaintext(self):
        self.credentials.load.side_effect = RuntimeError("private details")
        self.credentials.save.side_effect = RuntimeError("private details")
        self.assertIn("could not be restored", self.store.load()[2])
        warning = self.store.save("/books", [], "secret-token")
        self.assertIn("memory only", warning)
        self.assertNotIn("private details", warning)
        self.assertNotIn("secret-token", (self.directory / "settings.json").read_text())

    def test_corrupt_settings_recover_and_background_saves_keep_latest_edit(self):
        self.directory.mkdir()
        (self.directory / "settings.json").write_text("broken")
        session = PreferencesSession(self.store)
        self.assertIn("defaults", session.restore.result()[2])
        session.schedule("/first", [], None)
        session.schedule("/latest", [100], None)
        session.close()
        self.assertEqual(
            json.loads((self.directory / "settings.json").read_text())["download_root"], "/latest"
        )
