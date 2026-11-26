# Audio implementation spike

Authorized implementation experiment, run locally on macOS with Homebrew FFmpeg / ffprobe 9.0.2. No purchased audio was downloaded. Generated sine-wave MP3 and solid-color artwork fixtures are reproducible and freely redistributable. The implementation is `soundbooth_backup/audio.py`; regression cases are in `tests/test_audio.py`.

## Decision and contract

Use a bounded streaming pipeline: measure each MP3 by fully decoding normalized PCM and counting bytes, then decode one chapter at a time and feed those exact bytes to one continuous AAC encoder. Each chapter decoder must finish successfully and repeat its measured frame count. No independent chapter AAC encodes and no concat demuxer are involved. There is no full-book PCM scratch file.

Normalization is signed 16-bit little-endian PCM, 48,000 Hz, stereo, using FFmpeg's explicit filter:

```
aresample=48000:resampler=swr:filter_size=32:phase_shift=10:linear_interp=0:exact_rational=1,aformat=sample_fmts=s16:sample_rates=48000:channel_layouts=stereo
```

Both inspection and encoding use precisely this decoder command path, including `-xerror -err_detect explode`. Decoder-declared MP3 gapless metadata is honored. Silence or missing padding metadata is never guessed away. The normalization fingerprint hashes the versions of libavutil, libavcodec, libavformat, libavfilter, and libswresample, this filter/configuration, PCM layout, and error/gapless policy. Measurements must be recomputed when that fingerprint changes. Encoding defaults to AAC 192 kbps. All FFmpeg decoder, encoder, and filter thread options are capped at one, including when a settings object requests more threads.

Chapters use cumulative integer frame offsets and `TIMEBASE=1/48000` in an escaped UTF-8 FFmetadata file. The MPEG-4 muxer's chapter quantization is checked against the original frame timeline within 1 ms. Author is saved in standard MP4 artist/album-artist tags; title, contributors, and description are also saved and checked. JPEG artwork is copied as `attached_pic` and subsequently decoded during validation.

## Measured evidence

The four ordered VBR source fixtures used these parameters:

| Tone | Requested duration | Source sample rate | Channels | Xing/gapless metadata | Normalized frames |
| --- | ---: | ---: | ---: | --- | ---: |
| 350 Hz | 700 ms | 44,100 Hz | mono | present | 33,600 |
| 950 Hz | 37 ms | 22,050 Hz | mono | deliberately absent | 5,016 |
| 1,550 Hz | 800 ms | 48,000 Hz | stereo | present | 38,400 |
| 650 Hz | 400 ms | 32,000 Hz | stereo | present | 19,200 |

The very short no-Xing file decodes to 104.5 ms including padding. That is deliberately retained and demonstrates why container/provider duration is not the chapter timeline. Provider/source duration plausibility is a separate service check.

- Total normalized input: **96,216 frames**.
- Full decoded AAC output: **96,216 frames**, difference **0**.
- Largest measured chapter boundary error: **0 ms** for this fixture. The acceptance threshold remains 1 ms; tests use boundaries that need quantization too.
- SHA-256 of the sequential normalized PCM reference and bytes actually written into the encoder were identical: `d08c30c4b0f090c3c0e039d302f42b61a2a17c3d1fe4879ed71b4477bc764c05`.
- Distinct-tone regression checks decode the AAC and compare tone energy near both ends of each 600 ms chapter, outside the AAC frame transition window. Order and both sides of chapter boundaries pass.
- A **128-chapter** sequence succeeded with the parent's soft file-descriptor limit reduced to **64**. It produced **642,048 input and decoded AAC frames**, with no duration difference, in approximately **3.17 seconds** in the measured run. Output size: **347,160 bytes**.
- Instrumentation observed at most **two simultaneous child processes** and **eight parent file descriptors** during builds. These bounds are independent of chapter count. The regression suite also builds 64 chapters.
- Largest observed child peak RSS was **17,006,592 bytes** (`getrusage(RUSAGE_CHILDREN).ru_maxrss`, bytes on macOS). This is a small synthetic experiment, not a hard production memory limit.
- Mixed-fixture M4B size: **51,163 bytes**.

The experiment's scripts, generated media, and raw measurement JSON live under the task's `work/audio-v2/` directory rather than in the deliverable package. Regression tests independently regenerate temporary fixtures and need no network.

## Resource and lifecycle requirements for the scheduler

Admit one encoder plus at most one active decoder for a build. Source inspection/final validation needs one child at a time; tool-version and format inspection are sequential. With two simultaneous audio operations the process bound is four. Metadata, chapters, and frozen domain descriptions use memory proportional to chapter count; audio buffers do not.

Each pipe read/write chunk is at most 64 KiB. Each child has a continuously drained stderr tail capped at 64 KiB; stderr is never copied into user diagnostics because it can contain arbitrary embedded metadata or paths. OS pipe buffers and FFmpeg's codec/resampler/muxer buffers are additional. Reserve the encoded output and the plan's 25% / 64 MiB overhead, with the ordinary disk safety reserve. **Additional PCM intermediate disk reservation is zero.** Do not interpret observed RSS as an enforceable RAM guarantee.

Every child starts in its own process group. Cancellation checks pipe waits at intervals of at most 100 ms, sends TERM, waits up to two seconds, then sends KILL and reaps. A managed runtime once denied process-group signaling with `EPERM`; the adapter now falls back to signaling its owned direct FFmpeg/ffprobe child and still waits/reaps it. FFmpeg/ffprobe do not launch subprocesses in this pipeline. Real decode/build cancellation tests verify return and removal of incomplete output. Existing output destinations and original paths are rejected; installation uses a no-overwrite link from unique sibling scratch.

Build and artwork operations hold a `flock` on **`output.parent/.audio-writer.lock`**, inherited into every child with `pass_fds`. The inode is deliberately retained. An owner killed with SIGKILL cannot release this lock while FFmpeg still holds its inherited descriptor. Recovery must attempt `LOCK_EX | LOCK_NB` on that existing file before touching an abandoned operation directory; a busy lock means preserve and pin the directory. Never unlink or replace the lock to bypass it. An integration test closes the owner's descriptor while real FFmpeg continues and confirms the lock remains busy until that child is terminated/reaped. Source inspection writes no files.

## Validation coverage and limits

The real-media suite covers mixed sample rates/channels, VBR MP3, no-gapless metadata, very short chapters, escaped Unicode/multiline labels, actual PNG-to-JPEG conversion, attached artwork, source preservation, changed frame evidence, incorrect validation timelines, corrupt MP3, 64 inputs, active cancellation and child reaping, and inherited writer-lock behavior. Validation checks MPEG-4 container, AAC/stereo/48 kHz audio, tags/credits, complete ordered chapter labels and start/end times, JPEG presence, full audio decode, and embedded-image decoding. Decoded duration acceptance is still **2,048 / 48,000 seconds**; this experiment did not widen the threshold.

Only generated fixtures were available for this run. Natural speech, publisher mastering variations, extremely long books, malformed huge artwork, older FFmpeg versions, and Linux have not been qualified by this local spike. Successful FFmpeg decoding cannot establish publisher authenticity or detect every clean truncation; the service must compare declared duration and verify stored content hashes. No result here claims real purchased-library coverage. The implementation is suitable for the selected bounded combining contract, with those qualification limits explicit.
