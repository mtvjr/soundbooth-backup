"""Shared order for the season tree and default library work."""

from collections.abc import Iterable
from decimal import Decimal, InvalidOperation

from .models import LibraryEntry


def episode_sort_key(ordinal: str) -> tuple[int, Decimal, str]:
    """Sort numbered episodes first, then specials, then missing numbers."""
    value = ordinal.strip()
    try:
        number = Decimal(value)
        if number.is_finite():
            return (0, number, "")
    except InvalidOperation:
        pass
    return (1 if value else 2, Decimal(0), value.casefold())


def ordered_library(entries: Iterable[LibraryEntry]) -> tuple[LibraryEntry, ...]:
    """Match the tree's groups and child order, retaining stable ties."""
    # Case-folded names can tie while the tree groups remain case-sensitive.
    groups: dict[tuple[str, str], list[LibraryEntry]] = {}
    for entry in sorted(
        entries,
        key=lambda entry: (entry.series.casefold(), entry.season.casefold(), episode_sort_key(entry.ordinal)),
    ):
        groups.setdefault((entry.series, entry.season), []).append(entry)
    return tuple(entry for members in groups.values() for entry in members)
