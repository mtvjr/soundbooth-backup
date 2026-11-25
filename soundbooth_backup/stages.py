"""Facts shared by scheduling, task counts, and progress presentation."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from .models import Book

Lane = Literal["network", "verify", "build"]
JobState = Literal["pending", "running", "done", "failed", "blocked", "cancelled"]
ProgressStatus = Literal[
    "queued", "running", "published", "reused", "failed", "cancelled", "downloaded", "unfinished"
]
RunStatus = Literal["Active", "Resumable", "Published", "Abandoned"]
Icon = Literal["save", "check", "audio", "download", "metadata", "cleanup"]


class Kind(StrEnum):
    CLEAR_CACHE = "clear_cache"
    FETCH = "fetch"
    DOWNLOAD = "download"
    VERIFY = "verify"
    COVER_DOWNLOAD = "cover_download"
    COVER_VERIFY = "cover_verify"
    BUILD = "build"
    VALIDATE = "validate"
    CHECK_EXISTING = "check_existing"
    PUBLISH = "publish"
    CLEANUP = "cleanup"


@dataclass(frozen=True)
class Stage:
    lane: Lane | None
    label: str
    icon: Icon
    display_priority: int
    scope: Literal["book", "chapter", "cover", "optional"]
    scheduling_priority: int = 1


STAGES: dict[Kind, Stage] = {
    Kind.CLEAR_CACHE: Stage(None, "Clearing cache", "cleanup", -1, "optional", scheduling_priority=0),
    Kind.FETCH: Stage("network", "Metadata", "metadata", 5, "book"),
    Kind.DOWNLOAD: Stage("network", "Downloading", "download", 3, "chapter"),
    Kind.VERIFY: Stage("verify", "Verifying", "check", 4, "chapter"),
    Kind.COVER_DOWNLOAD: Stage("network", "Downloading", "download", 3, "cover"),
    Kind.COVER_VERIFY: Stage("verify", "Verifying", "check", 4, "cover"),
    Kind.BUILD: Stage("build", "Encoding", "audio", 2, "book"),
    Kind.VALIDATE: Stage("verify", "Checking", "check", 1, "book", scheduling_priority=0),
    Kind.CHECK_EXISTING: Stage("verify", "Checking", "check", 1, "optional"),
    Kind.PUBLISH: Stage(None, "Saving", "save", 0, "book", scheduling_priority=0),
    Kind.CLEANUP: Stage(None, "Cleaning up", "cleanup", 0, "book", scheduling_priority=0),
}


def task_count(book: Book, present: set[Kind]) -> int:
    counts = {"book": 1, "chapter": len(book.chapters), "cover": int(book.cover_required)}
    return sum(
        1 if kind in present else 0 for kind, spec in STAGES.items() if spec.scope == "optional"
    ) + sum(counts[spec.scope] for spec in STAGES.values() if spec.scope != "optional")
