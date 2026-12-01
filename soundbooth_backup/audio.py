"""Bounded FFmpeg adapter: exact normalized PCM, one continuous AAC encode.

No source is modified. Child processes are owned, stderr is continuously
drained, and all pipe waits check cooperative cancellation. Decoder bytes are
counted before being handed to the encoder; no PCM file or input list is built.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import re
from pathlib import Path
import queue
import signal
import subprocess
import sys
import tempfile
import threading
from typing import Iterator

from .filesystem import install_without_replacement
from .platform import child_options, open_writer_lock
from .errors import Cancelled, InvalidMedia, StorageFailure
from .models import AudioEvidence, AudioSettings, Book, fingerprint

_RATE = 48000
_FRAME_BYTES = 4
_CHUNK = 65536
_WRITER_FDS: ContextVar[tuple[int, ...]] = ContextVar("audio_writer_fds", default=())
_FILTER = (
    "aresample=48000:resampler=swr:filter_size=32:phase_shift=10:"
    "linear_interp=0:exact_rational=1,"
    "aformat=sample_fmts=s16:sample_rates=48000:channel_layouts=stereo"
)


@contextmanager
def _writer(directory: Path):
    """Retain scratch ownership in descendants, including after parent death."""
    descriptor = None
    token = None
    try:
        descriptor = open_writer_lock(directory / ".audio-writer.lock")
    except OSError as exc:
        raise StorageFailure("Audio scratch directory is busy or cannot be written") from exc
    try:
        token = _WRITER_FDS.set((descriptor,))
        yield
    finally:
        if token is not None:
            _WRITER_FDS.reset(token)
        if descriptor is not None:
            # Do not unlink this inode: recovery and descendants may share it.
            os.close(descriptor)


def _check(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled("Audio operation cancelled")


class _Child:
    """One owned child, with bounded and concurrently drained pipes."""

    def __init__(self, args: list[str], *, stdin=False, stdout=False):
        try:
            with child_options(_WRITER_FDS.get()) as options:
                self.process = subprocess.Popen(
                    args,
                    stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                    stdout=subprocess.PIPE if stdout else subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    **options,
                )
        except OSError as exc:
            raise InvalidMedia("Audio tool could not be started") from exc
        self.tail = bytearray()
        self._reader = threading.Thread(target=self._drain, daemon=True)
        self._reader.start()
        self._stopping = threading.Event()
        self._output: queue.Queue[bytes | None] = queue.Queue(maxsize=4)
        self._input: queue.Queue[tuple[bytes, threading.Event]] = queue.Queue(maxsize=1)
        self._pipe_error: OSError | None = None
        self._pumps = []
        if stdout:
            self._pumps.append(threading.Thread(target=self._read_pipe, daemon=True))
        if stdin:
            self._pumps.append(threading.Thread(target=self._write_pipe, daemon=True))
        for pump in self._pumps:
            pump.start()

    def _offer_output(self, value):
        while not self._stopping.is_set():
            try:
                self._output.put(value, timeout=0.1)
                return
            except queue.Full:
                pass

    def _read_pipe(self):
        assert self.process.stdout is not None
        try:
            while not self._stopping.is_set():
                data = self.process.stdout.read(_CHUNK)
                if not data:
                    break
                self._offer_output(data)
        except OSError as exc:
            self._pipe_error = exc
        finally:
            self._offer_output(None)

    def _write_pipe(self):
        assert self.process.stdin is not None
        while not self._stopping.is_set():
            try:
                data, done = self._input.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self.process.stdin.write(data)
                self.process.stdin.flush()
            except OSError as exc:
                self._pipe_error = exc
                return
            finally:
                done.set()

    def _drain(self):
        assert self.process.stderr is not None
        while data := self.process.stderr.read(8192):
            self.tail.extend(data)
            if len(self.tail) > 65536:
                del self.tail[:-65536]

    def wait(self, cancel: threading.Event | None, stage: str) -> None:
        while True:
            _check(cancel)
            try:
                status = self.process.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                pass
        self._reader.join()
        if status:
            # Tool stderr may include source paths/URLs or arbitrary embedded tags.
            # Keep diagnostics safe instead of copying that untrusted content.
            raise InvalidMedia(f"{stage} failed (audio tool exit {status})")

    def _signal(self, value):
        try:
            if sys.platform == "win32":
                self.process.terminate()
            else:
                os.killpg(self.process.pid, value)
        except ProcessLookupError:
            pass
        except PermissionError:
            # Some managed runtimes deny process-group signaling while allowing
            # signaling an owned direct child. FFmpeg does not spawn children.
            try:
                self.process.send_signal(value)
            except ProcessLookupError:
                pass

    def close(self):
        self._stopping.set()
        if self.process.poll() is None:
            self._signal(signal.SIGTERM)
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        for pump in self._pumps:
            pump.join(timeout=2)
        # Closing a buffered encoder pipe can flush into an already exited child.
        # Cleanup must preserve the original failure and still release every stream.
        for stream in (self.process.stdin, self.process.stdout):
            if stream:
                try:
                    stream.close()
                except OSError:
                    pass
        self._reader.join(timeout=2)
        if self.process.stderr:
            self.process.stderr.close()


@contextmanager
def _child(args: list[str], **kwargs):
    child = _Child(args, **kwargs)
    try:
        yield child
    finally:
        child.close()


def _read_chunks(child: _Child, cancel: threading.Event | None) -> Iterator[bytes]:
    # Bounded blocking-I/O workers work with anonymous pipes on all three OSes.
    # The caller remains responsive to cancellation even while a pipe is idle.
    while True:
        _check(cancel)
        try:
            data = child._output.get(timeout=0.1)
        except queue.Empty:
            continue
        if data is None:
            if child._pipe_error:
                raise InvalidMedia("Audio output pipe failed") from child._pipe_error
            break
        yield data


def _write_chunk(child: _Child, data: bytes, cancel: threading.Event | None) -> None:
    done = threading.Event()
    _check(cancel)
    child._input.put((data, done))
    while not done.wait(timeout=0.1):
        _check(cancel)
        if child.process.poll() is not None:
            raise InvalidMedia("AAC encoder stopped before receiving all chapters")
    _check(cancel)
    if child._pipe_error:
        raise InvalidMedia("AAC encoder rejected audio input") from child._pipe_error


def _escape(value: str) -> str:
    value = value.replace("\\", "\\\\")
    for char in ("=", ";", "#", "\n"):
        value = value.replace(char, "\\" + char)
    return value


class AudioTools:
    def __init__(
        self,
        ffmpeg="ffmpeg",
        ffprobe="ffprobe",
        settings: AudioSettings | None = None,
        cancel: threading.Event | None = None,
    ):
        self.ffmpeg = str(ffmpeg)
        self.ffprobe = str(ffprobe)
        self.settings = settings or AudioSettings()
        self.cancel = cancel
        self._normalization: str | None = None
        self._tool_versions: dict[str, str] | None = None

    def _event(self, cancel):
        return cancel if cancel is not None else self.cancel

    def _base(self) -> list[str]:
        return [
            self.ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-filter_complex_threads",
            "1",
        ]

    @property
    def tool_versions(self) -> dict[str, str]:
        """Complete build information is provenance, not a cache identity."""
        if self._tool_versions is None:
            versions = {}
            for name, tool in (("ffmpeg", self.ffmpeg), ("ffprobe", self.ffprobe)):
                with _child([tool, "-version"], stdout=True) as child:
                    output = b"".join(_read_chunks(child, self.cancel))
                    child.wait(self.cancel, "Audio tool version inspection")
                    versions[name] = output.decode("utf-8", errors="replace")
            self._tool_versions = versions
        return dict(self._tool_versions)

    @property
    def normalization(self) -> str:
        if self._normalization is None:
            libraries = {
                name: tuple(int(part) for part in (major, minor, patch))
                for name, major, minor, patch in re.findall(
                    r"^\s*(libavcodec|libavformat|libavutil|libavfilter|libswresample)\s+"
                    r"\d+\.\s*\d+\.\s*\d+\s*/\s*(\d+)\.\s*(\d+)\.\s*(\d+)",
                    self.tool_versions["ffmpeg"],
                    re.MULTILINE,
                )
            }
            if len(libraries) != 5:
                raise InvalidMedia("Cannot identify FFmpeg audio library versions")
            self._normalization = fingerprint(
                {
                    "schema": 2,
                    "audio_libraries": libraries,
                    "filter": _FILTER,
                    "codec": "pcm_s16le",
                    "channels": 2,
                    "rate": _RATE,
                    "source_errors": "xerror+explode",
                    "gapless": "decoder-declared-only",
                }
            )
        return self._normalization

    def _probe(self, path: Path, cancel) -> dict:
        with _child(
            [
                self.ffprobe,
                "-v",
                "error",
                "-show_format",
                "-show_streams",
                "-show_chapters",
                "-of",
                "json",
                str(path),
            ],
            stdout=True,
        ) as child:
            chunks = bytearray()
            for data in _read_chunks(child, cancel):
                chunks.extend(data)
                if len(chunks) > 16 * 1024 * 1024:
                    raise InvalidMedia("Audio metadata exceeds the inspection limit")
            child.wait(cancel, "Media inspection")
        try:
            value = json.loads(chunks)
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except (ValueError, TypeError) as exc:
            raise InvalidMedia("Audio tool returned invalid inspection data") from exc

    def _decode_args(self, path: Path) -> list[str]:
        return self._base() + [
            "-xerror",
            "-err_detect",
            "explode",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-vn",
            "-sn",
            "-dn",
            "-af",
            _FILTER,
            "-ac",
            "2",
            "-ar",
            str(_RATE),
            "-threads",
            "1",
            "-c:a",
            "pcm_s16le",
            "-f",
            "s16le",
            "pipe:1",
        ]

    def _frames(self, path: Path, cancel, encoder: _Child | None = None) -> int:
        size = 0
        with _child(self._decode_args(path), stdout=True) as decoder:
            for data in _read_chunks(decoder, cancel):
                size += len(data)
                if encoder is not None:
                    _write_chunk(encoder, data, cancel)
            decoder.wait(cancel, "Full audio decoding")
        if not size or size % _FRAME_BYTES:
            raise InvalidMedia("Source has no complete normalized audio frames")
        return size // _FRAME_BYTES

    def inspect_source(self, path: Path, cancel=None) -> AudioEvidence:
        cancel = self._event(cancel)
        _check(cancel)
        probe = self._probe(Path(path), cancel)
        audio = [s for s in probe.get("streams", []) if s.get("codec_type") == "audio"]
        if len(audio) != 1 or audio[0].get("codec_name") != "mp3":
            raise InvalidMedia("Source must contain one MP3 audio stream")
        frames = self._frames(Path(path), cancel)
        return AudioEvidence(frames=frames, normalization=self.normalization)

    @staticmethod
    def _destination(destination: Path, sources: list[Path], suffix: str):
        if destination.suffix.lower() != suffix or destination.exists() or destination.is_symlink():
            raise InvalidMedia("Audio destination must be a new file with the expected extension")
        if any(destination.resolve() == source.resolve() for source in sources):
            raise InvalidMedia("Audio destination aliases a source")
        if not destination.parent.is_dir():
            raise InvalidMedia("Audio destination directory does not exist")

    def normalize_cover(self, source: Path, destination: Path, cancel=None) -> Path:
        source, destination = Path(source), Path(destination)
        cancel = self._event(cancel)
        _check(cancel)
        self._destination(destination, [source], ".jpg")
        probe = self._probe(source, cancel)
        if not any(s.get("codec_type") == "video" for s in probe.get("streams", [])):
            raise InvalidMedia("Artwork does not contain a decodable image")
        with (
            _writer(destination.parent),
            tempfile.TemporaryDirectory(prefix=".cover-", dir=destination.parent) as scratch,
        ):
            candidate = Path(scratch) / "cover.jpg"
            args = self._base() + [
                "-xerror",
                "-i",
                str(source),
                "-map",
                "0:v:0",
                "-frames:v",
                "1",
                "-threads",
                "1",
                "-c:v",
                "mjpeg",
                "-q:v",
                "2",
                "-f",
                "image2",
                "-n",
                str(candidate),
            ]
            with _child(args) as child:
                child.wait(cancel, "Artwork conversion")
            streams = self._probe(candidate, cancel).get("streams", [])
            if not streams or streams[0].get("codec_name") != "mjpeg":
                raise InvalidMedia("Converted artwork is not a JPEG image")
            # Probe is complemented by a complete image decode.
            with _child(
                self._base() + ["-xerror", "-i", str(candidate), "-frames:v", "1", "-f", "null", "-"]
            ) as child:
                child.wait(cancel, "Artwork validation")
            _check(cancel)
            install_without_replacement(candidate, destination)
        return destination

    def build(
        self,
        book: Book,
        sources: list[Path],
        evidences: list[AudioEvidence],
        cover: Path | None,
        output: Path,
        settings: AudioSettings | None = None,
        cancel=None,
    ) -> Path:
        cancel = self._event(cancel)
        _check(cancel)
        settings = settings or self.settings
        sources, output = [Path(p) for p in sources], Path(output)
        if len(sources) != len(book.chapters) or len(evidences) != len(sources):
            raise InvalidMedia("Chapter sources and evidence do not match the frozen book")
        if any(e.normalization != self.normalization for e in evidences):
            raise InvalidMedia("Source normalization changed; remeasure the originals")
        self._destination(output, sources + ([Path(cover)] if cover else []), ".m4b")
        if book.cover_required and cover is None:
            raise InvalidMedia("The frozen book requires artwork")
        with (
            _writer(output.parent),
            tempfile.TemporaryDirectory(prefix=".audio-", dir=output.parent) as scratch,
        ):
            metadata = Path(scratch) / "chapters.ffmeta"
            lines = [
                ";FFMETADATA1",
                "title=" + _escape(book.title),
                "artist=" + _escape(book.author),
                "album_artist=" + _escape(book.author),
                "author=" + _escape(book.author),
                "album=" + _escape(book.title),
                "show=" + _escape(book.series_label),
                "episode_id=" + _escape(book.ordinal),
                "description=" + _escape(book.description),
                "comment=" + _escape("Contributors: " + ", ".join(book.contributors)),
            ]
            start = 0
            for chapter, evidence in zip(book.chapters, evidences, strict=True):
                lines.extend(
                    [
                        "[CHAPTER]",
                        "TIMEBASE=1/48000",
                        f"START={start}",
                        f"END={start + evidence.frames}",
                        "title=" + _escape(chapter.title),
                    ]
                )
                start += evidence.frames
            metadata.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            candidate = Path(scratch) / "book.m4b"
            args = self._base() + ["-f", "s16le", "-ar", str(_RATE), "-ac", "2", "-i", "pipe:0"]
            if cover is not None:
                args += ["-i", str(cover)]
            metadata_index = 2 if cover is not None else 1
            args += ["-f", "ffmetadata", "-i", str(metadata), "-map", "0:a:0"]
            if cover is not None:
                args += ["-map", "1:v:0", "-c:v", "copy", "-disposition:v:0", "attached_pic"]
            args += [
                "-map_metadata",
                str(metadata_index),
                "-map_chapters",
                str(metadata_index),
                "-c:a",
                "aac",
                "-b:a",
                f"{settings.bitrate_kbps}k",
                "-ar",
                str(_RATE),
                "-ac",
                "2",
                "-threads",
                "1",
                "-movflags",
                "+faststart",
                "-f",
                "ipod",
                "-n",
                str(candidate),
            ]
            with _child(args, stdin=True) as encoder:
                assert encoder.process.stdin is not None
                for source, evidence in zip(sources, evidences, strict=True):
                    if self._frames(source, cancel, encoder) != evidence.frames:
                        raise InvalidMedia("Source decoded frame count changed during build")
                try:
                    encoder.process.stdin.close()
                except OSError as exc:
                    _check(cancel)
                    raise InvalidMedia("AAC encoder stopped before input was closed") from exc
                encoder.wait(cancel, "Continuous AAC encoding")
            _check(cancel)
            install_without_replacement(candidate, output)
        return output

    def validate_m4b(
        self,
        path: Path,
        book: Book,
        frames_per_chapter: list[int],
        cover_expected: bool,
        settings: AudioSettings | None = None,
        cancel=None,
    ) -> None:
        cancel = self._event(cancel)
        _check(cancel)
        if len(frames_per_chapter) != len(book.chapters) or any(f <= 0 for f in frames_per_chapter):
            raise InvalidMedia("Chapter timeline does not match the frozen book")
        probe = self._probe(Path(path), cancel)
        if not {"mov", "mp4", "m4a"}.intersection(probe.get("format", {}).get("format_name", "").split(",")):
            raise InvalidMedia("Audiobook is not an MPEG-4 audiobook container")
        audio = [s for s in probe.get("streams", []) if s.get("codec_type") == "audio"]
        if (
            len(audio) != 1
            or audio[0].get("codec_name") != "aac"
            or audio[0].get("sample_rate") != "48000"
            or audio[0].get("channels") != 2
        ):
            raise InvalidMedia("M4B audio must be AAC stereo at 48000 Hz")
        tags = probe.get("format", {}).get("tags", {})
        if tags.get("title", "") != book.title or tags.get("artist", "") != book.author:
            raise InvalidMedia("M4B title or author does not match the frozen book")
        if tags.get("show", "") != book.series_label or (
            book.ordinal and tags.get("episode_id", "") != book.ordinal
        ):
            raise InvalidMedia("M4B series or sequence does not match the frozen book")
        if (
            tags.get("comment", "") != "Contributors: " + ", ".join(book.contributors)
            or tags.get("description", "") != book.description
        ):
            raise InvalidMedia("M4B credits or description do not match the frozen book")
        chapters = probe.get("chapters", [])
        if len(chapters) != len(book.chapters):
            raise InvalidMedia("M4B chapter count does not match the frozen book")
        start = 0
        try:
            for actual, chapter, frames in zip(chapters, book.chapters, frames_per_chapter, strict=True):
                if (
                    actual.get("tags", {}).get("title") != chapter.title
                    or abs(float(actual["start_time"]) - start / _RATE) > 0.00100001
                    or abs(float(actual["end_time"]) - (start + frames) / _RATE) > 0.00100001
                ):
                    raise InvalidMedia("M4B chapter labels or boundaries do not match")
                start += frames
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidMedia("M4B chapter timing is invalid") from exc
        artwork = [s for s in probe.get("streams", []) if s.get("disposition", {}).get("attached_pic") == 1]
        if bool(artwork) != cover_expected or (
            artwork and any(s.get("codec_name") != "mjpeg" for s in artwork)
        ):
            raise InvalidMedia("M4B artwork does not match the selected JPEG cover")
        decoded = self._frames(Path(path), cancel)
        if abs(decoded - sum(frames_per_chapter)) > 2048:
            raise InvalidMedia("M4B decoded duration differs by more than two AAC frames")
        if artwork:
            with _child(
                self._base()
                + ["-xerror", "-i", str(path), "-map", "0:v:0", "-frames:v", "1", "-f", "null", "-"]
            ) as child:
                child.wait(cancel, "Embedded artwork decoding")
