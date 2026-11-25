"""Validated serialized records used at the filesystem boundary."""

from typing import Any, Literal, NotRequired, TypedDict


class AudioRecord(TypedDict):
    path: str
    sha256: str
    size: int


class Manifest(TypedDict):
    schema: Literal[1]
    representation: Literal["managed", "portable"]
    book: dict[str, Any]
    sources: list[dict[str, Any]]
    cover: dict[str, Any] | None
    audio: AudioRecord
    settings: dict[str, Any]
    normalization: str
    generation_id: str
    run_id: str
    previous_generation: str | None
    build_fingerprint: str
    tools: NotRequired[dict[str, str]]
