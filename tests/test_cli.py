"""Pinned selection and command dispatch contracts, without external programs or accounts."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import signal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from soundbooth_backup import cli
from soundbooth_backup.errors import Cancelled, IntegrityFailure
from soundbooth_backup.models import LibraryEntry, fingerprint
from soundbooth_backup.service import Report


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.entries = [LibraryEntry(id=f"b{i}", title=f"Title {i} 雪") for i in range(1, 6)]

    def test_selection_is_deduplicated_bounded_and_pinned_to_catalog_order(self):
        self.assertEqual(cli.selection_indices(" 3-5,1,3 ", 5), [0, 2, 3, 4])
        self.assertEqual(cli.selection_indices("ALL", 5), list(range(5)))
        for invalid in ("", "0", "6", "4-2", "1,", "1--2", "1;2", "1.0", "all,1"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                cli.selection_indices(invalid, 5)
        catalog = self.root / "catalog.json"
        cli.save_catalog(catalog, self.entries)
        restored = cli.load_catalog(catalog)
        self.assertEqual([restored[i].id for i in cli.selection_indices("2,4-5", 5)], ["b2", "b4", "b5"])
        self.assertNotIn("token", catalog.read_text().lower())
        with self.assertRaises(FileExistsError):
            cli.save_catalog(catalog, list(reversed(self.entries)))
        self.assertEqual(cli.load_catalog(catalog), self.entries)
        value = json.loads(catalog.read_text())
        value["entries"].reverse()
        catalog.write_text(json.dumps(value))
        with self.assertRaises(IntegrityFailure):
            cli.load_catalog(catalog)

    def test_library_saves_catalog_without_constructing_ffmpeg_or_store(self):
        catalog = self.root / "catalog.json"
        output = io.StringIO()
        with (
            patch.object(cli, "_token", return_value="in-memory-secret"),
            patch.object(cli, "NetworkClient"),
            patch.object(cli, "SoundboothProvider") as provider,
            patch.object(cli, "AudioTools", side_effect=AssertionError("library needs no FFmpeg")),
            patch.object(cli, "Store", side_effect=AssertionError("library needs no backup database")),
            redirect_stdout(output),
        ):
            provider.return_value.library.return_value = self.entries
            result = cli.main(["library", "--save", str(catalog)])
        self.assertEqual(result, 0)
        self.assertEqual(cli.load_catalog(catalog), self.entries)
        self.assertIn("[b1]", output.getvalue())
        self.assertNotIn("in-memory-secret", output.getvalue() + catalog.read_text())

    def test_malformed_catalogs_report_integrity_errors_instead_of_tracebacks(self):
        catalog = self.root / "bad-catalog.json"
        cases = ["[]", "null", "{", '{"entries":{}}']
        for entries in (None, ["not an entry"], [{"id": "b1"}]):
            payload = {"schema": 1, "provider": "soundbooth", "entries": entries}
            payload["fingerprint"] = fingerprint(payload)
            cases.append(json.dumps(payload))
        for raw in cases:
            with self.subTest(raw=raw):
                catalog.write_text(raw)
                with self.assertRaises(IntegrityFailure):
                    cli.load_catalog(catalog)

    def test_backup_uses_exact_catalog_and_never_fetches_live_numbering(self):
        catalog = self.root / "catalog.json"
        cli.save_catalog(catalog, self.entries)
        store = MagicMock()
        store.lock.return_value.__enter__.return_value = store
        store.warnings = []
        with (
            patch.object(cli, "_token", return_value="test-secret"),
            patch.object(cli, "NetworkClient"),
            patch.object(cli, "SoundboothProvider") as provider,
            patch.object(cli, "AudioTools"),
            patch.object(cli, "Store", return_value=store),
            patch.object(cli, "BackupService") as service,
            redirect_stdout(io.StringIO()),
        ):
            provider.return_value.library.side_effect = AssertionError("pinned catalog must not be refreshed")
            service.return_value.run.return_value = Report("run", (), {})
            result = cli.main(
                [
                    "backup",
                    "--root",
                    str(self.root / "backup"),
                    "--catalog",
                    str(catalog),
                    "--select",
                    "2,4-5",
                ]
            )
        self.assertEqual(result, 0)
        self.assertEqual(service.return_value.run.call_args.args[0], [self.entries[i] for i in (1, 3, 4)])
        provider.return_value.library.assert_not_called()

    def test_noninteractive_backup_requires_explicit_selection_and_downloads_nothing(self):
        store = MagicMock()
        store.warnings = []
        errors = io.StringIO()
        with (
            patch.object(cli, "_token", return_value="secret"),
            patch.object(cli, "NetworkClient"),
            patch.object(cli, "SoundboothProvider") as provider,
            patch.object(cli, "AudioTools"),
            patch.object(cli, "Store", return_value=store),
            patch.object(cli, "BackupService") as service,
            patch.object(cli.sys.stdin, "isatty", return_value=False),
            redirect_stdout(io.StringIO()),
            redirect_stderr(errors),
        ):
            provider.return_value.library.return_value = self.entries
            result = cli.main(["backup", "--root", str(self.root / "backup")])
        self.assertEqual(result, 1)
        self.assertIn("requires --select", errors.getvalue())
        service.assert_not_called()

    def test_help_exposes_offline_commands_and_rejects_token_argument(self):
        parser = cli.parser()
        self.assertEqual(parser.parse_args(["verify", "exported"]).command, "verify")
        self.assertEqual(parser.parse_args(["build", "--from-export", "exported"]).source, Path("exported"))
        self.assertEqual(parser.parse_args(["cleanup"]).apply, False)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["library", "--token", "secret"])

    def test_credential_prompt_ctrl_c_exits_and_restores_signal_handler(self):
        previous = signal.getsignal(signal.SIGINT)

        def interrupted_prompt(_):
            handler = signal.getsignal(signal.SIGINT)
            self.assertIs(handler, signal.default_int_handler)
            handler(signal.SIGINT, None)

        with (
            patch.dict(cli.os.environ, {}, clear=True),
            patch.object(cli.getpass, "getpass", side_effect=interrupted_prompt),
            patch.object(cli, "NetworkClient") as client,
            redirect_stderr(io.StringIO()),
        ):
            result = cli.main(["library"])
        self.assertEqual(result, 130)
        self.assertIs(signal.getsignal(signal.SIGINT), previous)
        client.assert_not_called()

    def test_selection_prompt_ctrl_c_exits_before_workers_start(self):
        previous = signal.getsignal(signal.SIGINT)
        store = MagicMock()
        store.warnings = []

        def interrupted_prompt(_):
            handler = signal.getsignal(signal.SIGINT)
            self.assertIs(handler, signal.default_int_handler)
            handler(signal.SIGINT, None)

        with (
            patch.object(cli, "_token", return_value="test"),
            patch.object(cli, "NetworkClient"),
            patch.object(cli, "SoundboothProvider") as provider,
            patch.object(cli, "AudioTools"),
            patch.object(cli, "Store", return_value=store),
            patch.object(cli, "BackupService") as service,
            patch.object(cli.sys.stdin, "isatty", return_value=True),
            patch("builtins.input", side_effect=interrupted_prompt),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            provider.return_value.library.return_value = self.entries
            result = cli.main(["backup", "--root", str(self.root)])
        self.assertEqual(result, 130)
        self.assertIs(signal.getsignal(signal.SIGINT), previous)
        service.assert_not_called()
        store.lock.return_value.__exit__.assert_called_once()

    def test_typed_cancellation_exits_130_for_every_command(self):
        for argv in (["library"], ["verify", "bundle"], ["build", "--from", "bundle"]):
            with (
                self.subTest(argv=argv),
                patch.object(cli, "_run", side_effect=Cancelled("Stopped")),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(cli.main(argv), 130)

    def test_worker_signal_handler_remains_cooperative_outside_prompts(self):
        with cli.cancellation() as event:
            handler = signal.getsignal(signal.SIGINT)
            self.assertIsNot(handler, signal.default_int_handler)
            handler(signal.SIGINT, None)
            self.assertTrue(event.is_set())

    def test_gui_is_lazy_and_missing_optional_dependency_has_install_hint(self):
        import builtins

        real_import = builtins.__import__

        def missing_gui(name, *args, **kwargs):
            if name == "gui":
                raise ModuleNotFoundError("Optional Qt is absent", name="PySide6")
            return real_import(name, *args, **kwargs)

        errors = io.StringIO()
        with (
            patch("builtins.__import__", side_effect=missing_gui),
            redirect_stderr(errors),
            patch.object(cli, "NetworkClient") as client,
        ):
            self.assertEqual(cli.main(["gui"]), 1)
        self.assertIn("--extra gui", errors.getvalue())
        client.assert_not_called()
