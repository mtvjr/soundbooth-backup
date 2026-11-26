"""Human-facing commands and configuration; application work lives in services."""

from __future__ import annotations
import argparse
from contextlib import contextmanager
import getpass
import json
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import threading

from .audio import AudioTools
from .filesystem import install_without_replacement
from .errors import BackupError, Cancelled, IntegrityFailure, describe_error
from .jobs import BudgetSettings
from .models import AudioSettings, LibraryEntry, fingerprint
from .network import NetworkClient, NetworkSettings
from .provider import SoundboothProvider
from .service import BackupService, Options, rebuild, verify_completed_audiobook
from .storage import Store
from .bundles import export_bundle
from .locations import manifest_path as _manifest, manifest_ownership as _source_lock


def selection_indices(text: str, count: int) -> list[int]:
    if text.strip().lower() == "all":
        return list(range(count))
    values: set[int] = set()
    for field in text.split(","):
        match = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+)\s*)?", field)
        if not match:
            raise ValueError("Use numbers/ranges such as 1,3-5, or all")
        first, last = int(match[1]), int(match[2] or match[1])
        if not 1 <= first <= last <= count:
            raise ValueError(f"Selection must be within 1–{count} in ascending ranges")
        values.update(range(first - 1, last))
    return sorted(values)


def display_library(entries: list[LibraryEntry]):
    for number, entry in enumerate(entries, 1):
        details = " / ".join(
            x for x in (entry.series, entry.season, f"Episode {entry.ordinal}" if entry.ordinal else "") if x
        )
        print(f"{number:3}. {entry.title}" + (f" — {details}" if details else "") + f" [{entry.id}]")
    print("Library completeness: unknown (undocumented player format).")


def save_catalog(path: Path, entries: list[LibraryEntry]):
    payload = {
        "schema": 1,
        "provider": "soundbooth",
        "completeness": "unknown",
        "entries": [e.model_dump(mode="json") for e in entries],
    }
    payload["fingerprint"] = fingerprint(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".catalog-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # Catalog export never overwrites an existing pinned selection.
        if path.exists():
            raise FileExistsError(path)
        install_without_replacement(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def load_catalog(path: Path) -> list[LibraryEntry]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not isinstance(value.get("entries"), list):
            raise ValueError
        digest = value.pop("fingerprint", None)
        if value.get("schema") != 1 or value.get("provider") != "soundbooth" or digest != fingerprint(value):
            raise ValueError
        entries = [LibraryEntry(**e) for e in value["entries"]]
    except (ValueError, TypeError, KeyError):
        raise IntegrityFailure("Catalog format, version, provider, or integrity is invalid") from None
    if not entries or len({e.id for e in entries}) != len(entries):
        raise IntegrityFailure("Catalog contains no entries or duplicate book identities")
    return entries


@contextmanager
def _interruptible_prompt():
    """Prompts precede worker admission and can stop immediately on Ctrl-C."""
    previous = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def _token(clipboard: bool) -> str:
    value: str | None
    if clipboard:
        try:
            from PySide6.QtGui import QGuiApplication
        except ImportError as exc:
            raise ValueError(
                "Clipboard access requires the gui extra; alternatively set SOUNDBOOTH_SESSION_TOKEN"
            ) from exc
        application = QGuiApplication.instance() or QGuiApplication([])
        if not isinstance(application, QGuiApplication):
            raise ValueError("Clipboard access requires a graphical application")
        value = application.clipboard().text().strip()
    else:
        value = os.environ.get("SOUNDBOOTH_SESSION_TOKEN")
        if not value:
            with _interruptible_prompt():
                value = getpass.getpass("Soundbooth session token (hidden): ")
    if not value or any(c in value for c in "\r\n;"):
        raise ValueError("Supply only the session-token value, without other cookies")
    return value


@contextmanager
def cancellation():
    event = threading.Event()
    previous = signal.getsignal(signal.SIGINT)

    def stop(signum, frame):
        event.set()

    signal.signal(signal.SIGINT, stop)
    try:
        yield event
    finally:
        signal.signal(signal.SIGINT, previous)


def parser() -> argparse.ArgumentParser:
    main = argparse.ArgumentParser(
        description="Verified Soundbooth M4B backups with metadata, artwork, and automatic cache cleanup."
    )
    commands = main.add_subparsers(dest="command", required=True)

    def root(command):
        command.add_argument(
            "--root", type=Path, default=Path("soundbooth-backups"), help="Managed backup root"
        )

    def network(command):
        command.add_argument(
            "--clipboard", action="store_true", help="Read session token from clipboard (requires gui extra)"
        )
        command.add_argument("--request-interval", type=float, default=2.0)
        command.add_argument("--mib-per-second", type=float, default=2.0)
        command.add_argument("--retries", type=int, default=3)

    def audio(command):
        command.add_argument("--ffmpeg", default="ffmpeg")
        command.add_argument("--ffprobe", default="ffprobe")
        command.add_argument("--bitrate", type=int, default=192, help="Target AAC kbps")

    def budget(command):
        command.add_argument("--safety-mib", type=int, default=1024)
        command.add_argument("--max-asset-mib", type=int, default=2048)
        command.add_argument("--backlog-mib", type=int, default=512)
        command.add_argument("--backlog-count", type=int, default=4)

    gui = commands.add_parser("gui", help="Open the optional native Qt desktop interface")
    gui.add_argument("--root", type=Path, default=None, help="Override the saved GUI download folder")
    gui.add_argument("--ffmpeg", default="ffmpeg")
    gui.add_argument("--ffprobe", default="ffprobe")
    library = commands.add_parser("library", help="List owned titles and optionally save a pinned catalog")
    network(library)
    library.add_argument("--save", type=Path, help="Save catalog without credentials (must not exist)")
    backup = commands.add_parser("backup", help="Select titles and create verified backups")
    root(backup)
    network(backup)
    audio(backup)
    budget(backup)
    source = backup.add_mutually_exclusive_group()
    source.add_argument("--book", action="append", help="Stable book ID; repeat to select several")
    source.add_argument("--catalog", type=Path, help="Pinned catalog from library --save")
    choose = backup.add_mutually_exclusive_group()
    choose.add_argument("--select", help="Numbers/ranges in displayed or pinned catalog, e.g. 1,3-5")
    choose.add_argument("--all", action="store_true", help="Explicitly select every listed title")
    backup.add_argument("--refresh-sources", action="store_true")
    backup.add_argument("--no-cover", action="store_true")
    resume = commands.add_parser("resume", help="Resume a saved run with its frozen choices/settings")
    root(resume)
    network(resume)
    audio(resume)
    resume.add_argument("--run", required=True)
    verify = commands.add_parser("verify", help="Offline checksum, metadata, and full M4B decoding")
    verify.add_argument("path", type=Path)
    audio(verify)
    build = commands.add_parser("build", help="Offline rebuild/import of a bundle or managed generation")
    root(build)
    audio(build)
    budget(build)
    build.add_argument("--from-export", "--from", dest="source", type=Path, required=True)
    export = commands.add_parser("export", help="Create a self-contained portable backup")
    root(export)
    export.add_argument("--book", required=True)
    export.add_argument("--generation", default="current")
    export.add_argument("--to", type=Path, required=True)
    for name, help_text in [
        ("status", "List runs and resumable failures"),
        ("abandon", "Release a resumable run’s pins"),
        ("cleanup", "Preview or explicitly apply retention cleanup"),
        ("reset-recovery", "Release cleanup protection by discarding unfinished work"),
    ]:
        command = commands.add_parser(name, help=help_text)
        root(command)
        if name == "abandon":
            command.add_argument("--run", required=True)
        if name == "reset-recovery":
            command.add_argument("--discard-unfinished", action="store_true", required=True)
        if name == "cleanup":
            mode = command.add_mutually_exclusive_group()
            mode.add_argument("--dry-run", action="store_true", help="Default: preview only")
            mode.add_argument("--apply", action="store_true", help="Apply the displayed retention policy")
    return main


def _options(args) -> Options:
    return Options(
        audio=AudioSettings(bitrate_kbps=args.bitrate),
        budget=BudgetSettings(
            safety_bytes=args.safety_mib * 1024**2,
            max_asset_bytes=args.max_asset_mib * 1024**2,
            backlog_bytes=args.backlog_mib * 1024**2,
            backlog_count=args.backlog_count,
        ),
        refresh_sources=getattr(args, "refresh_sources", False),
        no_cover=getattr(args, "no_cover", False),
    )


def _run(args, cancel: threading.Event) -> int:
    if args.command == "gui":
        try:
            from .gui import launch
        except ModuleNotFoundError as qt_error:
            if qt_error.name and qt_error.name.startswith("PySide6"):
                raise BackupError(
                    "The optional Qt dependency is missing. Run: "
                    "uv run --locked --extra gui soundbooth-backup gui"
                ) from None
            raise
        return launch(args.root, args.ffmpeg, args.ffprobe, cancel)
    if args.command == "resume":
        with Store(args.root).lock(exclusive=False) as inspection:
            saved = inspection.load_run(args.run)
        if saved["settings"].get("mode") == "offline":
            source = Path(saved["settings"]["source_manifest"])
            destination = Store(args.root)
            options = Options.from_dict(saved["settings"]["options"])
            if saved["status"] not in ("Active", "Resumable"):
                raise ValueError("Only resumable runs may be resumed")
            with destination.lock():
                captured = destination.completed_generation(args.run, saved["books"][0]["id"])
                if captured:
                    rebuild(
                        destination,
                        source,
                        AudioTools(args.ffmpeg, args.ffprobe, options.audio, cancel),
                        options,
                        resume_id=args.run,
                    )
                    return 0
            with _source_lock(source, destination.root), destination.lock():
                rebuild(
                    destination,
                    source,
                    AudioTools(args.ffmpeg, args.ffprobe, options.audio, cancel),
                    options,
                    resume_id=args.run,
                )
            return 0
    if args.command in ("library", "backup", "resume"):
        settings = NetworkSettings(
            interval=args.request_interval,
            mib_per_second=args.mib_per_second,
            retries=args.retries,
            max_asset_bytes=getattr(args, "max_asset_mib", 2048) * 1024**2,
        )
        with NetworkClient(_token(args.clipboard), settings, cancel=cancel) as client:
            provider = SoundboothProvider(client)
            if args.command == "library":
                entries = provider.library()
                display_library(entries)
                if args.save:
                    save_catalog(args.save, entries)
                    print(f"Pinned catalog saved to {args.save}")
                return 0
            audio_tools = AudioTools(
                args.ffmpeg, args.ffprobe, AudioSettings(bitrate_kbps=args.bitrate), cancel
            )
            store = Store(args.root)
            with store.lock():
                for warning in store.warnings:
                    print(f"Notice: {warning}", file=sys.stderr)
                if args.command == "resume":
                    saved = store.load_run(args.run)
                    entries = [LibraryEntry(**e) for e in saved["settings"]["entries"]]
                    options = Options.from_dict(saved["settings"]["options"])
                    # Capture policy is frozen; transport retry/rate settings can be made more conservative.
                    client.settings = NetworkSettings(
                        interval=args.request_interval,
                        mib_per_second=args.mib_per_second,
                        retries=args.retries,
                        max_asset_bytes=options.budget.max_asset_bytes,
                    )
                else:
                    options = _options(args)
                    if args.book:
                        if args.select or args.all:
                            raise ValueError("--book cannot be combined with numbered selection or --all")
                        entries = [LibraryEntry(id=value, title=value) for value in args.book]
                    else:
                        entries = load_catalog(args.catalog) if args.catalog else provider.library()
                        display_library(entries)
                        choice = "all" if args.all else args.select
                        if choice is None:
                            if not sys.stdin.isatty():
                                raise ValueError("Noninteractive backup requires --select, --all, or --book")
                            with _interruptible_prompt():
                                choice = input(
                                    "Back up which titles? [1,3-5 / all / Enter to cancel]: "
                                ).strip()
                            if not choice:
                                print("Cancelled before backup; no audio downloaded.")
                                return 0
                        entries = [entries[i] for i in selection_indices(choice, len(entries))]
                report = BackupService(store, provider, audio_tools, options, cancel).run(
                    entries, args.run if args.command == "resume" else None
                )
                for book, error in report.failures.items():
                    print(f"{book}: {error}", file=sys.stderr)
                print(
                    f"Run {report.run_id}: {len(report.outputs)} published, {len(report.failures)} incomplete"
                )
                if report.failures:
                    print(f'Resume with: soundbooth-backup resume --root "{args.root}" --run {report.run_id}')
                return 130 if report.cancelled else 1 if report.failures else 0
    if args.command == "verify":
        path = _manifest(args.path)
        with _source_lock(path):
            manifest = verify_completed_audiobook(
                path, AudioTools(args.ffmpeg, args.ffprobe, cancel=cancel), cancel=cancel
            )
        print(f"Verified: {manifest.book.title}")
        return 0
    if args.command == "build":
        path = _manifest(args.source)
        store = Store(args.root)
        # Avoid cross-root lock inversion by acquiring source read ownership first.
        with _source_lock(path, store.root), store.lock():
            rebuild(
                store,
                path,
                AudioTools(args.ffmpeg, args.ffprobe, _options(args).audio, cancel),
                _options(args),
            )
        return 0
    store = Store(args.root)
    with store.lock(exclusive=args.command in ("abandon", "cleanup", "reset-recovery")):
        if args.command == "status":
            for run in store.list_runs():
                stats = store.run_statistics(run["id"])
                print(
                    f"{run['id']}  {run['status']}  {len(run['books'])} frozen book(s)"
                    f"  age={stats['age_seconds'] / 3600:.1f}h"
                    f"  pinned={stats['pinned_bytes'] / 1024**2:.1f} MiB"
                )
        elif args.command == "abandon":
            store.abandon(args.run)
            print("Run abandoned; published generations unchanged.")
        elif args.command == "reset-recovery":
            store.reset_recovery()
            print("Unfinished recovery discarded; cleanup protection released.")
        elif args.command == "cleanup":
            print(json.dumps(store.cleanup(apply=args.apply), indent=2))
        elif args.command == "export":
            path = (
                store.current(args.book)
                if args.generation == "current"
                else store.generation(args.book, args.generation)
            )
            if path is None:
                raise ValueError("No current generation for that book")
            result = export_bundle(path, args.to)
            print(f"Portable backup: {result}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        with cancellation() as cancel:
            return _run(args, cancel)
    except Cancelled:
        print("Cancelled; completed backups remain available.", file=sys.stderr)
        return 130
    except (BackupError, ValueError, KeyError, OSError) as error:
        print(f"Error: {describe_error(error)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Cancelled; completed backups remain available.", file=sys.stderr)
        return 130
