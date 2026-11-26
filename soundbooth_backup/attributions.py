"""Read-only presentation of producer inventories and separate upstream documents."""

from __future__ import annotations

import hashlib
from importlib.resources import files
from importlib.resources.abc import Traversable
import json
from pathlib import PurePosixPath
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator

from .models import Checksum, DomainValue, NonEmptyText


def document_path(value: str) -> str:
    path = PurePosixPath(value)
    if path.is_absolute() or "\\" in value or any(part in ("", ".", "..") for part in value.split("/")):
        raise ValueError("Attribution documents must use relative resource paths")
    return value


def web_link(value: str) -> str:
    if value:
        url = urlsplit(value)
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise ValueError("Attribution links must use public HTTPS URLs")
    return value


def reported(value: str) -> str:
    """Hide the producer's missing-value sentinel only in the presentation."""
    return "" if value == "UNKNOWN" else value


def component_id(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


class AttributionText(DomainValue):
    path: NonEmptyText
    sha256: Checksum
    source_url: str = ""

    _path = field_validator("path")(document_path)
    _source = field_validator("source_url")(web_link)


class Attribution(DomainValue):
    """A display value, never serialized over the producer's inventory."""

    id: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]*$")]
    name: NonEmptyText
    version: NonEmptyText
    license_expression: NonEmptyText
    author: str = ""
    project_url: str = ""
    source_url: str = ""
    license_text: str = ""
    notice_text: str = ""
    texts: Annotated[tuple[AttributionText, ...], Field(strict=False)] = ()

    _links = field_validator("project_url", "source_url")(web_link)


class DocumentSource(DomainValue):
    version: NonEmptyText
    source_url: str
    texts: Annotated[tuple[AttributionText, ...], Field(strict=False)]

    _source = field_validator("source_url")(web_link)


class AttributionManifest(DomainValue):
    """Integrity index and supplemental documents, separate from raw inventories."""

    format_version: Literal[1] = 1
    inventory: AttributionText
    documents: dict[str, DocumentSource] = Field(default_factory=dict)
    supplemental: Annotated[tuple[Attribution, ...], Field(strict=False)] = ()


class AttributionLibrary:
    """Read the producer's bytes without modifying its records or metadata."""

    def __init__(self, root: Traversable | None = None):
        self.root = root if root is not None else files("soundbooth_backup").joinpath("third_party")
        self.manifest = AttributionManifest.model_validate_json(
            self.root.joinpath("manifest.json").read_bytes()
        )
        self.inventory_bytes = self._bytes(self.manifest.inventory)
        rows = json.loads(self.inventory_bytes)
        if not isinstance(rows, list):
            raise ValueError("Invalid producer attribution inventory")
        components = []
        for row in rows:
            if not isinstance(row, dict) or not all(
                isinstance(row.get(key), str) for key in ("Name", "Version", "License")
            ):
                raise ValueError("Invalid producer attribution record")
            identity = component_id(row["Name"])
            documents = self.manifest.documents.get(identity)
            if documents and documents.version != row["Version"]:
                raise ValueError("Supplemental documents do not match the inventoried component version")
            project = reported(row.get("URL", ""))
            try:
                web_link(project)
            except ValueError:
                project = ""  # Do not activate unsafe URLs; the inventory itself stays untouched.
            components.append(
                Attribution(
                    id=identity,
                    name=row["Name"],
                    version=row["Version"],
                    license_expression=reported(row["License"]) or "Not specified",
                    author=reported(row.get("Author", "")),
                    project_url=project,
                    source_url=documents.source_url if documents else "",
                    license_text=reported(row.get("LicenseText", "")),
                    notice_text=reported(row.get("NoticeText", "")),
                    texts=documents.texts if documents else (),
                )
            )
        components.extend(self.manifest.supplemental)
        if not components or len({component.id for component in components}) != len(components):
            raise ValueError("Attribution component identities must be nonempty and unique")
        self.components = tuple(sorted(components, key=lambda item: item.name.casefold()))

    def _bytes(self, document: AttributionText) -> bytes:
        data = self.root.joinpath(*PurePosixPath(document.path).parts).read_bytes()
        if hashlib.sha256(data).hexdigest() != document.sha256:
            raise ValueError("Attribution document checksum mismatch")
        return data

    def text(self, document: AttributionText) -> str:
        return self._bytes(document).decode("utf-8")

    def component_text(self, component: Attribution) -> str:
        sections = [text for text in (component.license_text, component.notice_text) if text]
        sections.extend(self.text(document) for document in component.texts)
        return "\n\n".join(sections) if sections else "No license text supplied."

    def notices(self) -> str:
        """Produce a separate human-readable view; never rewrite the inventory."""
        sections = ["THIRD-PARTY NOTICES"]
        for component in self.components:
            lines = [f"{component.name} — {component.version}", f"License: {component.license_expression}"]
            for label, value in (
                ("Author", component.author),
                ("Project", component.project_url),
                ("Source", component.source_url),
            ):
                if value:
                    lines.append(f"{label}: {value}")
            sections.append("\n".join(lines) + "\n\n" + self.component_text(component))
        return "\n\n".join(sections) + "\n"

    def validate(self) -> None:
        for component in self.components:
            for document in component.texts:
                self.text(document)
        expected = self.root.joinpath("THIRD_PARTY_NOTICES.txt").read_text(encoding="utf-8")
        if expected != self.notices():
            raise ValueError("Combined third-party notices are out of date")
