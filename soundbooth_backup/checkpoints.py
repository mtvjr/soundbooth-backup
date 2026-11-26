"""Typed durable checkpoints. Execution and replay belong to Store."""

from typing import Annotated
from pydantic import Field
from .models import Checksum, DomainValue, NonEmptyText, PositiveInt, StableID


class FileEvidence(DomainValue):
    sha256: Checksum
    size: Annotated[int, Field(ge=0)]


class Candidate(FileEvidence):
    size: PositiveInt
    path: NonEmptyText
    build_fingerprint: Checksum | None = None


class DownloadRecord(FileEvidence):
    size: PositiveInt
    filename: NonEmptyText
    generation_id: StableID


class DeletionIntent(DomainValue):
    book_id: StableID
    generations: Annotated[tuple[StableID, ...], Field(strict=False)]
    publications: Annotated[tuple[StableID, ...], Field(strict=False)]
    runs: Annotated[tuple[StableID, ...], Field(strict=False)]
    assets: Annotated[tuple[Checksum, ...], Field(strict=False)]
    current_sha256: Checksum | None
    download: DownloadRecord | None
    visible: FileEvidence | None
    preserve_run: StableID | None = None


class SplitIntent(DomainValue):
    run: StableID
    selected: Annotated[tuple[StableID, ...], Field(min_length=1, strict=False)]
    children: Annotated[tuple[StableID, StableID], Field(strict=False)]
