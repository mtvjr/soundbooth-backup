"""Episode-specific store metadata; no title matching or script execution."""

from dataclasses import dataclass
import re
from typing import Literal
from urllib.parse import unquote, urlsplit

from .errors import ProviderSchemaChanged, UnavailableContent
from .models import Book, normalize_text
from .flight import FlightText, decode_flight
from .network import validate_url

SynopsisState = Literal["found", "absent", "unavailable"]


@dataclass(frozen=True)
class Synopsis:
    state: SynopsisState
    text: str = ""
    warnings: tuple[str, ...] = ()


def store_url(value: object) -> str:
    if not isinstance(value, str):
        raise UnavailableContent("Invalid store location")
    validate_url(value)
    target = urlsplit(value)
    parts = unquote(target.path).strip("/").split("/")
    if (
        target.hostname != "soundbooth.app"
        or target.query
        or len(parts) < 2
        or parts[0] in {"player", "api", "login", "signin"}
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise UnavailableContent("Invalid store location")
    return value


def parse_synopsis(html: str, book_id: str, url: str) -> str:
    records = decode_flight(html)
    slug = unquote(urlsplit(store_url(url)).path.rstrip("/").rsplit("/", 1)[-1])

    def resolve(value, seen=frozenset()):
        if isinstance(value, FlightText):
            return str(value)
        if isinstance(value, str) and value.startswith("$$"):
            return value[1:]
        if isinstance(value, str) and re.fullmatch(r"\$[0-9a-f]+", value):
            key = value[1:]
            if key in seen or key not in records:
                raise ProviderSchemaChanged("Unresolved store reference")
            return resolve(records[key], seen | {key})
        if isinstance(value, str) and re.fullmatch(r"\$(?:L|@)[0-9a-f]+", value):
            raise ProviderSchemaChanged("Unsupported store reference")
        return value

    found = []

    def walk(value):
        if isinstance(value, dict):
            if "groupItems" in value:
                items = resolve(value["groupItems"])
                if not isinstance(items, list):
                    raise ProviderSchemaChanged("Invalid store items")
                for raw in items:
                    item = resolve(raw)
                    if not isinstance(item, dict):
                        raise ProviderSchemaChanged("Invalid store item")
                    if resolve(item.get("_id")) != book_id:
                        continue
                    if resolve(item.get("slug")) != slug:
                        raise ProviderSchemaChanged("Store episode location mismatch")
                    text = resolve(item.get("description"))
                    if text is None:
                        text = ""
                    if not isinstance(text, str):
                        raise ProviderSchemaChanged("Invalid store synopsis")
                    found.append(normalize_text(text))
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    for value in records.values():
        walk(value)
    if not found or len(set(found)) != 1:
        raise ProviderSchemaChanged("Missing or conflicting store episode")
    return found[0]


def preserve_description(book: Book, prior: Book | None) -> Book:
    """Incomplete observations cannot erase a known synopsis for this episode."""
    if (
        prior is not None
        and prior.id == book.id
        and not book.description.strip()
        and prior.description.strip()
    ):
        return book.model_copy(update={"description": prior.description})
    return book
