"""The single adapter for Soundbooth's undocumented player schema.

The library page does not provide an independently verifiable total or paging
contract. ``library_completeness`` therefore remains explicitly ``unknown``.
Transient stream/cover locations never enter the descriptive Book snapshot.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
from urllib.parse import urljoin

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .errors import (
    ProviderSchemaChanged,
    SourceChanged,
    UnavailableContent,
    PersistentNetworkFailure,
    InvalidMedia,
)
from .models import STRICT, Book, Chapter, Duration, LibraryEntry, NonEmptyText, StableID, Title, identifier
from .network import NetworkClient, validate_url
from .synopsis import Synopsis, SynopsisState, store_url, parse_synopsis
from .flight import decode_flight

ORIGIN = "https://soundbooth.app"
LIBRARY_COMPLETENESS = "unknown"


@dataclass(frozen=True)
class RemoteBook:
    book: Book
    chapter_urls: dict[str, str]
    cover_url: str | None
    synopsis_state: SynopsisState = "unavailable"
    warnings: tuple[str, ...] = ()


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
    records = decode_flight(html)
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

    # Empty named collections are evidence of an empty library; an absent or
    # unrecognized collection must still fail rather than silently erase purchases.
    empty_collection = False
    nonempty_collection = False
    visited: set[tuple[str, bool]] = set()
    collections = {"items", "books", "library", "ownedBooks", "owned", "libraryItems"}

    def walk(value, owned_context=False):
        nonlocal empty_collection, nonempty_collection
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
                if name in collections:
                    collection = resolve(child)
                    if isinstance(collection, list):
                        empty_collection |= not collection
                        nonempty_collection |= bool(collection)
                    else:
                        nonempty_collection = True
                walk(child, owned_context or name in collections)
        elif isinstance(value, list):
            for child in value:
                walk(child, owned_context)

    for value in records.values():
        walk(value)
    if not found and not (empty_collection and not nonempty_collection):
        raise ProviderSchemaChanged(
            "Soundbooth returned a page without recognizable owned library records. "
            "The session may be invalid or expired, or the site format may have changed. "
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
    sitePage: object = None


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

    def book(
        self,
        book_id: str,
        entry: LibraryEntry | None = None,
        no_cover: bool = False,
        *,
        enrich: bool = True,
    ) -> RemoteBook:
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
        state: SynopsisState = "found" if book.description.strip() else "absent"
        warnings: tuple[str, ...] = ()
        if enrich and not book.description.strip():
            outcome = self.synopsis(book_id, metadata.sitePage)
            state, warnings = outcome.state, outcome.warnings
            book = book.model_copy(update={"description": outcome.text})
        return RemoteBook(book, chapter_urls, cover_url, state, warnings)

    def synopsis(self, book_id: str, url: object) -> Synopsis:
        if url is None:
            return Synopsis("absent")
        try:
            target = store_url(url)
            page = self.client.bytes(
                target,
                authenticated=False,
                expected_types=("text/html",),
                max_bytes=8 * 1024**2,
                redirect_validator=store_url,
            ).decode("utf-8")
            text = parse_synopsis(page, book_id, target)
            return Synopsis("found" if text.strip() else "absent", text)
        except (
            UnavailableContent,
            ProviderSchemaChanged,
            PersistentNetworkFailure,
            InvalidMedia,
            UnicodeError,
        ):
            return Synopsis(
                "unavailable", warnings=("Episode synopsis unavailable; audio backup can continue.",)
            )

    def refresh(self, frozen: Book, entry: LibraryEntry | None = None) -> RemoteBook:
        fresh = self.book(frozen.id, entry=entry, no_cover=not frozen.cover_required, enrich=False)
        if fresh.book.source_key != frozen.source_key:
            raise SourceChanged("The selected book's ordered chapters or source descriptors changed")
        if frozen.cover_required and fresh.cover_url is None:
            raise SourceChanged("The selected book's required artwork is no longer available")
        # Preserve selected labels and artwork policy; only transient locations change.
        return RemoteBook(frozen, fresh.chapter_urls, fresh.cover_url)
