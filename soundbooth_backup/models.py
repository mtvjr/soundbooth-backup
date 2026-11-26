"""Strict, immutable domain values validated by Pydantic."""

from __future__ import annotations
import hashlib
import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, TypeAdapter, ValidationError, field_validator

STRICT = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
StableID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
Checksum = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
NonEmptyText = Annotated[str, Field(min_length=1)]
Title = Annotated[str, Field(pattern=r"\S")]
PositiveInt = Annotated[int, Field(gt=0)]
# Numeric identity is part of content fingerprints; preserve integer and float inputs.
Duration = Annotated[int | FiniteFloat, Field(gt=0)]
_IDENTIFIER = TypeAdapter(StableID, config=STRICT)


def identifier(value: str) -> str:
    try:
        return _IDENTIFIER.validate_python(value)
    except ValidationError:
        raise ValueError("Invalid stable identifier") from None


def fingerprint(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def normalize_text(value: str) -> str:
    """Canonical provider text used by both frozen snapshots and media tags."""
    return value.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")


class DomainValue(BaseModel):
    model_config = ConfigDict(**STRICT, frozen=True, revalidate_instances="always")


class Chapter(DomainValue):
    id: StableID
    title: Title
    duration_seconds: Duration
    revision: str | None = None

    @field_validator("title", mode="before")
    @classmethod
    def canonical_text(cls, value):
        return normalize_text(value) if isinstance(value, str) else value

    @property
    def source_key(self) -> str:
        return fingerprint((self.id, self.duration_seconds, self.revision))


class Book(DomainValue):
    id: StableID
    title: Title
    chapters: Annotated[tuple[Chapter, ...], Field(min_length=1, strict=False)]
    author: str = ""
    series: str = ""
    contributors: Annotated[tuple[str, ...], Field(strict=False)] = ()
    description: str = ""
    cover_required: bool = False
    season: str = ""
    ordinal: str = ""

    @field_validator("title", "author", "series", "description", "season", "ordinal", mode="before")
    @classmethod
    def canonical_text(cls, value):
        return normalize_text(value) if isinstance(value, str) else value

    @field_validator("contributors", mode="before")
    @classmethod
    def canonical_contributors(cls, value):
        if isinstance(value, (list, tuple)):
            return tuple(normalize_text(item) if isinstance(item, str) else item for item in value)
        return value

    @field_validator("chapters")
    @classmethod
    def unique_chapters(cls, chapters: tuple[Chapter, ...]) -> tuple[Chapter, ...]:
        if len({chapter.id for chapter in chapters}) != len(chapters):
            raise ValueError("Book needs unique, ordered chapters")
        return chapters

    @property
    def source_key(self) -> str:
        return fingerprint((self.id, [c.source_key for c in self.chapters]))

    @property
    def series_label(self) -> str:
        if not self.series:
            return ""
        season = self.season.strip()
        if season and not season.casefold().startswith("season "):
            season = "Season " + season
        return " - ".join(value for value in (self.series, season) if value)


class LibraryEntry(DomainValue):
    id: StableID
    title: Title
    author: str = ""
    series: str = ""
    season: str = ""
    ordinal: str = ""

    @field_validator("title", "author", "series", "season", "ordinal", mode="before")
    @classmethod
    def canonical_text(cls, value):
        return normalize_text(value) if isinstance(value, str) else value


class AudioEvidence(DomainValue):
    frames: PositiveInt
    normalization: NonEmptyText


class Asset(DomainValue):
    sha256: Checksum
    size: PositiveInt
    relative_path: NonEmptyText
    kind: Literal["source", "cover"]
    frames: PositiveInt | None = None
    normalization: NonEmptyText | None = None
    source_key: Checksum | None = None


class AudioSettings(DomainValue):
    bitrate_kbps: Annotated[int, Field(ge=32, le=512)] = 192
    threads: Annotated[int, Field(ge=1, le=8)] = 1
