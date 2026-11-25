"""Validated immutable boundary values, independent of HTTP, SQL and CLI."""

from __future__ import annotations
from dataclasses import asdict, dataclass
import hashlib
import json
import math
import re
from typing import Any


def identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise ValueError("Invalid stable identifier")
    return value


def fingerprint(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


@dataclass(frozen=True)
class Chapter:
    id: str
    title: str
    duration_seconds: float
    revision: str | None = None

    def __post_init__(self):
        identifier(self.id)
        if not isinstance(self.title, str) or not self.title.strip():
            raise ValueError("Chapter title is required")
        if (
            type(self.duration_seconds) not in (int, float)
            or not math.isfinite(self.duration_seconds)
            or self.duration_seconds <= 0
        ):
            raise ValueError("Chapter duration must be positive and finite")
        if self.revision is not None and not isinstance(self.revision, str):
            raise ValueError("Chapter revision must be text when supplied")

    @property
    def source_key(self) -> str:
        return fingerprint((self.id, self.duration_seconds, self.revision))

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Book:
    id: str
    title: str
    chapters: tuple[Chapter, ...]
    author: str = ""
    series: str = ""
    contributors: tuple[str, ...] = ()
    description: str = ""
    cover_required: bool = False
    season: str = ""
    ordinal: str = ""

    def __post_init__(self):
        identifier(self.id)
        if not isinstance(self.title, str) or not self.title.strip():
            raise ValueError("Book title is required")
        if (
            not isinstance(self.chapters, tuple)
            or not self.chapters
            or any(not isinstance(c, Chapter) for c in self.chapters)
            or len({c.id for c in self.chapters}) != len(self.chapters)
        ):
            raise ValueError("Book needs unique, ordered chapters")
        if not isinstance(self.contributors, tuple) or type(self.cover_required) is not bool:
            raise ValueError("Invalid contributor list or artwork policy")
        if any(
            not isinstance(v, str)
            for v in (
                self.author,
                self.series,
                self.season,
                self.ordinal,
                self.description,
                *self.contributors,
            )
        ):
            raise ValueError("Descriptive book fields must be text")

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

    def to_dict(self) -> dict:
        value = asdict(self)
        value["chapters"] = [c.to_dict() for c in self.chapters]
        value["contributors"] = list(self.contributors)
        # Keep older frozen snapshots byte-for-byte comparable when these fields are absent.
        for key in ("season", "ordinal"):
            if not value[key]:
                del value[key]
        return value

    @classmethod
    def from_dict(cls, value: dict) -> Book:
        if (
            not isinstance(value, dict)
            or not isinstance(value.get("chapters"), (list, tuple))
            or not isinstance(value.get("contributors", ()), (list, tuple))
        ):
            raise ValueError("Invalid saved book structure")
        return cls(
            id=value["id"],
            title=value["title"],
            chapters=tuple(Chapter(**c) for c in value["chapters"]),
            author=value.get("author", ""),
            series=value.get("series", ""),
            contributors=tuple(value.get("contributors", ())),
            description=value.get("description", ""),
            cover_required=value.get("cover_required", False),
            season=value.get("season", ""),
            ordinal=value.get("ordinal", ""),
        )


@dataclass(frozen=True)
class LibraryEntry:
    id: str
    title: str
    author: str = ""
    series: str = ""
    season: str = ""
    ordinal: str = ""

    def __post_init__(self):
        identifier(self.id)
        if not isinstance(self.title, str) or not self.title.strip():
            raise ValueError("Library title is required")
        if any(not isinstance(v, str) for v in (self.author, self.series, self.season, self.ordinal)):
            raise ValueError("Library descriptive fields must be text")

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class AudioEvidence:
    frames: int
    normalization: str

    def __post_init__(self):
        if (
            type(self.frames) is not int
            or self.frames <= 0
            or not isinstance(self.normalization, str)
            or not self.normalization
        ):
            raise ValueError("Audio evidence requires frames and normalization identity")

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Asset:
    sha256: str
    size: int
    relative_path: str
    kind: str
    frames: int | None = None
    normalization: str | None = None
    source_key: str | None = None

    def __post_init__(self):
        if (
            not isinstance(self.sha256, str)
            or not re.fullmatch(r"[a-f0-9]{64}", self.sha256)
            or type(self.size) is not int
            or self.size <= 0
        ):
            raise ValueError("Invalid asset checksum/size")
        if self.kind not in ("source", "cover"):
            raise ValueError("Invalid asset kind")
        if not isinstance(self.relative_path, str) or not self.relative_path:
            raise ValueError("Asset path is required")
        if self.frames is not None and (type(self.frames) is not int or self.frames <= 0):
            raise ValueError("Invalid asset audio frames")
        if self.normalization is not None and (
            not isinstance(self.normalization, str) or not self.normalization
        ):
            raise ValueError("Invalid asset normalization identity")
        if self.source_key is not None and (
            not isinstance(self.source_key, str) or not re.fullmatch(r"[a-f0-9]{64}", self.source_key)
        ):
            raise ValueError("Invalid asset source association")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict) -> Asset:
        return cls(**value)


@dataclass(frozen=True)
class AudioSettings:
    bitrate_kbps: int = 192
    threads: int = 1

    def __post_init__(self):
        if (
            type(self.bitrate_kbps) is not int
            or type(self.threads) is not int
            or not 32 <= self.bitrate_kbps <= 512
            or not 1 <= self.threads <= 8
        ):
            raise ValueError("AAC bitrate must be 32–512 kbps; audio threads must be 1–8")

    def to_dict(self) -> dict:
        return asdict(self)
