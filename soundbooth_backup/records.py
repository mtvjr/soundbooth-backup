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
        if len(self.sources) != len(self.book.chapters):
            raise ValueError("Incomplete chapter inventory")
        for chapter, source in zip(self.book.chapters, self.sources, strict=True):
            if source.kind != "source" or source.source_key != chapter.source_key:
                raise ValueError("Invalid chapter association")
            if source.frames is None or source.normalization != self.normalization:
                raise ValueError("Missing source verification evidence")
        if self.cover is not None and self.cover.kind != "cover":
            raise ValueError("Invalid artwork")
        if self.book.cover_required and self.cover is None:
            raise ValueError("Required cover absent")
        if self.build_fingerprint != build_fingerprint(
            self.book, self.sources, self.cover, self.settings, self.normalization
        ):
            raise ValueError("Manifest build fingerprint mismatch")
        return self
