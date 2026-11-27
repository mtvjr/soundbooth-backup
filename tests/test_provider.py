import copy
import json
import unittest

from soundbooth_backup.errors import ProviderSchemaChanged, SourceChanged
from soundbooth_backup.models import AudioEvidence, AudioSettings, Book, Chapter, LibraryEntry
from soundbooth_backup.provider import LIBRARY_COMPLETENESS, SoundboothProvider, parse_library


def owned(book_id="b1", **updates):
    value = dict(
        id=book_id,
        title="Book " + book_id,
        seriesId="series",
        seriesName="Series",
        author="Author",
        seasonName="Season 1",
        ordinal=1,
        purchasedAt="2024-01-01",
    )
    value.update(updates)
    return value


def html(records, split=None):
    flight = "".join(key + ":" + json.dumps(value, ensure_ascii=False) + "\n" for key, value in records)
    if split is None:
        split = [len(flight) // 3, len(flight) // 2]
    chunks = []
    start = 0
    for end in split + [len(flight)]:
        chunks.append(flight[start:end])
        start = end
    return "".join("<script>self.__next_f.push(" + json.dumps([1, part]) + ")</script>" for part in chunks)


def payload():
    return {
        "book": {
            "id": "b1",
            "title": "Títle",
            "series": "Series",
            "people": [{"name": "Narrator"}],
            "cover": "https://cdn.example/cover.jpg",
            "sitePage": "https://soundbooth.app/sale",
        },
        "chapters": [
            {"id": "c1", "name": "Chapter One", "duration": 2.5},
            {"id": "c2", "name": "Chapter Two", "duration": 3},
        ],
        "streamUrls": {
            "c1": "/player/api/stream/c1?quality=192k",
            "c2": "https://media.example/c2?signature=secret",
        },
        "initial": {"listeningPosition": 123, "private": "do not persist"},
    }


class FakeClient:
    def __init__(self, data):
        self.data = data
        self.urls = []

    def json(self, url):
        self.urls.append(url)
        return copy.deepcopy(self.data)


class ProviderTests(unittest.TestCase):
    def test_length_prefixed_text_does_not_create_fake_model_records(self):
        text = "Résumé\n2:30 into the story\n"
        flight = "0:" + json.dumps({"items": [owned()]}) + "\n"
        flight += "5:T" + format(len(text.encode("utf-8")), "x") + "," + text
        flight += "6:" + json.dumps({"unused": True}) + "\n"
        document = "<script>self.__next_f.push(" + json.dumps([1, flight]) + ")</script>"
        self.assertEqual([entry.id for entry in parse_library(document)], ["b1"])

    def test_unused_api_fields_do_not_block_a_selected_book(self):
        data = payload()
        data["streamUrls"]["unused"] = None
        data["book"]["author"] = {"name": "Unused author object"}
        data["book"]["cover"] = {"unused": "artwork"}
        selected = LibraryEntry(id="b1", title="Example", author="Selected author")
        remote = SoundboothProvider(FakeClient(data)).book("b1", entry=selected, no_cover=True)
        self.assertEqual(remote.book.author, "Selected author")
        self.assertFalse(remote.book.cover_required)
        self.assertEqual(set(remote.chapter_urls), {"c1", "c2"})

    def test_used_api_fields_are_still_validated(self):
        for location in (None, "", {"bad": "location"}):
            data = payload()
            data["streamUrls"]["c1"] = location
            with self.subTest(location=location), self.assertRaises(ProviderSchemaChanged):
                SoundboothProvider(FakeClient(data)).book("b1")
        data = payload()
        data["book"]["author"] = {"name": "Not a text author"}
        with self.assertRaises(ProviderSchemaChanged):
            SoundboothProvider(FakeClient(data)).book("b1")

    def test_split_records_unicode_order_dedup_and_no_catalog(self):
        data = html(
            [
                (
                    "0",
                    [
                        "$",
                        "$L1",
                        None,
                        {
                            "items": [owned("b2"), owned("b1", title="Héllo"), owned("b2")],
                            "recommendations": [{"id": "catalog", "title": "Not owned"}],
                        },
                    ],
                )
            ]
        )
        entries = parse_library(data)
        self.assertEqual([e.id for e in entries], ["b2", "b1"])
        self.assertEqual(entries[1].title, "Héllo")
        self.assertEqual(entries[1].ordinal, "1")
        self.assertNotIn("purchasedAt", entries[1].model_dump(mode="json"))
        self.assertEqual(LIBRARY_COMPLETENESS, "unknown")

    def test_every_chunk_split_position(self):
        records = [("a", {"items": [owned()]})]
        flight = "a:" + json.dumps(records[0][1], ensure_ascii=False) + "\n"
        for position in range(len(flight)):
            self.assertEqual(parse_library(html(records, [position]))[0].id, "b1")

    def test_data_reference_collection_and_fields(self):
        entries = parse_library(
            html([("0", {"items": "$a"}), ("a", ["$b"]), ("b", owned(title="$c")), ("c", "Resolved title")])
        )
        self.assertEqual(entries[0].title, "Resolved title")

    def test_unresolved_reference_rejects_partial_result(self):
        for records in (
            [("0", {"items": [owned(), "$dead"]})],
            [("0", {"ownedBooks": [owned(), "$Ldead"]})],
            [("0", {"ownedBooks": [owned(), "$@dead"]})],
            [("0", {"ownedBooks": [owned(title="$Ldead")]})],
            [("0", {"items": "$a"}), ("a", "$b"), ("b", "$a")],
        ):
            with self.assertRaises(ProviderSchemaChanged):
                parse_library(html(records))

    def test_malformed_owned_record_rejects_other_good_results(self):
        for bad in (
            owned(id="../bad"),
            owned(title=""),
            owned(author=123),
            {"id": "b2", "title": "Bad", "purchasedAt": 1},
            owned(ordinal=float("inf")),
        ):
            with self.assertRaises(ProviderSchemaChanged):
                parse_library(html([("0", {"items": [owned(), bad]})]))

    def test_unknown_optional_fields_accepted_conflicts_rejected(self):
        self.assertEqual(parse_library(html([("0", {"items": [owned(newField={"a": 1})]})]))[0].id, "b1")
        with self.assertRaises(ProviderSchemaChanged):
            parse_library(html([("0", {"items": [owned(), owned(title="conflict")]})]))

    def test_unnumbered_resource_hints_do_not_break_owned_library_records(self):
        hint = ':HL["/static/example.css","style"]\n'
        chunks = (hint[:2], hint[2:])
        hints = "".join(
            "<script>self.__next_f.push(" + json.dumps([1, chunk]) + ")</script>" for chunk in chunks
        )
        entries = parse_library(hints + html([("0", {"items": [owned()]})]))
        self.assertEqual([entry.id for entry in entries], ["b1"])
        with self.assertRaisesRegex(ProviderSchemaChanged, "record boundary"):
            parse_library(html([("", {"items": [owned()]})]))

    def test_malformed_model_and_wrapper_are_rejected(self):
        for content in ('0:{"items":[', "0:" + json.dumps({"items": [owned()]}) + "junk\n"):
            page = "<script>self.__next_f.push(" + json.dumps([1, content]) + ")</script>"
            with self.assertRaises(ProviderSchemaChanged):
                parse_library(page)
        with self.assertRaises(ProviderSchemaChanged):
            parse_library('<script>self.__next_f.push(eval("evil"))</script>')

    def test_recognized_empty_library(self):
        for name in ("items", "books", "library", "ownedBooks", "owned", "libraryItems"):
            with self.subTest(name=name):
                self.assertEqual(parse_library(html([("0", {name: []})])), [])
        self.assertEqual(parse_library(html([("0", {"items": "$a"}), ("a", [])])), [])

    def test_unrecognized_library_never_claims_success(self):
        for content in (
            "<html>login</html>",
            html([("0", {"items": None})]),
            html([("0", {"items": [{"id": "x"}], "ownedBooks": []})]),
            html([("0", {"recommendations": {"items": []}})]),
            html([("0", {"catalog": [{"id": "x", "title": "Unowned"}]})]),
        ):
            with self.assertRaises(ProviderSchemaChanged):
                parse_library(content)

    def test_book_separates_transient_sources_from_snapshot(self):
        client = FakeClient(payload())
        provider = SoundboothProvider(client)
        remote = provider.book("b1", LibraryEntry(id="b1", title="Selected", author="Author"))
        self.assertEqual(client.urls, ["https://soundbooth.app/player/api/book/b1"])
        self.assertEqual(remote.book.author, "Author")
        self.assertEqual(remote.book.contributors, ("Narrator",))
        self.assertEqual(
            remote.chapter_urls["c1"], "https://soundbooth.app/player/api/stream/c1?quality=192k"
        )
        saved = json.dumps(remote.book.model_dump(mode="json"))
        for sensitive in ("signature", "listeningPosition", "streamUrls", "initial", "https:"):
            self.assertNotIn(sensitive, saved)
        self.assertTrue(remote.book.cover_required)

    def test_book_captures_season_and_sequence_from_selection(self):
        entry = LibraryEntry(id="b1", title="Selected", series="Series", season="Season 3", ordinal="2")
        book = SoundboothProvider(FakeClient(payload())).book("b1", entry).book
        self.assertEqual(book.series_label, "Series - Season 3")
        self.assertEqual(Book.model_validate(book.model_dump(mode="json")), book)
        self.assertEqual(book.ordinal, "2")

    def test_no_cover_preserves_explicit_policy(self):
        remote = SoundboothProvider(FakeClient(payload())).book("b1", no_cover=True)
        self.assertFalse(remote.book.cover_required)
        self.assertIsNone(remote.cover_url)

    def test_book_uses_metadata_author_when_selection_does_not_supply_one(self):
        data = payload()
        data["book"]["author"] = "Metadata author"
        provider = SoundboothProvider(FakeClient(data))
        self.assertEqual(
            provider.book("b1", LibraryEntry(id="b1", title="b1")).book.author, "Metadata author"
        )
        self.assertEqual(
            provider.book("b1", LibraryEntry(id="b1", title="Selected", author="Library author")).book.author,
            "Library author",
        )

    def test_bad_book_schemas_locations_and_unique_finite_chapters(self):
        cases = []
        for key in ("book", "chapters", "streamUrls"):
            data = payload()
            del data[key]
            cases.append(data)
        data = payload()
        data["book"]["id"] = "other"
        cases.append(data)
        data = payload()
        data["chapters"][1]["id"] = "c1"
        cases.append(data)
        for duration in (0, -1, float("nan"), float("inf"), 10**1000, "3", True):
            data = payload()
            data["chapters"][0]["duration"] = duration
            cases.append(data)
        for location in ("http://media.example/a", "https://private:secret@media.example/a", ""):
            data = payload()
            data["streamUrls"]["c1"] = location
            cases.append(data)
        data = payload()
        data["book"]["cover"] = "http://cdn.example/a"
        cases.append(data)
        for data in cases:
            with self.assertRaises(ProviderSchemaChanged):
                SoundboothProvider(FakeClient(data)).book("b1")

    def test_refresh_preserves_frozen_metadata_and_updates_urls(self):
        client = FakeClient(payload())
        provider = SoundboothProvider(client)
        frozen = provider.book("b1").book
        client.data["book"]["title"] = "New title"
        client.data["chapters"][0]["name"] = "New chapter label"
        client.data["streamUrls"]["c1"] = "https://media.example/renewed?secret=new"
        remote = provider.refresh(frozen)
        self.assertIs(remote.book, frozen)
        self.assertEqual(remote.book.title, "Títle")
        self.assertIn("renewed", remote.chapter_urls["c1"])

    def test_refresh_guards_order_set_duration_and_revision(self):
        for mutation in ("order", "duration", "revision", "id"):
            client = FakeClient(payload())
            provider = SoundboothProvider(client)
            frozen = provider.book("b1").book
            if mutation == "order":
                client.data["chapters"].reverse()
            elif mutation == "duration":
                client.data["chapters"][0]["duration"] += 1
            elif mutation == "revision":
                client.data["chapters"][0]["revision"] = "rev2"
            else:
                client.data["chapters"][0]["id"] = "new"
                client.data["streamUrls"]["new"] = "/player/api/stream/new"
            with self.assertRaises(SourceChanged):
                provider.refresh(frozen)

    def test_refresh_guards_missing_required_cover(self):
        client = FakeClient(payload())
        provider = SoundboothProvider(client)
        frozen = provider.book("b1").book
        client.data["book"]["cover"] = None
        with self.assertRaises(SourceChanged):
            provider.refresh(frozen)

    def test_saved_descriptive_models_reject_wrong_scalar_types(self):
        for key in ("author", "series", "season", "ordinal"):
            with self.assertRaises(ValueError):
                LibraryEntry(id="b1", title="Title", **{key: {"private": "bad"}})
        valid = SoundboothProvider(FakeClient(payload())).book("b1").book.model_dump(mode="json")
        for key, wrong in (
            ("contributors", "characters are not people"),
            ("cover_required", "false"),
            ("chapters", "not a list"),
        ):
            with self.assertRaises(ValueError):
                Book.model_validate({**valid, key: wrong})
        for duration in (True, "2", None):
            with self.assertRaises(ValueError):
                Chapter(id="c", title="Title", duration_seconds=duration)
        with self.assertRaises(ValueError):
            Chapter(id="c", title="Title", duration_seconds=2, revision={"unexpected": "revision"})
        with self.assertRaises(ValueError):
            AudioEvidence(frames=True, normalization="version")
        with self.assertRaises(ValueError):
            AudioSettings(bitrate_kbps=192.5)


if __name__ == "__main__":
    unittest.main()
