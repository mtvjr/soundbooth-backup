"""Generate the current platform's locked GUI-runtime notices, without scanning user data.

Run: uv run --locked --extra gui --group attributions tools/collect_attributions.py
"""

from __future__ import annotations

import argparse
import hashlib
from importlib import metadata
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib

from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from soundbooth_backup.attributions import (
    Attribution,
    AttributionManifest,
    AttributionLibrary,
    AttributionText,
    DocumentSource,
    document_path,
)

PROJECT = Path(__file__).resolve().parents[1]
OUTPUT = PROJECT / "soundbooth_backup" / "third_party"


def runtime_distributions(project: dict) -> dict[str, metadata.Distribution]:
    """Follow runtime requirements and extras; exclude unrelated developer tools."""
    environment: dict[str, str] = {
        key: value for key, value in default_environment().items() if isinstance(value, str)
    }
    selected: dict[str, metadata.Distribution] = {}
    visited: set[tuple[str, frozenset[str]]] = set()
    pending = [
        (value, frozenset({""}))
        for value in project["dependencies"] + project["optional-dependencies"]["gui"]
    ]
    while pending:
        value, parent_extras = pending.pop()
        requirement = Requirement(value)
        if requirement.marker and not any(
            requirement.marker.evaluate({**environment, "extra": extra}) for extra in parent_extras
        ):
            continue
        name = canonicalize_name(requirement.name)
        extras = frozenset({"", *requirement.extras})
        if (name, extras) in visited:
            continue
        visited.add((name, extras))
        distribution = metadata.distribution(name)
        if not requirement.specifier.contains(distribution.version):
            raise ValueError(f"Installed {name} does not satisfy its runtime requirement")
        selected[name] = distribution
        pending.extend((dependency, extras) for dependency in distribution.requires or [])
    return selected


def generate(destination: Path) -> AttributionManifest:
    configuration = tomllib.loads((PROJECT / "pyproject.toml").read_text())
    selected = runtime_distributions(configuration["project"])
    lock_bytes = (PROJECT / "uv.lock").read_bytes()
    lock = tomllib.loads(lock_bytes.decode())
    versions: dict[str, set[str]] = {}
    for package in lock["package"]:
        versions.setdefault(canonicalize_name(package["name"]), set()).add(package["version"])
    for name, distribution in selected.items():
        if distribution.version not in versions.get(name, set()):
            raise ValueError(f"Installed {name} is not the locked version; sync the environment first")
    command = [
        sys.executable,
        "-m",
        "piplicenses",
        "--python",
        sys.executable,
        "--format=json",
        "--with-urls",
        "--with-authors",
        "--with-license-file",
        "--with-notice-file",
        "--no-license-path",
    ]
    command.extend(["--packages", *(distribution.metadata["Name"] for distribution in selected.values())])
    # Save exactly what the producer emitted. No field substitutions, normalization,
    # supplemental entries, review instructions, or post-generation filtering.
    inventory_bytes = subprocess.run(command, check=True, capture_output=True).stdout
    rows = json.loads(inventory_bytes)
    by_name: dict[str, dict] = {canonicalize_name(row["Name"]): row for row in rows}
    if set(by_name) != set(selected) or len(rows) != len(selected):
        raise ValueError("Producer inventory does not match the selected runtime dependencies")
    for name, distribution in selected.items():
        if by_name[name]["Version"] != distribution.version:
            raise ValueError(f"Producer inventory version mismatch for {name}")
    sources = json.loads((PROJECT / "tools/attributions/sources.json").read_text())
    destination.mkdir(parents=True, exist_ok=True)

    def add_text(path: str, data: bytes, source: str = "") -> AttributionText:
        document = AttributionText(path=path, sha256=hashlib.sha256(data).hexdigest(), source_url=source)
        target = destination / document.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return document

    def source_texts(record):
        documents = []
        for item in record["texts"]:
            path = document_path(item["path"])
            data = (OUTPUT / path).read_bytes()
            if hashlib.sha256(data).hexdigest() != item["sha256"]:
                raise ValueError("Supplemental upstream document has changed")
            documents.append(add_text(path, data, item["source_url"]))
        return tuple(documents)

    inventory = add_text("python-licenses.json", inventory_bytes)
    documents = {}
    for name, distribution in selected.items():
        if name not in sources:
            continue
        source = sources[name]
        if source["version"] != distribution.version:
            raise ValueError(f"Supplemental documents do not match {name}'s locked version")
        documents[name] = DocumentSource(
            version=source["version"], source_url=source["source_url"], texts=source_texts(source)
        )
    from PySide6.QtCore import qVersion

    qt = sources["qt"]
    if qt["version"] != qVersion():
        raise ValueError("Supplemental Qt documents do not match the installed Qt runtime")
    supplemental = Attribution(
        id="qt",
        name=qt["name"],
        version=qt["version"],
        license_expression=qt["license_expression"],
        project_url=qt["project_url"],
        source_url=qt["source_url"],
        texts=source_texts(qt),
    )
    manifest = AttributionManifest(inventory=inventory, documents=documents, supplemental=(supplemental,))
    (destination / "manifest.json").write_text(manifest.model_dump_json(indent=2) + "\n", encoding="utf-8")
    library = AttributionLibrary(destination)
    (destination / "THIRD_PARTY_NOTICES.txt").write_text(library.notices(), encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--check", action="store_true", help="Check this platform's generated inventory for changes"
    )
    action.add_argument(
        "--validate",
        action="store_true",
        help="Validate bundled documents without inspecting installed dependencies",
    )
    action.add_argument(
        "--release-check",
        action="store_true",
        help="Reject incomplete or development-only attribution bundles",
    )
    args = parser.parse_args()
    try:
        if args.validate or args.release_check:
            library = AttributionLibrary(OUTPUT)
            library.validate()
            issues = []
            if args.release_check:
                review = json.loads((PROJECT / "tools/attributions/review.json").read_text())
                if not review["artifact_reviewed"]:
                    issues.append("Release artifact inventory has not been reviewed")
                issues.extend(f"{name}: {reason}" for name, reason in review["pending"].items())
                issues.extend(
                    f"{item.name}: missing license text"
                    for item in library.components
                    if not item.license_text and not item.texts
                )
            if issues:
                print(
                    "Release attribution is incomplete:\n" + "\n".join(f"- {issue}" for issue in issues),
                    file=sys.stderr,
                )
                return 1
        else:
            with tempfile.TemporaryDirectory(prefix="soundbooth-attributions-") as directory:
                staging = Path(directory)
                generate(staging)
                generated = [file for file in staging.rglob("*") if file.is_file()]
                if args.check:
                    changed = [
                        file.relative_to(staging).as_posix()
                        for file in generated
                        if not (OUTPUT / file.relative_to(staging)).exists()
                        or file.read_bytes() != (OUTPUT / file.relative_to(staging)).read_bytes()
                    ]
                    if changed:
                        print("Attribution files need regeneration: " + ", ".join(changed), file=sys.stderr)
                        return 1
                else:
                    for file in generated:
                        target = OUTPUT / file.relative_to(staging)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(file.read_bytes())
                    print(
                        f"Collected {len(AttributionLibrary(OUTPUT).components)} components; producer inventory saved unchanged."
                    )
        return 0
    except (OSError, ValueError, metadata.PackageNotFoundError, subprocess.CalledProcessError) as error:
        print(f"Attribution collection failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
