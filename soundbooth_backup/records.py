"""Typed manifests and their cross-record integrity rules."""

from collections.abc import Sequence
from typing import Annotated, Literal, Self

from pydantic import ConfigDict, Field, model_validator

from .models import (
    Asset,
    AudioSettings,
    Book,
    Checksum,
    DomainValue,
    NonEmptyText,
    PositiveInt,
    StableID,
    fingerprint,
)


class AudioRecord(DomainValue):
    path: Literal["audiobook.m4b"] = "audiobook.m4b"
    sha256: Checksum
    size: PositiveInt


def build_fingerprint(
    book: Book, sources: Sequence[Asset], cover: Asset | None, settings: AudioSettings, normalization: str
) -> str:
    return fingerprint(
        {
            "book": book.model_dump(mode="json"),
            "sources": [source.sha256 for source in sources],
            "cover": cover.sha256 if cover else None,
            "settings": settings.model_dump(mode="json"),
            "normalization": normalization,
        }
    )


def check_contents(book: Book, sources: Sequence[Asset], cover: Asset | None, normalization: str) -> None:
    """Cross-record rules for a generation's inputs, independent of its built audio."""
    if len(sources) != len(book.chapters):
        raise ValueError("Incomplete chapter inventory")
    for chapter, source in zip(book.chapters, sources, strict=True):
        if source.kind != "source" or source.source_key != chapter.source_key:
            raise ValueError("Invalid chapter association")
        if source.frames is None or source.normalization != normalization:
            raise ValueError("Missing source verification evidence")
    if cover is not None and cover.kind != "cover":
        raise ValueError("Invalid artwork")
    if book.cover_required and cover is None:
        raise ValueError("Required cover absent")


class Manifest(DomainValue):
    model_config = ConfigDict(serialize_by_alias=True, validate_by_name=True)

    schema_version: Literal[1] = Field(alias="schema")
    representation: Literal["managed", "portable"]
    book: Book
    sources: Annotated[tuple[Asset, ...], Field(strict=False)]
    cover: Asset | None
    audio: AudioRecord
    settings: AudioSettings
    normalization: NonEmptyText
    generation_id: StableID
    run_id: StableID
    previous_generation: StableID | None
    build_fingerprint: Checksum
    tools: dict[str, str] = Field(default_factory=dict)

    @property
    def assets(self) -> tuple[Asset, ...]:
        return self.sources + ((self.cover,) if self.cover else ())

    @model_validator(mode="after")
    def check_integrity(self) -> Self:
        check_contents(self.book, self.sources, self.cover, self.normalization)
        if self.build_fingerprint != build_fingerprint(
            self.book, self.sources, self.cover, self.settings, self.normalization
        ):
            raise ValueError("Manifest build fingerprint mismatch")
        return self
