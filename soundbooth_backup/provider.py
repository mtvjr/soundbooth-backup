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

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .errors import ProviderSchemaChanged, SourceChanged, UnavailableContent
from .models import STRICT, Book, Chapter, Duration, LibraryEntry, NonEmptyText, StableID, Title, identifier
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
    flight = "".join(parser.chunks).encode("utf-8")
    records: dict[str, object] = {}
    decoder = json.JSONDecoder()
    offset = 0
    while offset < len(flight):
        match = re.match(rb"([0-9a-f]*):", flight[offset:])
        if match is None:
            raise ProviderSchemaChanged("Invalid library record boundary")
        start = offset + match.end()
        # React Flight resource hints can omit the record ID. Other rows still
        # require an ID, including every model referenced by owned collections.
        if not match[1] and flight[start : start + 1] != b"H":
            raise ProviderSchemaChanged("Invalid library record boundary")
        if flight[start : start + 1] == b"T":
            header = re.match(rb"T([0-9a-f]+),", flight[start:])
            if header is None:
                raise ProviderSchemaChanged("Invalid library text record")
            text_start = start + header.end()
            offset = text_start + int(header[1], 16)
            if offset > len(flight):
                raise ProviderSchemaChanged("Incomplete library text record")
            try:
                text = flight[text_start:offset].decode("utf-8")
            except UnicodeError:
                raise ProviderSchemaChanged("Invalid library text record encoding") from None
            record_id = match[1].decode("ascii")
            if record_id in records and records[record_id] != text:
                raise ProviderSchemaChanged("Conflicting library model record")
            records[record_id] = text
            continue
        end = flight.find(b"\n", start)
        end = len(flight) if end < 0 else end
        try:
            payload = flight[start:end].decode("utf-8").rstrip("\r")
        except UnicodeError:
            raise ProviderSchemaChanged("Invalid library record encoding") from None
        offset = end + 1
        # Module, hint and error rows are not JSON model records.
        if not payload or payload[0] not in '[{"0123456789-tfn':
            continue
        try:
            value, consumed = decoder.raw_decode(payload)
        except ValueError:
            raise ProviderSchemaChanged("Malformed library model record") from None
        if consumed != len(payload):
            raise ProviderSchemaChanged("Invalid library model record boundary")
        record_id = match[1].decode("ascii")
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
                        id=book_id,
                        title=title,
                        author=_text(resolve(value.get("author")), "author"),
                        series=_text(resolve(value.get("seriesName")), "series name"),
                        season=_text(resolve(value.get("seasonName")), "season name"),
                        ordinal=str(ordinal),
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


class _ProviderRecord(BaseModel):
    # Provider responses gain fields over time; only the fields read here are validated.
    model_config = ConfigDict(**{**STRICT, "extra": "ignore"})


class _Person(_ProviderRecord):
    name: str | None = None


class _Series(_ProviderRecord):
    name: str | None = ""


class _BookMetadata(_ProviderRecord):
    id: StableID
    title: Title
    people: list[_Person] = Field(default_factory=list)
    cover: object = None
    author: object = None
    series: str | _Series | None = None
    description: str | None = None


class _ChapterMetadata(_ProviderRecord):
    id: StableID
    name: Title
    duration: Duration
    revision: str | None = None


class _BookResponse(_ProviderRecord):
    book: _BookMetadata
    chapters: list[_ChapterMetadata]
    streams: dict[str, object] = Field(alias="streamUrls")


_OPTIONAL_TEXT = TypeAdapter(str | None, config=_ProviderRecord.model_config)
_OPTIONAL_COVER = TypeAdapter(NonEmptyText | None, config=_ProviderRecord.model_config)
_STREAM = TypeAdapter(NonEmptyText, config=_ProviderRecord.model_config)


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
            response = _BookResponse.model_validate(data)
            metadata = response.book
            if metadata.id != book_id:
                raise ValueError("Provider returned a different book")
            chapters = tuple(
                Chapter(
                    id=raw.id, title=raw.name, duration_seconds=float(raw.duration), revision=raw.revision
                )
                for raw in response.chapters
            )
            chapter_urls = {
                chapter.id: validate_url(
                    urljoin(ORIGIN, _STREAM.validate_python(response.streams[chapter.id]))
                )
                for chapter in chapters
            }
            cover = None if no_cover else _OPTIONAL_COVER.validate_python(metadata.cover)
            cover_url = validate_url(cover) if cover else None
            series_value = metadata.series.name if isinstance(metadata.series, _Series) else metadata.series
            series = series_value if series_value is not None else entry.series if entry else ""
            author = (
                entry.author
                if entry and entry.author
                else _OPTIONAL_TEXT.validate_python(metadata.author) or ""
            )
            book = Book(
                id=book_id,
                title=metadata.title,
                chapters=chapters,
                author=author,
                series=series,
                season=entry.season if entry else "",
                ordinal=entry.ordinal if entry else "",
                contributors=tuple(person.name or "" for person in metadata.people),
                description=metadata.description or "",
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
