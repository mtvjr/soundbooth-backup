"""Synthetic episode store fixtures and optional enrichment boundaries."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx

from soundbooth_backup.desktop import DesktopController
from soundbooth_backup.errors import Cancelled, ProviderSchemaChanged
from soundbooth_backup.models import LibraryEntry
from soundbooth_backup.network import NetworkClient, NetworkSettings
from soundbooth_backup.previews import Preview, PreviewCache
from soundbooth_backup.provider import RemoteBook, SoundboothProvider
from soundbooth_backup.synopsis import Synopsis, parse_synopsis, preserve_description
from tests.test_provider import payload, html

URL = "https://soundbooth.app/example/episode-one"
TEXT = "Synopsis with <literal text>\nSecond paragraph: café & friends."


def page(text=TEXT):
    return html(
        [
            ("0", {"groupItems": "$1", "unrelatedComponent": "$9"}),
            (
                "1",
                [
                    {"_id": "other", "slug": "other", "description": "Wrong episode"},
                    {"_id": "b1", "slug": "episode-one", "description": text},
                ],
            ),
        ]
    )


class SynopsisTests(unittest.TestCase):
    def test_exact_identity_and_plain_text(self):
        self.assertEqual(parse_synopsis(page(), "b1", URL + "/"), TEXT)
        for book_id, url in [("missing", URL), ("b1", URL + "-wrong")]:
            with self.assertRaises(ProviderSchemaChanged):
                parse_synopsis(page(), book_id, url)

    def test_references_utf8_and_conflicting_matches(self):
        text = "Résumé\n0:not a model\n"
        flight = (
            "0:"
            + json.dumps({"groupItems": [{"_id": "b1", "slug": "episode-one", "description": "$a"}]})
            + "\n"
        )
        flight += "a:T" + format(len(text.encode()), "x") + "," + text
        document = "<script>self.__next_f.push(" + json.dumps([1, flight]) + ")</script>"
        self.assertEqual(parse_synopsis(document, "b1", URL), text)
        for description in ("$9", "$L9", 42):
            with self.assertRaises(ProviderSchemaChanged):
                parse_synopsis(page(description), "b1", URL)
        conflict = html(
            [
                (
                    "0",
                    {
                        "groupItems": [
                            {"_id": "b1", "slug": "episode-one", "description": "One"},
                            {"_id": "b1", "slug": "episode-one", "description": "Two"},
                        ]
                    },
                )
            ]
        )
        with self.assertRaises(ProviderSchemaChanged):
            parse_synopsis(conflict, "b1", URL)
        self.assertEqual(parse_synopsis(page("$$5 prize"), "b1", URL), "$5 prize")

    def test_literal_text_records_are_not_decoded_as_model_strings(self):
        for text in ("$$ reward", "$b", "$L9", "$@9"):
            flight = (
                "0:"
                + json.dumps({"groupItems": [{"_id": "b1", "slug": "episode-one", "description": "$a"}]})
                + "\n"
            )
            flight += "a:T" + format(len(text.encode()), "x") + "," + text
            document = "<script>self.__next_f.push(" + json.dumps([1, flight]) + ")</script>"
            with self.subTest(text=text):
                self.assertEqual(parse_synopsis(document, "b1", URL), text)
        # Model string aliases still decode escapes, once only.
        document = html(
            [
                ("0", {"groupItems": [{"_id": "b1", "slug": "episode-one", "description": "$a"}]}),
                ("a", "$$$ reward"),
            ]
        )
        self.assertEqual(parse_synopsis(document, "b1", URL), "$$ reward")

    def fetch(self, description=None, location=URL, store_status=200, redirect=None):
        data = payload()
        data["book"].update(description=description, sitePage=location)
        requests = []

        def handle(request):
            requests.append(request)
            if request.url.path.startswith("/player/api/book/"):
                return httpx.Response(200, json=data)
            self.assertNotIn("cookie", request.headers)
            if redirect:
                return httpx.Response(302, headers={"Location": redirect})
            return httpx.Response(store_status, text=page(), headers={"Content-Type": "text/html"})

        client = NetworkClient(
            "secret",
            NetworkSettings(interval=0, mib_per_second=0, retries=0),
            transport=httpx.MockTransport(handle),
        )
        self.addCleanup(client.close)
        return SoundboothProvider(client), requests

    def test_missing_description_fallback_and_api_precedence(self):
        for description in (None, "", " \t"):
            provider, requests = self.fetch(description)
            remote = provider.book("b1")
            self.assertEqual(remote.book.description, TEXT)
            self.assertEqual(remote.synopsis_state, "found")
            self.assertEqual(len(requests), 2)
        provider, requests = self.fetch("API text")
        self.assertEqual(provider.book("b1").book.description, "API text")
        self.assertEqual(len(requests), 1)

    def test_store_failures_are_nonfatal_and_redirects_rejected_before_fetch(self):
        for kwargs in (
            {"store_status": 503},
            {"location": "https://unrelated.example/path/x"},
            {"redirect": "https://unrelated.example/path/x"},
            {"redirect": "https://soundbooth.app/player/library"},
        ):
            provider, requests = self.fetch(**kwargs)
            remote = provider.book("b1")
            self.assertEqual(remote.book.description, "")
            self.assertEqual(remote.synopsis_state, "unavailable")
            self.assertTrue(remote.warnings)
            self.assertTrue(all(r.url.host == "soundbooth.app" for r in requests))
            self.assertLessEqual(len(requests), 2)

    def test_cancellation_and_url_renewal(self):
        provider, requests = self.fetch()
        frozen = provider.book("b1").book
        requests.clear()
        self.assertEqual(provider.refresh(frozen).book, frozen)
        self.assertEqual(len(requests), 1)
        with patch.object(provider.client, "bytes", side_effect=Cancelled("Cancelled")):
            with self.assertRaises(Cancelled):
                provider.synopsis("b1", URL)

    def test_empty_or_failed_synopsis_retries_only_on_explicit_refresh(self):
        for state in ("absent", "unavailable"):
            provider, _ = self.fetch()
            book = provider.book("b1", enrich=False).book
            entry = LibraryEntry(id="b1", title="Example")
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                cache = PreviewCache(root)
                cache.save(entry, Preview(book))
                controller = DesktopController(root)
                controller._entries = (entry,)
                try:
                    with (
                        patch("soundbooth_backup.desktop.SoundboothProvider", return_value=provider),
                        patch.object(provider, "synopsis", return_value=Synopsis(state)) as lookup,
                    ):
                        controller._scan_previews(root, (entry,), {}, "secret", NetworkSettings())
                        self.assertEqual(lookup.call_count, 1)
                        controller._scan_previews(root, (entry,), {}, "secret", NetworkSettings())
                        self.assertEqual(lookup.call_count, 1)
                        controller._scan_previews(root, (entry,), {}, "secret", NetworkSettings(), True)
                        self.assertEqual(lookup.call_count, 2)
                    self.assertEqual(cache.read(entry).synopsis_state, state)
                finally:
                    controller.shutdown()

    def test_blank_backup_bound_preview_enriched_once_without_artwork_loss(self):
        provider, _ = self.fetch()
        book = provider.book("b1", enrich=False).book
        entry = LibraryEntry(id="b1", title="Example")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backup = root / "manifest-placeholder"
            backup.write_bytes(b"synthetic")
            cache = PreviewCache(root)
            cache.save(entry, Preview(book, b"cover"), backup=backup)
            controller = DesktopController(root)
            controller._entries = (entry,)
            self.addCleanup(controller.shutdown)
            with patch("soundbooth_backup.desktop.SoundboothProvider", return_value=provider):
                controller._scan_previews(
                    root, (entry,), {entry.id: backup}, "secret", NetworkSettings(interval=0)
                )
            preview = cache.read(entry, backup=backup)
            self.assertEqual(preview.book.description, TEXT)
            self.assertEqual(preview.cover, b"cover")
            self.assertEqual(preview.synopsis_state, "found")
            with patch("soundbooth_backup.desktop.NetworkClient", side_effect=AssertionError("No fetch")):
                controller._scan_previews(root, (entry,), {entry.id: backup}, "secret", NetworkSettings())
            self.assertEqual(preserve_description(book, preview.book).description, TEXT)
            self.assertEqual(book.source_key, preview.book.source_key)

    def test_cover_repair_keeps_completed_snapshot_and_clears_stale_errors(self):
        provider, _ = self.fetch()
        old = provider.book("b1", enrich=False).book
        fresh = old.model_copy(update={"title": "New upstream title", "description": TEXT})
        entry = LibraryEntry(id="b1", title="Example")
        for status in (200, 503):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                backup = root / "manifest-placeholder"
                backup.write_bytes(b"synthetic")
                cache = PreviewCache(root)
                cache.save(entry, Preview(old, b"old cover", cover_pending=True), backup=backup)
                controller = DesktopController(root)
                controller._entries = (entry,)
                controller._preview_errors[entry.id] = "Old metadata error"
                fake_provider = Mock()
                fake_provider.book.return_value = RemoteBook(fresh, {}, "https://cdn.example/image", "found")

                def client_factory(token, settings, response_status=status, **kwargs):
                    return NetworkClient(
                        token,
                        NetworkSettings(interval=0, mib_per_second=0, retries=0),
                        transport=httpx.MockTransport(
                            lambda r: httpx.Response(
                                response_status, content=b"new cover", headers={"Content-Type": "image/png"}
                            )
                        ),
                        **kwargs,
                    )

                try:
                    with (
                        patch("soundbooth_backup.desktop.SoundboothProvider", return_value=fake_provider),
                        patch("soundbooth_backup.desktop.NetworkClient", side_effect=client_factory),
                    ):
                        controller._scan_previews(
                            root, (entry,), {entry.id: backup}, "secret", NetworkSettings()
                        )
                    saved = cache.read(entry, backup=backup)
                    self.assertEqual(saved.book, old.model_copy(update={"description": TEXT}))
                    self.assertEqual(saved.cover, b"new cover" if status == 200 else b"old cover")
                    self.assertEqual(saved.cover_pending, status != 200)
                    self.assertNotEqual(controller._preview_errors.get(entry.id), "Old metadata error")
                finally:
                    controller.shutdown()
