"""The single adapter for Soundbooth's undocumented player schema.

The library page does not provide an independently verifiable total or paging
contract. ``library_completeness`` therefore remains explicitly ``unknown``.
Transient stream/cover locations never enter the descriptive Book snapshot.
"""

from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
import json
import math
import re
from urllib.parse import urljoin

from .errors import ProviderSchemaChanged, SourceChanged, UnavailableContent
from .models import Book, Chapter, LibraryEntry, identifier
from .network import NetworkClient, validate_url

ORIGIN = "https://soundbooth.app"
LIBRARY_COMPLETENESS = "unknown"


@dataclass(frozen=True)
class RemoteBook:
    book: Book
    chapter_urls: dict[str, str]
    cover_url: str | None


class _FlightParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.in_script = False
        self.script: list[str] = []
        self.chunks: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.in_script = True
            self.script = []

    def handle_data(self, data):
        if self.in_script:
            self.script.append(data)

    def handle_endtag(self, tag):
        if tag != "script" or not self.in_script:
            return
        self.in_script = False
        script = "".join(self.script)
        for match in re.finditer(r"self\.__next_f\.push\(\s*", script):
            try:
                value, end = json.JSONDecoder().raw_decode(script, match.end())
            except ValueError:
                raise ProviderSchemaChanged("Malformed library flight chunk") from None
            if not script[end:].lstrip().startswith(")"):
                raise ProviderSchemaChanged("Malformed library flight wrapper")
            if isinstance(value, list) and len(value) >= 2 and value[0] == 1:
                if not isinstance(value[1], str):
                    raise ProviderSchemaChanged("Invalid library flight chunk")
                self.chunks.append(value[1])


def _text(value, field: str, default: str = "") -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ProviderSchemaChanged(f"Invalid provider {field}")
    return value


def parse_library(html: str) -> list[LibraryEntry]:
    """Extract only recognizable owned records, never execute embedded scripts.

    String flight chunks are concatenated before decoding JSON records. Relevant
    data references are resolved against record IDs; unresolved owned collections
    and malformed owned records fail the entire parse instead of shrinking it.
    The result is an observed list, with completeness explicitly unknown.
    """
    parser = _FlightParser()
    parser.feed(html)
    parser.close()
    flight = "".join(parser.chunks)
    records: dict[str, object] = {}
    decoder = json.JSONDecoder()
    for match in re.finditer(r"(?:^|\n)([0-9a-f]+):", flight):
        start = match.end()
        # Flight also has module, hint, error and text record types, which are
        # not JSON model records. Do not execute or reinterpret those records.
        if start >= len(flight) or flight[start] not in '[{"0123456789-tfn':
            continue
        try:
            value, end = decoder.raw_decode(flight, start)
        except ValueError:
            raise ProviderSchemaChanged("Malformed library model record") from None
        if end < len(flight) and flight[end] not in "\r\n":
            raise ProviderSchemaChanged("Invalid library model record boundary")
        record_id = match[1]
        if record_id in records and records[record_id] != value:
            raise ProviderSchemaChanged("Conflicting library model record")
        records[record_id] = value
    found: dict[str, LibraryEntry] = {}

    def resolve(value, seen=frozenset()):
        if isinstance(value, str) and re.fullmatch(r"\$(?:L|@)[0-9a-f]+", value):
            # Lazy/promise references need a different Flight interpretation.
            # Never silently drop one from a recognized owned collection.
            raise ProviderSchemaChanged("Unsupported owned library data reference")
        if isinstance(value, str) and re.fullmatch(r"\$[0-9a-f]+", value):
            key = value[1:]
            if key not in records or key in seen:
                raise ProviderSchemaChanged("Unresolved library data reference")
            return resolve(records[key], seen | {key})
        return value

    visited: set[tuple[str, bool]] = set()
    collections = {"items", "books", "library", "ownedBooks", "owned", "libraryItems"}

    def walk(value, owned_context=False):
        if owned_context and isinstance(value, str) and re.fullmatch(r"\$(?:L|@)[0-9a-f]+", value):
            resolve(value)
        if isinstance(value, str) and re.fullmatch(r"\$[0-9a-f]+", value):
            if not owned_context:
                return
            key = (value, owned_context)
            if key in visited:
                return
            visited.add(key)
            walk(resolve(value), owned_context)
        elif isinstance(value, dict):
            if "purchasedAt" in value:
                if not {"id", "title", "seriesId"}.issubset(value):
                    raise ProviderSchemaChanged("Malformed owned library record")
                try:
                    series_id = resolve(value["seriesId"])
                    if series_id is not None and not isinstance(series_id, str):
                        raise ValueError
                    resolve(value["purchasedAt"])
                    book_id = identifier(resolve(value["id"]))
                    title = _text(resolve(value["title"]), "library title")
                    ordinal = resolve(value.get("ordinal", ""))
                    if ordinal is None:
                        ordinal = ""
                    if not isinstance(ordinal, (str, int, float)) or isinstance(ordinal, bool):
                        raise ValueError
                    if isinstance(ordinal, float) and not math.isfinite(ordinal):
                        raise ValueError
                    entry = LibraryEntry(
                        book_id,
                        title,
                        _text(resolve(value.get("author")), "author"),
                        _text(resolve(value.get("seriesName")), "series name"),
                        _text(resolve(value.get("seasonName")), "season name"),
                        str(ordinal),
                    )
                except (ValueError, TypeError):
                    raise ProviderSchemaChanged("Invalid owned library record") from None
                if book_id in found and found[book_id] != entry:
                    raise ProviderSchemaChanged("Conflicting owned library records")
                found.setdefault(book_id, entry)
            for name, child in value.items():
                # Recommendations/catalog subtrees never establish ownership.
                if name in ("recommendations", "catalog", "suggestions"):
                    continue
                walk(child, owned_context or name in collections)
        elif isinstance(value, list):
            for child in value:
                walk(child, owned_context)

    for value in records.values():
        walk(value)
    if not found:
        raise ProviderSchemaChanged(
            "Soundbooth returned a page without recognizable owned library records. "
            "The session may be invalid or expired, the library may be empty, or the site format may have changed. "
            "Sign in to Soundbooth, confirm your books appear in the player library, then copy a fresh "
            "__Secure-authjs.session-token cookie Value. Library completeness is unknown."
        )
    return list(found.values())


class SoundboothProvider:
    library_completeness = LIBRARY_COMPLETENESS

    def __init__(self, client: NetworkClient):
        self.client = client

    def library(self) -> list[LibraryEntry]:
        html = self.client.bytes(ORIGIN + "/player/library", expected_types=("text/html",))
        try:
            return parse_library(html.decode("utf-8"))
        except UnicodeError:
            raise ProviderSchemaChanged("Library page is not valid UTF-8") from None

    def book(self, book_id: str, entry: LibraryEntry | None = None, no_cover: bool = False) -> RemoteBook:
        try:
            identifier(book_id)
        except (ValueError, TypeError):
            raise ProviderSchemaChanged("Invalid requested book ID") from None
        if entry is not None and entry.id != book_id:
            raise ProviderSchemaChanged("Selected library entry does not match the requested book")
        data = self.client.json(ORIGIN + "/player/api/book/" + book_id)
        try:
            metadata = data["book"]
            raw_chapters = data["chapters"]
            streams = data["streamUrls"]
            if (
                not isinstance(metadata, dict)
                or not isinstance(raw_chapters, list)
                or not isinstance(streams, dict)
            ):
                raise ValueError
            if metadata.get("id") != book_id:
                raise ValueError
            people = metadata.get("people", [])
            if not isinstance(people, list) or any(not isinstance(p, dict) for p in people):
                raise ValueError
            contributors = tuple(_text(p.get("name"), "contributor") for p in people)
            chapters = []
            chapter_urls = {}
            for raw in raw_chapters:
                if not isinstance(raw, dict):
                    raise ValueError
                chapter_id = identifier(raw["id"])
                duration = raw["duration"]
                if isinstance(duration, bool) or not isinstance(duration, (int, float)):
                    raise ValueError
                revision = raw.get("revision")
                if revision is not None and not isinstance(revision, str):
                    raise ValueError
                chapters.append(
                    Chapter(chapter_id, _text(raw["name"], "chapter name"), float(duration), revision)
                )
                location = streams[chapter_id]
                if not isinstance(location, str) or not location:
                    raise ValueError
                chapter_urls[chapter_id] = validate_url(urljoin(ORIGIN, location))
            cover = metadata.get("cover")
            if cover is not None and (not isinstance(cover, str) or not cover):
                raise ValueError
            cover_url = validate_url(cover) if cover and not no_cover else None
            title = _text(metadata["title"], "book title")
            series_value = metadata.get("series")
            if isinstance(series_value, dict):
                series_value = series_value.get("name", "")
            series = _text(series_value, "book series", entry.series if entry else "")
            author = entry.author if entry and entry.author else _text(metadata.get("author"), "author")
            book = Book(
                book_id,
                title,
                tuple(chapters),
                author=author,
                series=series,
                season=entry.season if entry else "",
                ordinal=entry.ordinal if entry else "",
                contributors=contributors,
                description=_text(metadata.get("description"), "description"),
                cover_required=cover_url is not None,
            )
        except (KeyError, ValueError, TypeError, OverflowError, UnavailableContent):
            raise ProviderSchemaChanged("Malformed provider book metadata or source location") from None
        return RemoteBook(book, chapter_urls, cover_url)

    def refresh(self, frozen: Book, entry: LibraryEntry | None = None) -> RemoteBook:
        fresh = self.book(frozen.id, entry=entry, no_cover=not frozen.cover_required)
        if fresh.book.source_key != frozen.source_key:
            raise SourceChanged("The selected book's ordered chapters or source descriptors changed")
        if frozen.cover_required and fresh.cover_url is None:
            raise SourceChanged("The selected book's required artwork is no longer available")
        # Preserve selected labels and artwork policy; only transient locations change.
        return RemoteBook(frozen, fresh.chapter_urls, fresh.cover_url)
