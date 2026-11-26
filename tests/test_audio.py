"""Real FFmpeg regression tests; generated redistributable tone fixtures only."""

from __future__ import annotations
from contextlib import ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from soundbooth_backup.platform import open_writer_lock
from soundbooth_backup.audio import AudioTools, _child, _read_chunks, _writer
from soundbooth_backup.errors import Cancelled, InvalidMedia
from soundbooth_backup.models import AudioEvidence, Book, Chapter

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"


class AudioIdentityTests(unittest.TestCase):
    def audio_with_version(self, banner, codec="62.1.100", probe="ffprobe build info"):
        audio = AudioTools()
        libraries = "\n".join(
            [
                f"libavcodec {codec} / {codec}",
                "libavformat 62.1.100 / 62.1.100",
                "libavutil 60.1.100 / 60.1.100",
                "libavfilter 11.1.100 / 11.1.100",
                "libswresample 6.1.100 / 6.1.100",
            ]
        )
        audio._tool_versions = {"ffmpeg": banner + "\n" + libraries, "ffprobe": probe}
        return audio

    def test_measurement_identity_excludes_unrelated_build_and_probe_information(self):
        first = self.audio_with_version("ffmpeg first build --enable-unrelated-feature")
        second = self.audio_with_version(
            "ffmpeg another build --disable-unrelated-feature", probe="new probe"
        )
        self.assertEqual(first.normalization, second.normalization)
        self.assertNotEqual(first.tool_versions, second.tool_versions)
        changed_decoder = self.audio_with_version("ffmpeg build", codec="63.0.100")
        self.assertNotEqual(first.normalization, changed_decoder.normalization)
        runtime_changed = self.audio_with_version("ffmpeg build")
        runtime_changed._tool_versions["ffmpeg"] = runtime_changed._tool_versions["ffmpeg"].replace(
            "libavcodec 62.1.100 / 62.1.100", "libavcodec 62.1.100 / 62.2.100"
        )
        self.assertNotEqual(first.normalization, runtime_changed.normalization)


@unittest.skipUnless(
    shutil.which(FFMPEG) is not None and shutil.which(FFPROBE) is not None, "FFmpeg tools required"
)
class AudioTests(unittest.TestCase):
    def test_broken_stdin_close_does_not_skip_other_child_cleanup(self):
        from unittest.mock import Mock
        from soundbooth_backup.audio import _Child

        child = object.__new__(_Child)
        child._stopping = threading.Event()
        child.process = Mock()
        child.process.poll.return_value = 1
        child.process.stdin.close.side_effect = BrokenPipeError("exited encoder")
        child._pumps = [Mock()]
        child._reader = Mock()
        child.close()
        child.process.stdout.close.assert_called_once()
        child.process.stderr.close.assert_called_once()
        child._reader.join.assert_called_once()

    def test_series_only_show_tag_is_required(self):
        source = self.tone(duration=0.1)
        book = Book(
            id="b",
            title="Book",
            series="Series",
            chapters=(Chapter(id="c", title="Scene", duration_seconds=0.1),),
        )
        evidence = self.audio.inspect_source(source)
        output = self.audio.build(book, [source], [evidence], None, self.root / "result.m4b")
        probe = self.audio._probe(output, None)
        probe["format"]["tags"].pop("show")
        with patch.object(self.audio, "_probe", return_value=probe):
            with self.assertRaisesRegex(InvalidMedia, "series"):
                self.audio.validate_m4b(output, book, [evidence.frames], False)

    def test_crlf_and_nul_metadata_are_canonical_before_encoding(self):
        source = self.tone(duration=0.1)
        book = Book(
            id="b",
            title="A\r\nTitle",
            author="An\x00 Author",
            series="Series",
            description="Line one\r\nLine two\rLine three",
            contributors=("Narrator\rName",),
            chapters=(Chapter(id="c", title="Scene\rOne", duration_seconds=0.1),),
        )
        self.assertNotIn("\r", book.description)
        self.assertNotIn("\x00", book.author)
        evidence = self.audio.inspect_source(source)
        output = self.audio.build(book, [source], [evidence], None, self.root / "result.m4b")
        self.audio.validate_m4b(output, book, [evidence.frames], False)

    def test_writer_does_not_reclassify_body_errors_as_scratch_lock_failures(self):
        with self.assertRaisesRegex(BrokenPipeError, "encoder"):
            with _writer(self.root):
                raise BrokenPipeError("encoder")

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="audio-test-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.audio = AudioTools(FFMPEG, FFPROBE)

    def run_ffmpeg(self, *args):
        subprocess.run(
            [
                FFMPEG,
                "-hide_banner",
                "-loglevel",
                "error",
                "-threads",
                "1",
                "-filter_threads",
                "1",
                *map(str, args),
            ],
            check=True,
            capture_output=True,
        )

    def tone(self, name="tone.mp3", frequency=440, duration=0.5, rate=44100, channels=1, gapless=True):
        path = self.root / name
        self.run_ffmpeg(
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={frequency}:duration={duration}:sample_rate={rate}",
            "-ac",
            channels,
            "-c:a",
            "libmp3lame",
            "-q:a",
            "4",
            "-write_xing",
            "1" if gapless else "0",
            path,
        )
        return path

    def fixture(self, *, cover=True):
        specs = [
            (440, 0.7, 44100, 1, True),
            (880, 0.037, 22050, 1, False),
            (1320, 0.8, 48000, 2, True),
            (660, 0.4, 32000, 2, True),
        ]
        sources = [self.tone(f"{i}.mp3", *spec) for i, spec in enumerate(specs)]
        evidences = [self.audio.inspect_source(p) for p in sources]
        book = Book(
            id="book",
            title="Book = 雪; # \\ title",
            chapters=tuple(
                Chapter(
                    id=f"c{i}",
                    title=f"Chapter {i} = 雪; # \\ \nsecond line",
                    duration_seconds=e.frames / 48000,
                )
                for i, e in enumerate(evidences)
            ),
            author="Author 雪",
            series="Series 雪",
            season="Season 2",
            ordinal="3",
            contributors=("Narrator One", "Narrator Two"),
            cover_required=cover,
        )
        artwork = None
        if cover:
            png = self.root / "art.png"
            self.run_ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=64x64", "-frames:v", 1, png)
            artwork = self.audio.normalize_cover(png, self.root / "cover.jpg")
        return book, sources, evidences, artwork

    def probe(self, path):
        return json.loads(
            subprocess.check_output(
                [
                    FFPROBE,
                    "-v",
                    "error",
                    "-show_streams",
                    "-show_chapters",
                    "-show_format",
                    "-of",
                    "json",
                    str(path),
                ]
            )
        )

    def test_mixed_rate_vbr_short_missing_gapless_unicode_cover(self):
        book, sources, evidences, cover = self.fixture()
        hashes = [hashlib.sha256(p.read_bytes()).hexdigest() for p in sources]
        output = self.audio.build(book, sources, evidences, cover, self.root / "book.m4b")
        self.audio.validate_m4b(output, book, [e.frames for e in evidences], True)
        self.assertEqual(hashes, [hashlib.sha256(p.read_bytes()).hexdigest() for p in sources])
        probe = self.probe(output)
        self.assertEqual([c.title for c in book.chapters], [c["tags"]["title"] for c in probe["chapters"]])
        self.assertIn("Narrator One", probe["format"]["tags"]["comment"])
        self.assertEqual(probe["format"]["tags"]["show"], "Series 雪 - Season 2")
        self.assertEqual(probe["format"]["tags"]["episode_id"], "3")
        self.assertLessEqual(abs(self.audio._frames(output, None) - sum(e.frames for e in evidences)), 2048)

    def test_distinct_tone_order_across_boundaries(self):
        frequencies = [350, 950, 1550]
        sources = [
            self.tone(f"{i}.mp3", frequency, 0.6, rate, channel)
            for i, (frequency, rate, channel) in enumerate(
                zip(frequencies, [22050, 44100, 48000], [1, 2, 1], strict=True)
            )
        ]
        evidence = [self.audio.inspect_source(p) for p in sources]
        book = Book(
            id="tonebook",
            title="Distinct tones",
            chapters=tuple(
                Chapter(id=f"c{i}", title=f"Tone {f}", duration_seconds=0.6)
                for i, f in enumerate(frequencies)
            ),
        )
        output = self.audio.build(book, sources, evidence, None, self.root / "tones.m4b")
        self.audio.validate_m4b(output, book, [e.frames for e in evidence], False)
        with _child(self.audio._decode_args(output), stdout=True) as child:
            pcm = b"".join(_read_chunks(child, None))
            child.wait(None, "Test tone decoding")
        samples = struct.unpack("<" + "h" * (len(pcm) // 2), pcm)[::2]
        start = 0
        for i, item in enumerate(evidence):
            # Verify both sides of each non-short chapter, outside AAC's 1024-frame window.
            for offset in (4096, item.frames - 8192):
                window = samples[start + offset : start + offset + 2048]
                powers = [
                    abs(
                        sum(
                            sample
                            * complex(
                                math.cos(2 * math.pi * f * j / 48000), math.sin(2 * math.pi * f * j / 48000)
                            )
                            for j, sample in enumerate(window)
                        )
                    )
                    for f in frequencies
                ]
                self.assertEqual(i, max(range(3), key=powers.__getitem__))
            start += item.frames

    def test_invalid_and_truncated_audio(self):
        invalid = self.root / "invalid.mp3"
        invalid.write_bytes(b"not audio")
        with self.assertRaises(InvalidMedia):
            self.audio.inspect_source(invalid)
        source = self.tone(duration=3)
        damaged = bytearray(source.read_bytes())
        damaged[len(damaged) // 3 : len(damaged) // 2] = b"\xff" * (len(damaged) // 2 - len(damaged) // 3)
        invalid.write_bytes(damaged)
        with self.assertRaises(InvalidMedia):
            self.audio.inspect_source(invalid)

    def test_original_and_existing_destinations_never_overwritten(self):
        book, sources, evidence, cover = self.fixture(cover=False)
        before = sources[0].read_bytes()
        with self.assertRaises(InvalidMedia):
            self.audio.build(book, sources, evidence, cover, sources[0])
        self.assertEqual(before, sources[0].read_bytes())
        output = self.root / "existing.m4b"
        output.write_bytes(b"preserve")
        with self.assertRaises(InvalidMedia):
            self.audio.build(book, sources, evidence, cover, output)
        self.assertEqual(b"preserve", output.read_bytes())

    def test_changed_evidence_and_validation_rejected(self):
        book, sources, evidence, cover = self.fixture(cover=False)
        output = self.root / "book.m4b"
        changed = [
            AudioEvidence(frames=evidence[0].frames + 1, normalization=self.audio.normalization),
            *evidence[1:],
        ]
        with self.assertRaises(InvalidMedia):
            self.audio.build(book, sources, changed, cover, output)
        self.assertFalse(output.exists())
        self.audio.build(book, sources, evidence, cover, output)
        with self.assertRaises(InvalidMedia):
            self.audio.validate_m4b(output, book, [e.frames + 48000 for e in evidence], False)
        with self.assertRaises(InvalidMedia):
            self.audio.validate_m4b(output, book, [e.frames for e in evidence], True)

    def test_real_decode_cancellation_reaps_children(self):
        source = self.tone(duration=90)
        _ = self.audio.normalization
        cancel = threading.Event()
        processes = []
        popen = subprocess.Popen

        def record(*args, **kwargs):
            proc = popen(*args, **kwargs)
            processes.append(proc)
            return proc

        timer = threading.Timer(0.03, cancel.set)
        timer.start()
        self.addCleanup(timer.cancel)
        with patch("soundbooth_backup.audio.subprocess.Popen", record):
            with self.assertRaises(Cancelled):
                self.audio.inspect_source(source, cancel)
        self.assertTrue(processes)
        self.assertTrue(all(proc.poll() is not None for proc in processes))
        self.assertFalse(list(self.root.glob("*.m4b")))

    def test_inherited_writer_lock_survives_owner_descriptor_close(self):
        with ExitStack() as stack:
            with _writer(self.root):
                stack.enter_context(
                    _child(
                        self.audio._base()
                        + ["-re", "-f", "lavfi", "-i", "sine=duration=30", "-f", "null", "-"]
                    )
                )
            # The owner descriptor is closed; only FFmpeg now owns the lock.
            time.sleep(0.05)
            with self.assertRaises(BlockingIOError):
                fd = open_writer_lock(self.root / ".audio-writer.lock")
                os.close(fd)
        fd = open_writer_lock(self.root / ".audio-writer.lock")
        os.close(fd)

    def test_cancelled_build_reaps_and_removes_partial_output(self):
        source = self.tone(duration=0.3)
        evidence = self.audio.inspect_source(source)
        book = Book(
            id="cancel",
            title="Cancelled book",
            chapters=tuple(Chapter(id=f"c{i}", title=f"C{i}", duration_seconds=0.3) for i in range(64)),
        )
        cancel = threading.Event()
        timer = threading.Timer(0.08, cancel.set)
        timer.start()
        self.addCleanup(timer.cancel)
        output = self.root / "cancelled.m4b"
        with self.assertRaises(Cancelled):
            self.audio.build(book, [source] * 64, [evidence] * 64, None, output, cancel=cancel)
        self.assertFalse(output.exists())
        self.assertFalse(any(p.is_dir() for p in self.root.glob(".audio-*")))

    def test_many_chapters_bounded_inputs(self):
        source = self.tone(duration=0.05)
        evidence = self.audio.inspect_source(source)
        count = 64
        book = Book(
            id="many",
            title="Many chapters",
            chapters=tuple(Chapter(id=f"c{i}", title=f"章 {i}", duration_seconds=0.05) for i in range(count)),
        )
        output = self.audio.build(book, [source] * count, [evidence] * count, None, self.root / "many.m4b")
        self.audio.validate_m4b(output, book, [evidence.frames] * count, False)
        self.assertEqual(count, len(self.probe(output)["chapters"]))


if __name__ == "__main__":
    unittest.main()
