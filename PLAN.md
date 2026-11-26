# Soundbooth Backup: architecture plan

Status: implemented as a separate application after explicit user authorization. Revision 3 remains the architecture baseline; implementation evidence and qualification limits are recorded in VALIDATION.md and AUDIO_SPIKE.md. Findings and dispositions are recorded in REVIEW.md.

## Outcome and scope

Build a separate Windows/Linux/macOS application that lists the authenticated library, lets the user choose titles, and creates verifiable backups containing original MP3s, descriptive metadata, cover art, and a chaptered M4B. Keep the existing script and its outputs unchanged. No automatic migration, DRM handling, or bulk downloads without an explicit selection.

Downloads, chapter verification, and M4B builds may overlap across selected books. Concurrency must remain bounded by network, CPU, and disk budgets. A new result becomes current only after successful validation; interrupted work must not damage an earlier successful backup.

## Technology decisions

Use Python 3.11+, a maintained synchronous HTTP client, SQLite, FFmpeg, and ffprobe. Python supports the targeted desktop operating systems and supports an inspectable local application without a framework. Choose and pin the HTTP library during implementation; prefer understandable code and maintained connection/stream handling over avoiding every dependency.

Use type annotations, immutable Pydantic models for validated domain data, explicit configuration objects, and protocols at replaceable boundaries such as HTTP transport, clocks, and external process execution. Validate required semantics at provider boundaries while tolerating unknown optional fields. Use explicit types for frozen book snapshots, verified assets, published generations, and scheduler outcomes; annotations alone are not validation. Ordinary business functions do not need an interface or class merely for consistency. Use unittest with contract tests and real-media integration tests.

Run one embedded scheduler with a small number of workers. Synchronous networking belongs in a dedicated worker; the application does not need an asynchronous programming model throughout. No external broker, Redis, worker service, or distributed scheduler.

## Responsibilities and boundaries

- `models.py`: validated library entries, books, chapters, settings, job descriptions, and outcomes. Normalize external fields once. Descriptive domain objects never contain credentials or stream URLs.
- `provider.py`: Soundbooth library extraction and book API interpretation. Return descriptive data separately from transient download locations. A single adapter owns the undocumented player schema. Detect malformed and unresolved records; reject a known partial parse. Do not claim library completeness when it cannot be established from the response.
- `network.py`: maintained HTTP-client adapter; credential scoping, request pacing, bandwidth pacing, response size limits, and one retry policy around a complete transfer operation. Respect Retry-After. Inject clocks and transport. Do not include credentials or signed URLs in diagnostics or persistent state.
- `storage.py`: stable IDs, application-managed asset storage, checksums, safe paths, staging, versioned portable manifests, atomic writes, and publication. A filename never establishes chapter identity.
- `jobs.py`: SQLite-backed job graph, dependency checks, attempt history, scheduler state transitions, resource reservations, fairness, and crash recovery. One scheduler owns state transitions; workers report progress and results.
- `audio.py`: FFmpeg/ffprobe adapter, full decoding, decoded duration/sample measurements, M4B command construction, and validation of codec, duration, chapter names/times, tags, and artwork.
- `service.py`: construct jobs for selected books and apply backup/reuse/publication policy. Continue independent titles after content-specific failures; stop network scheduling on authentication failure or persistent service/network failure. Finish or safely stop already-running local work according to cancellation policy.
- `cli.py`: arguments, credential acquisition, interactive selection, progress, summaries, and exit codes. No provider parsing, transfer loops, or FFmpeg command construction.

## User flows

1. `library`: fetch the library once, print numbered entries and stable IDs, and save a credential-free catalog snapshot. `backup --catalog FILE --select '1,3-5'` refers to that exact list rather than potentially changing live numbering.
2. `backup`: without IDs/catalog, fetch and display a live library and ask for a selection; also support repeated `--book ID` and explicit `--all`. Acquire credentials through a hidden prompt, an environment variable, or Qt clipboard input (with the optional GUI dependencies), never a command-line token argument.
3. `backup`: schedule selected titles through the bounded pipeline below. Defaults remain two seconds between request starts and 2 MiB/s across the single network worker. Keep credentials in memory; do not forward them to artwork hosts or cross-host redirects.
4. `verify`: check a published manifest, asset hashes, source decodability, and M4B contents without a login or dependence on the job database.
5. `build`: rebuild an M4B offline from verified originals and saved metadata. Publish a new generation without overwriting originals or an earlier completed generation.
6. `export --book ID --generation ID --to DIRECTORY`: create and validate a self-contained directory bundle, including originals and artwork, as specified below. This is the portable backup representation.
7. `abandon --run ID`: explicitly end resumability and release that run's references; never delete a published generation or bytes automatically. `resume --run ID` restarts resumable work with fresh credentials/locations as needed.
8. `cleanup --dry-run`: preview removal of superseded generations and unreferenced assets. Actual cleanup requires an explicit apply operation after reviewing the preview; it is not an automatic side effect of backup.

## Job graph and work queues

```text
Selected book -> fetch metadata -> download chapter -> verify chapter
                       |                 |                   |
                       |                 +-- other chapters -+
                       |                                     |
                       +-> fetch/validate cover               |
                                      |                      |
                                      +-> all required assets verified
                                                       |
                                                    build M4B
                                                       |
                                                   verify M4B
                                                       |
                                                     publish
```

A book's metadata defines its ordered chapter dependencies. Every chapter must pass verification before that book can build. Cover art is a separate dependency: optional when absent from the provider or explicitly disabled with `--no-cover`; otherwise fetch and validate it, convert supported formats to standard JPEG, and record the exact image used. An artwork failure leaves that title pending rather than silently publishing without promised artwork.

Initial resource limits:

| Resource | Limit |
| --- | ---: |
| Network transfers | 1 |
| Chapter verification jobs | 1 |
| M4B builds | 1 |
| Total expensive audio operations, including final verification | 2 |

These are shared scheduler constraints, not independent thread pools allowed to exceed an aggregate budget. Bound FFmpeg thread usage as well as process count. Network jobs include metadata, artwork, and audio and share pacing/retry policy.

For example, download book B while checking a chapter from book A and building book C. Prioritize dependency completion and age ready jobs so a continuous stream of downloads cannot starve a book ready to build. Queue identities include the frozen source association and applicable build fingerprint, as defined below. Titles/labels affect the build fingerprint, not the source asset identity. Verification, build, and final verification share the aggregate audio-operation budget.

## Backpressure and resource budgets

Track durable asset growth, in-progress download bytes, downloaded-but-unverified backlog, build/output scratch, process slots, and CPU slots separately. Verifying a chapter releases backlog capacity; it does not release the disk occupied by retained originals. A reservation is an in-memory scheduler counter, reconstructed from jobs and files after restart, not a durable distributed lease.

Acquire all immediate-stage reservations atomically before assigning a worker or starting FFmpeg. A stage never holds CPU/process slots while waiting for disk. Prefer eligible work that relieves backlog, but continue admitting ready build/publication jobs even when download admission is blocked. Release reservations on every completion/cancellation path; reconcile actual bytes to avoid double-counting files already installed in the asset store.

Use known Content-Length to reserve a transfer's remaining space, subject to a configured hard asset limit. For unknown lengths, reserve the configured maximum up front; enforce the same byte limit while streaming. If headers reveal a reservation cannot be obtained, close the response and mark the transfer capacity-blocked rather than waiting while holding the sole network worker. Do not repeatedly refetch headers while capacity is unchanged. Temporary and final copies of the same transfer are accounted for at the same-filesystem install boundary.

Provisional defaults: four unverified chapters and 512 MiB of unverified backlog, a 2 GiB per-source-asset limit, and a 1 GiB free-space safety reserve, all configurable. Permit a single asset larger than the soft backlog budget only when the backlog is empty and the hard/disk limits allow it. Build admission reserves the estimated output plus 25%/64 MiB overhead (whichever is larger); any selected bounded intermediate must also fit its separate reservation. Enforce running limits when estimates are exceeded; fail safely rather than relying on an optimistic estimate.

When no runnable task can free the required capacity, emit `BlockedCapacity` with required/available bytes and exit or finish other runnable books. Do not wait forever for an event the scheduler cannot cause. A book whose required originals exceed capacity needs external space or explicit cleanup, not more verification workers.

Keep graph descriptions small even for a large selection; do not eagerly enqueue unbounded transfer payloads. Check free space and retain a safety reserve before downloading or encoding. Do not promise overlap when available disk or CPU cannot support it. Exact queue sizes and disk thresholds remain configuration decisions to establish with measurements.

An operating-system root ownership lock covers every root mutation: backup, build, resume, publication/reconciliation, abandon, and cleanup. Offline verification/export take compatible read ownership for their full read/copy lifetime, preventing cleanup races. Only one mutating scheduler owns a root; workers act under that owner. Target local Windows/Linux/macOS filesystems with native locking and atomic rename semantics, qualified separately on each OS; network-mounted roots require separate qualification rather than an assumed guarantee. Pacing is local to the application; separate backup roots/processes are not a coordinated global server limiter.

## Persistence, identity, and recovery

SQLite is the internal authority for job scheduling and recovery. Portable manifests are the authority for inspecting and verifying published backups independently of SQLite. Store the current schema version and use explicit database transactions. This local application supports schema 3; no prior development-version migration framework is retained. Do not store session tokens, signed stream URLs, or personal listening progress. Restarted network jobs obtain current download locations through the provider instead of restoring expired signed URLs.

Verified originals live in an application-managed asset store keyed by checksum. Keep four concepts separate:

| Concept | Meaning |
| --- | --- |
| Provider identity | Stable book and chapter IDs, scoped to provider |
| Observed source descriptor | Reliable revision/checksum if supplied; otherwise declared format/duration and an explicit freshness-unknown marker |
| Local content identity | SHA-256 of captured bytes, size, and verification provenance |
| Build fingerprint | Ordered source checksums, chapter labels, normalized tags, cover checksum, audio settings, and relevant audio-tool/normalization version |

Reuse requires the same provider association, no known incompatible source revision/descriptor change, and a fresh local hash check. Descriptive spelling/title changes trigger a rebuild when relevant, not a source download. Without reliable provider revisions, default to preserving/reusing the captured source and report freshness as unknown. `--refresh-sources` explicitly redownloads selected sources and compares checksums, retaining older generations; do not claim default reuse detects upstream replacements under unchanged IDs/metadata.

Freeze a selected book's ordered chapter IDs, source descriptors, descriptive metadata, and cover selection before constructing its job graph. Save the frozen, credential-free snapshot. Refreshing expired URLs may supply locations only for the same frozen chapter set and compatible source descriptors. A structural/revision change yields `SourceChanged`: pause that title and require a new explicit snapshot/selection rather than silently mixing editions. Cover content is frozen when captured and hashed; retain that captured cover for the run. Provider checksums, when available, are checked, but local hashes alone do not prove publisher authenticity.

Each book has a stable-ID directory with generation manifests and M4B artifacts. Completed generations are immutable by application policy; this is not a claim of filesystem-enforced immutability. Generations can share references to verified source assets without duplicating MP3 bytes. Avoid hard-linking user-editable files across generations. A local generation is a managed representation referencing the root asset store; copying only its directory is not a self-contained backup. The explicit export representation below includes every referenced asset.

The user-selected download folder is the public media directory. Internal storage lives exclusively under its hidden `.soundbooth` child: database/locks, content-addressed originals/artwork, staging, journals, immutable generations, and `downloads.json`. Verified audiobooks are independently copied into the public folder as `Author - Title.m4b`, with sanitized bounded filenames and collision suffixes. Preserve unrelated or modified files. Keep the generation copy independent so user edits cannot corrupt recovery evidence. Publication is not finalized until its visible copy is verified, installed without replacement, and its hidden generation/checksum link is durable.

On exclusive startup, reconcile CURRENT generations to visible M4Bs using SHA-256 plus size. A renamed file in the selected folder can be relinked by checksum; never infer identity from a filename or timestamp. Missing visible media are restored from verified generations, while modified files remain intact. A lost filename index is reconstructable. Reused generations retain durable per-run references so cleanup cannot remove a resumable run's output after CURRENT advances. Database schema 3 rejects older executables that do not understand the current retention/layout rules.

The existing local directory was moved once during development. Do not retain an application migration framework for the prior layout. OS preferences and credentials remain in their existing app-data/credential-store locations.

Work is written under staging paths. The publication protocol below defines the filesystem/database boundary. SQLite and filesystem updates are not one atomic transaction, and database status alone never proves that an artifact exists or is valid.

On restart, inspect previously running tasks and return them to a resumable/retryable state. Recheck completed asset references before reuse. Persist and recover asset adoption with the protocol below; a generation-only recovery protocol is insufficient. Ignore or remove partial files according to recovery policy; never count them as completed. Quarantine malformed pending metadata and report it instead of allowing it to block every later run. Previously completed generations remain usable. A failed encode must not trigger a download of already verified originals.

## Audio and temporary-storage decision

Retain original MP3 bytes. Initially, fully decode each chapter after download, record decoded duration/sample counts, and discard decoded samples. Build the M4B from those verified MP3s, performing a single AAC encode at a 192 kbps target, stereo, 48 kHz. This decodes source audio twice, trading CPU for a simpler pipeline and avoiding a full-book PCM scratch copy.

The normalization contract is decoded signed 16-bit PCM, 48,000 Hz, two channels, with an explicit channel-layout conversion and an explicitly selected resampling configuration. Source MP3 priming/padding is handled by the decoder's declared gapless information; do not remove silence by heuristic. Missing gapless metadata means decoded padding may remain; record that limitation rather than guessing.

Verification measures the integer number of normalized sample frames using this exact decode/normalize path, independent of MP3 container duration estimates. Key derived measurements by source checksum plus a normalization fingerprint covering decoder/resampler configuration and relevant tool versions. Source bytes remain reusable when that fingerprint changes, but cached frame counts and decode evidence do not: remeasure locally before building, without redownloading. Frozen provider source identity is separate from recomputable local audio evidence. A frozen chapter's start is the cumulative count of preceding normalized frames. Encoding repeats the same normalization path using the same relevant tool/configuration version. The concrete combining method must demonstrate that it produces this same ordered PCM timeline with no inserted/dropped chapter-boundary frames before its adapter/job-result contracts are finalized.

Acceptance thresholds: chapter marker quantization at most 1 ms from the normalized frame boundary; AAC decoded duration may differ from the input timeline by at most two AAC-LC frames (2,048/48,000 seconds) after declared priming/padding handling. Distinct-tone boundary tests must distinguish codec delay from chapter loss/reordering. Any adjustment to those thresholds requires measured evidence recorded in the audio spike report, not a silent fallback to a broad one-second tolerance.

Provider-duration policy: compare each chapter's frozen expected duration to decoded audio using integer normalized frames. Accept absolute differences through 2 seconds, warn above 2 seconds, and fail at 60 seconds or more, symmetrically for shorter/longer audio. Warnings include chapter identity and measured/expected durations; deliver them through the coordinator's progress log. Apply this rule to newly verified sources, completed-generation reuse, and offline builds. Keep provider estimates as provenance while deriving compiled chapter timing and duration from decoded frames. This policy does not relax the separate strict output-timeline checks above.

The preferred implementation performs two source decodes and a continuous final AAC encode, with a fixed bound on simultaneously open inputs. Do not select a concat technique merely because it works on uniform MP3s. First run an explicitly authorized implementation spike covering VBR, mixed sample rates/channels, very short chapters, missing gapless metadata, Unicode names, representative redistributable fixtures, and many inputs. A small bounded intermediate is acceptable if that proves simpler and more reliable; its scratch requirement must be admitted by the scheduler. A whole-book PCM cache is not the default. The user subsequently authorized implementation, including this spike; see AUDIO_SPIKE.md for the selected bounded streaming method and measured evidence.

Generate M4Bs inside hidden staging/generation directories; only copy them into the public download folder after validation. Do not accept a destination that could alias an original or metadata file. Reuse a previously validated M4B when ordered source captures, tags/artwork, and build settings match and the captured files retain their checksums. A tool update does not invalidate an already completed artifact. New builds use current decoder measurements. Explicit Verify performs a fresh full decode and structural check. Independently verify a new output's full decoding, duration, chapters, tags, and cover before publication.

## Retention and cleanup

Default retention policy: current and the previous successfully current generation for each book, plus explicitly resumable work. Installed candidates that never became CURRENT are not the fallback generation. Retain unselected candidates until explicit cleanup previews their removal; they do not displace the previous successfully current fallback. Do not duplicate shared source assets per generation. Extra generations remain until explicit cleanup applies the retention policy.

Cleanup must preview planned changes and account for references from retained generations, resumable jobs, and in-flight workers. Runs are `Active`, `Resumable`, `Published`, or `Abandoned`; a retryable/content/capacity failure or graceful cancellation remains Resumable by default. Show its age and pinned bytes in status/cleanup previews. Only explicit abandon changes it to Abandoned and releases its pins; no automatic expiry. Abandoned staging may be deleted by cleanup, while published generations remain governed by their own retention policy. A failed run is not automatically abandoned. Remove assets only when no retained or active work references them. Retention must never delete a source merely because its corresponding encode failed. The initial application does not remove or migrate files produced by the original script.

## Common durability contract

Durable installation means more than verifying readable bytes. Before an artifact is treated as installed: finish and close every writer; flush and fsync each required file (including source/cover/M4B bytes and metadata); atomically install on the same filesystem; then fsync the directory entries whose creation, removal, or rename makes it discoverable. Newly created intermediate directories must also be durably linked. CURRENT is written to a new temporary file, flushed/fsynced, renamed, and followed by an fsync of its parent directory. Apply this contract to asset adoption journals/objects, generation directories, CURRENT, and finished export bundles.

Use SQLite WAL mode with synchronous=FULL and foreign_keys=ON; transactions record intent/reference transitions only after their required durable filesystem evidence exists. Request the strongest supported platform flush where appropriate (including macOS full-flush support). Windows flushes file contents and uses write-through moves because directory fsync is unavailable; it does not claim Unix directory-flush durability. Qualify/test the backing filesystem. If required durability primitives fail or are unsupported, do not silently claim durable publication: stop publication and report the unsupported storage guarantee. No claim extends beyond guarantees supplied by the OS/filesystem/storage hardware. Concurrent cleanup never bypasses root ownership or reconciliation.

## Asset adoption protocol

A worker writes only to its unique scratch path, finishes and closes its output, and returns an asset candidate with frozen provider association, byte count, SHA-256, and verification evidence/provenance. The worker cannot keep modifying a candidate after returning it. The coordinator validates the candidate and path ownership before accepting it.

1. Write a credential-free, durable adoption journal under the managed root containing operation ID, frozen book/chapter/source association, expected object checksum/size, verified evidence and its normalization fingerprint, and owned scratch location. This journal preserves the association independently of a later SQLite commit.
2. Durably install the object at its checksum key using exclusive/no-replace installation. If an object already exists, rehash/check its size before deduplicating. A conflicting/corrupt existing object is a root integrity failure, not permission to overwrite it silently.
3. In one SQLite transaction, record the object and its provider association/evidence and complete the corresponding job. Repeated association installation is idempotent by operation/identity keys.
4. Remove the adoption journal and redundant owned scratch durably after the commit. They are recovery evidence until then, not ordinary garbage.

On restart, reconcile adoption journals before scheduling redownloads or cleanup. If the object is installed but the database transition is missing, rehash/revalidate it as needed and restore the original frozen association from the journal before completing the job. If only a closed scratch candidate exists, revalidate and finish installation; never trust evidence for a still-running writer. If neither valid object nor scratch exists, retain the operation as resumable and retry acquisition. If SQLite already contains the association, finish idempotent journal cleanup. Unknown store objects without association evidence are preserved/reported until explicit reconciliation; do not infer their provider identity from a filename/checksum alone.

## Publication protocol and evidence precedence

Use stable operation/generation IDs. A durable publication-intent record contains book ID, target generation ID, expected manifest/build fingerprint, and prior CURRENT ID before installing the generation. At most one publication for a given book is active. Every step is idempotent under root ownership.

| Step | Action | Recovery if interrupted |
| --- | --- | --- |
| 1. Prepared | Fully verify required assets/output; durably flush all required asset/output bytes and staging entries under the common contract; atomically write/fsync the staging manifest; commit publication intent to SQLite | Incomplete staging stays resumable. Database intent alone is not a completed generation. |
| 2. Installed | Durably install staging as an immutable generation on the same filesystem, including required directory flushes | Inspect matching intent/generation ID and hashes. A valid installed generation is adopted into the ledger even if step 3 was not committed. Invalid/incomplete artifacts are quarantined. |
| 3. Available | Commit the installed generation and its asset references in SQLite | Database availability does not yet make it CURRENT. Reconcile the intended pointer transition. |
| 4. Current | Recheck expected prior CURRENT; durably replace CURRENT and fsync its parent directory under the common contract | A valid pointer and validated manifest establish current publication even if the job completion transaction did not happen. Never repoint CURRENT backward over a different later generation. |
| 5. Finalized | Commit published/job-complete status and release temporary reservations | Repeating finalization is safe. A successful published result is not downloaded or encoded again. |

A validated immutable generation establishes captured artifact facts; CURRENT establishes the user's active generation; SQLite establishes job intent/history. A database row cannot override a missing/corrupt artifact. Recovery may finish a recorded interrupted pointer transition only when CURRENT still equals the intent's prior value (or was already set to the target). If a different valid generation is current, retain the candidate as an available noncurrent generation, mark that publication intent Conflict/terminal, release its active-publication slot, and report the conflict rather than guessing. The prior successfully current fallback remains the fallback; this candidate does not replace it.

If CURRENT is missing or malformed, do not automatically select the newest directory by timestamp. Recover from a known committed pointer intent/previous value when unambiguous; otherwise report repair-required while leaving all generations intact. If SQLite is lost/corrupt, reconstruct published inventory from validated manifests and CURRENT, disable cleanup until reconciliation succeeds, and require a new explicit selection to recreate missing pending jobs. Orphaned valid generations are preserved and reported; unrecognized data is not garbage-collected merely because SQLite lacks a row.

## Portable export and offline behavior

Representations are explicit:

- Managed generation: references content-addressed assets inside a backup root and requires that root for asset resolution; it does not require SQLite for verification.
- Export bundle: a self-contained directory with a versioned manifest, ordered original chapter files under relative paths, captured descriptive metadata, exact cover bytes/selection, build configuration/provenance, and the M4B. It has no database, absolute paths, root-store references, or credentials.

Export copies bytes (no cross-root hard links), hashes the copies, writes its manifest last, verifies the complete bundle, then durably installs the sibling temporary directory into a previously nonexistent destination using the common file/directory-flush contract. It never merges into an existing bundle. Hold source read ownership until copies are complete so cleanup cannot remove referenced assets. Failed exports remain clearly temporary and are not published.

Every manifest has an explicit representation/schema version. Resolve only allowlisted relative paths within the expected root/bundle; reject traversal and symlink escapes. `verify PATH` can consume either a managed generation (with its root) or an export bundle, without SQLite. `build --from-export PATH --root NEW_ROOT` verifies and imports the bundle into a newly owned managed root and publishes a new generation; it does not modify the bundle or require login. Imported checksums/identities are retained and revalidated.

Acceptance: export one generation, move it to a clean directory, make the original root/database unavailable, then verify and rebuild it offline. The result preserves source identities/hashes, chapter order/labels, descriptive metadata, cover, and declared encoding settings, while recording the new build/tool provenance.

## Typed outcomes and cancellation

Use fixed job kinds and a small closed set of outcomes, not a generic workflow engine. Successful outcomes include `ValidatedBookSnapshot`, `VerifiedSourceAsset`, `VerifiedArtwork`, `ValidatedAudiobook`, and `PublishedGeneration`; their constructors require the corresponding validation evidence.

| Outcome | Scope and scheduler action |
| --- | --- |
| RetryableTransfer | Complete-operation retry within one attempt budget; rate/backoff policy applies |
| AuthenticationRequired | Authenticated provider session failure; stop new authenticated network jobs across the batch, preserve results, and require credentials on resume |
| UnavailableContent / InvalidMedia / SourceChanged | Fail or pause the affected title; continue independent titles |
| ArtworkFailure | A title dependency failure; a 401/403 from a public artwork host is not a library-session failure |
| ProviderSchemaChanged | Stop provider-dependent admission; preserve already validated work and report required adapter repair |
| BlockedCapacity | Release reservations; run other eligible work, then report a resumable capacity block if nothing can relieve it |
| RootStorageFailure / IntegrityFailure | Stop mutations/publication for the affected root and require repair; do not reinterpret corruption as an ordinary retry |
| PersistentNetworkFailure | Open a batch network circuit after the complete-operation retry budget for provider-wide connection failure, sustained 429, or service 5xx exhaustion; preserve resumable work and avoid hammering endpoints |

Classify failures using operation context, not status code alone: source-specific 404 is unavailable content; media 403 refreshes compatible URLs once before deciding source availability/session status through the provider. Public artwork failures do not trip authenticated-session state. Independent offline work may finish after network admission stops.

On first Ctrl-C, stop admitting all jobs, cancel active HTTP reads cooperatively at bounded read/timeouts, signal FFmpeg process groups to terminate, wait a bounded grace period (initially 10 seconds), then kill and reap remaining children. Verified/installable results can be recorded; incomplete outputs remain unpublished. Workers cannot install assets directly: only the owning coordinator accepts results and mutates the shared store/publication state. Release root ownership only after workers/processes can no longer mutate it. A second interrupt escalates termination but never publishes partial work.

For owner SIGKILL/crash, child processes write only into operation-specific scratch directories, never the asset store or CURRENT. On startup, freeze/reconcile abandoned scratch before reuse. Record child identity with process start identity, not PID alone, to avoid killing an unrelated reused PID. Do not reuse an old scratch path; if a child cannot be conclusively stopped, quarantine and leave its scratch pinned/untouched until it is safe to reclaim. A live unknown orphan may still grow scratch and consume CPU: retain conservative CPU/process and worst-case remaining disk reservations for it, not merely its current byte count. If those bounds cannot be established, block affected root mutation/admission and require operator resolution rather than assuming resources were released. Read-only inspection may still report the condition safely. No new run may treat an orphan's output as verified merely because a file exists.

## Validation before delivery

- Provider contracts: strict schemas, split Next.js records, malformed/unresolved library records, pinned selection, and honest completeness reporting.
- Network contracts: credential isolation and redirect stripping; request and bandwidth pacing; numeric and HTTP-date Retry-After; whole-transfer retries; permanent errors; bounded attempt counts; interruption/cancellation.
- Scheduler tests: dependency ordering, bounded concurrency, aggregate CPU limits, queue fairness, capacity deadlock prevention, unknown-size limits, terminal space blocks, reservation reconstruction, cancellation/process reaping, and operation-context batch stop/continue behavior.
- Storage/recovery tests: interruption after every asset-adoption/publication step; duplicate checksum installation; preserved provider associations; normalization-cache invalidation; file/directory flush failure; missing/corrupt CURRENT/database; orphaned artifacts; source revisions versus labels; URL refresh against frozen chapter sets; exclusive root ownership; checksum failures; corrupt pending state; and preservation of prior generations.
- Retention/export tests: shared asset reference accounting, resumable/abandoned/in-flight references, dry-run accuracy, no deletion of retained originals, traversal/symlink rejection, and moved self-contained bundles verified/rebuilt with no original root, SQLite, or login.
- Real FFmpeg integration: distinct synthetic chapters, actual artwork, escaped titles, AAC/M4B output, exact chapter order/timing, tags, full decoding, offline verification/rebuild, and bounded handling of many inputs.
- Run the CLI locally and package the application with documentation and tests. New purchased audio downloads are not required for testing. Confirm the original script's SHA-256 remains unchanged.

## Open implementation decisions

Implementation selected HTTPX 0.28.1 with a locked environment and completed the authorized audio spike. The implementation uses sequential normalized PCM streams feeding one AAC encoder, with no PCM scratch disk. Resource thresholds remain configurable defaults. Broader Linux, natural-speech, long-book, and live-provider qualification remain practical follow-up checks, not claims established by generated fixtures. See VALIDATION.md for exact evidence.

## Documentation references

- Python filesystem durability and replacement: https://docs.python.org/3.11/library/os.html
- ffprobe structured inspection: https://ffmpeg.org/ffprobe.html
- FFmpeg metadata/chapter format: https://ffmpeg.org/ffmpeg-formats.html#Metadata

Original script SHA-256 before this work: `8b1a97bc10792228d950b91f59855733fb44b076480e9127fa1db4c295e57bfa`.


## Implemented optional desktop interface

Version 0.2.0 adds an optional native Qt/PySide6 interface, chosen by the user. `gui.py` owns widgets and polling, while `desktop.py` runs one asynchronous foreground operation through the existing service/store/provider/audio interfaces. `locations.py` shares manifest ownership rules with the CLI. Internal backup work retains the scheduler's bounded concurrency. GUI dependencies are isolated in the `gui` extra; the CLI remains usable without Qt. GUI preferences are saved in OS app-data and the session cookie is stored separately in the OS credential store. Destructive cleanup/abandon remain CLI-only; no web server was introduced.

## Simplification decisions — November 24, 2026

- `BackupLayout` is the sole layout definition. Store construction accepts a download folder; interpreting a storage root is explicit through `Store.from_storage`. Manifest ownership and the GUI use the same layout helper.
- Removed old table-width conversions, their layout-version marker, schema 1/2 acceptance, and missing-reuse-table fallback. Pending graph dependency updates remain because interrupted current-version runs need them.
- `FileChecks` shares checksums for files with unchanged device/inode/size/mtime/ctime during one ownership scope, including verification workers. Clear it at both boundaries. Explicit Verify remains independent and deep; completed reuse/resume uses checksum evidence from prior validation instead of repeated decoding.
- The visible-copy reservation and copy writer use the same hidden staging directory, so reservations shrink as the file grows.
- The measurement identity includes relevant FFmpeg audio-library versions and normalization settings. Full FFmpeg/ffprobe output is recorded separately as provenance for new builds.
- GUI/background exception boundaries distinguish expected errors from unexpected programming failures. Unexpected failures retain payload-free stack locations in terminal diagnostics.


## Maintainable implementation and unified Library (2026-11-25)

- One Library view owns selection, local file status, continuation, and open/verify actions. The GUI has no Resume/Completed tabs or export action; verified named M4Bs already appear in the download folder. Advanced portable-bundle operations remain CLI utilities.
- Startup waits for remembered settings before reading the selected folder in the background. A credential-free saved catalog restores purchased titles; hidden run/generation records reconcile unfinished and downloaded books. Refresh Library fetches and caches the website catalog, bound to a session fingerprint. Changing folders reloads local information.
- `gui.py` coordinates status, preferences, and shutdown; `gui_library.py` owns the library widgets; `qt_progress.py` owns progress display and the documented Cocoa checkbox workaround. `inventory.py` reconciles filesystem and run state.
- `stages.py` defines stage lanes, captions, priority, and task-count scope once. `service.py` has explicit run-session and worker-result objects and separates scheduler preparation, collection, admission, publication, and cleanup. `records.py` describes persisted manifest structure.
- `filesystem.py` owns durable writes and checksum evidence; `manifests.py` owns manifest validation/resolution; `bundles.py` owns portable bundle copying. `storage.py` keeps database transactions, asset capture, and publication/recovery.
- Completion records distinguish output built by the current run from a wholly reused earlier audiobook. Partial-source reuse followed by building is Completed. Recovery preserves this distinction using the generation's origin run.
- Book snapshots retain optional season and ordinal. New M4Bs embed `Series - Season N` in the standard `show` tag and the ordinal in `episode_id`, as read by Audiobookshelf's prober. Old frozen snapshots remain readable and comparable; existing downloads are not automatically rewritten.
- Project source now lives at `/Users/mtvjr/source/soundbooth-backup`, separate from the user's download folder and OS app-data. The legacy downloader remains untouched.

Saved purchases are published to the Library before backup-file reconciliation, so slow or failed verification cannot hide unbacked seasons. Progress-cell bars and counters are transient during backup/resume, retained only for failed rows after the operation. Status captions remain visible. Backup settings uses a native disclosure button, whose checked state controls expansion only.


## Automatic previews, transfer priority, and cache lifecycle (2026-11-25)

A dedicated preview worker scans all purchases automatically, first using persistent metadata/covers or completed-generation metadata, then fetching missing details. It shares TransferQueue with all GUI network clients. The queue is reentrant for source-URL renewal and enforces one complete transfer task at a time with shared request pacing. Highlighted metadata/cover work ranks ahead of queued backup transfers; bulk preview scanning ranks after backups. Active tasks are not interrupted by row changes. Verification and encoding retain their independent lanes. Preview activity does not take the foreground busy slot.

PreviewCache stores validated descriptive Book snapshots, matching LibraryEntry data, and checksummed cover bytes under .soundbooth/previews. It never stores cookies or signed stream URLs. Missing covers retain usable book metadata. An individual unavailable preview does not fail a backup. In-memory previews remain bounded, with the highlighted row pinned. Root changes and refresh invalidate scan identity; foreground file-removal operations pause scanning after its current task finishes.

Season rows expose their distinct authors. Delete Selected confirms and removes checked books' generated downloads, source captures, and unfinished work while retaining purchased-library entries and cached previews. Clear cache removes staging and chapter bytes for completed books, preserving covers, metadata, finished M4Bs, and source bytes needed by unfinished work.

Cleanup is a final counted per-book task after publication (also on completed-generation reuse). It removes that run/book's scratch and reclaims chapter objects not needed by unfinished books. It cannot delete other books' working files. Cleanup failures retain finished M4Bs, finish with a failed status, and leave cleanup resumable without another download/encode. Reuse verifies the finished M4B and metadata compatibility independently of missing source bytes. GUI/CLI Verify performs full M4B decoding and validates captured chapter timings, metadata, duration, and embedded art; full archive/export/rebuild utilities require source assets to still exist.

AAC output policy is unchanged in this phase. Safari inspection found a 192 kbps/48 kHz MP3 source; requesting 128k or 320k returned the same length and identical sampled 8 KiB, still 192 kbps. A stream-copy experiment demonstrated that FFmpeg's current ipod muxer rejects MP3, while generic MP4 accepts it but naive concatenation retains extra encoder padding. A source-preserving output needs separate timing and playback qualification before implementation.


## Action scope and selected layout (2026-11-25)

Implemented the user's Option 2: Open folder and Clear cache live beside the backup-folder field; the bottom row contains only Continue unfinished, Verify, Delete Selected, and Back up selected. A checked count makes the action target explicit. Highlighting controls the metadata sidebar, including its relocated Open audiobook button, which opens just the displayed book.

Verify captures checked downloaded books as a batch, reports per-book progress, continues after a book-specific failure, and supports cancellation between/within files. Checked entries without downloads are skipped and summarized. Filtering does not change checked targets. Continue unfinished operates only on checked unfinished books, deduplicates their saved runs, and preserves each run's frozen settings and captures. When only part of a frozen run is checked, storage partitions it into checked and remaining saved runs, copies verified captures/completion references, moves working directories, and retires the original batch. Unchecked unfinished work and failed Cleanup tasks remain recoverable; already completed remaining groups are marked Published.


## Unified backup and explicit replacement preflight (2026-11-25)

Removed Continue unfinished, the GUI bitrate control, and Refresh cached sources. The split backup control uses a standard primary button with an independently enabled native menu button. Its main action resumes unfinished checked work and starts new checked downloads, skipping complete files; its Replace Backups menu entry confirms replacement of every checked book, including completed files. Verify requires both a downloaded audiobook and its manifest. Open audiobook remains scoped to the metadata panel.

One-time skip-cover and replacement/refresh choices are runtime inputs and are omitted from serialized Options. Captured encoding/resource facts and frozen output requirements remain available for verification and recovery. Transfer pacing remains live NetworkSettings. Skip cover art resets after starting the action. New split runs do not copy retired option flags.

A counted optional CLEAR_CACHE job gates FETCH for each replacement (and for the CLI refresh-sources operation). Replacement clears the checked book's old outputs and audio captures while preserving the new run's snapshot, work graph, and unrelated books. The source-refresh CLI path preserves the old completed file until publication. Metadata and cover previews are retained; a completed-generation identity invalidates stale preview content after a replacement succeeds. Existing clear tasks supply the fresh-input policy; no refresh flag is restored or copied onto later tasks. Ledger recovery retains successful clear tasks and only retries unfinished ones. Splitting a run preserves clear-task identity/state/results as well as cleanup state. Cache mutations wait for the current preview task, then let automatic/manual previews resume.

Native control follow-up (2026-11-25): a single QToolButton/MenuButtonPopup and QAction replaces the two-widget assembly. Keep the default action disabled when ineligible while allowing the enabled replacement menu. Downloads have display priority over chapter/cover verification; worker scheduling is unchanged. Sort only displayed groups by show/season, preserving book and catalog order.

## UX clarity plan — implemented (2026-11-25)

The user authorized implementation after the baseline commit. The UX changes below are implemented as uncommitted working-tree changes. The standing instruction in AGENTS.md requires explicit user authorization before any Git commit.

### Agreed terminology

Use **Backup** for the overall workflow, consistent with the app's purpose of preserving purchased audiobooks:

- Primary action: **Back up selected**.
- Destination: **Backup folder**.
- Settings disclosure: **Backup settings**; tooltip: **Edit backup settings**.
- Keep **Downloading** for the audio-transfer step. Other steps retain their specific status names, such as Checking, Encoding, Saving, and Cleaning up.
- Review related UI text and tooltips for this distinction. Refer to downloading when describing an actual transfer, rather than replacing every occurrence mechanically. Do not rename code, storage formats, or API concepts merely to change visible wording.

This supersedes the review's suggestion to prefer Download throughout the UI. Consistency is the objective; Backup is the chosen workflow vocabulary.

### Other UX recommendations

The user authorized the following UX changes as part of implementing this plan.

| Priority | Proposed change | Intended behavior |
| --- | --- | --- |
| High | Collapse routine logs behind **Activity**. | Keep the everyday view focused on books and actions. Keep a concise failure summary visible and make the relevant activity details easy to open; routine log lines should not expand the panel. Use a standard Qt disclosure and retain access to the full recent log. |
| High | Give the sidebar a reading order instead of a metadata dump. | Lead with the book heading, cover, author, duration, description, and chapters. Put technical identifiers and secondary metadata in an expandable details section. Avoid repeating the title immediately under its heading. Preserve access to all existing metadata and keep Open audiobook scoped to the displayed book. |
| Medium | Place the selection count beside the batch actions. | Use concise text such as **2 selected** directly beside Verify, Delete Selected, and Back up selected. Checkboxes remain the sole batch targets; the highlighted row controls the sidebar. Keep the existing eligibility rules and clarify that edits during a run affect the next action. |
| Medium | Shorten the group title to **Season 1**. | The adjacent Series cell already supplies the series name, season, and episode ranges. Retain the group author summary and an accessible name containing enough series/season context. Keep current grouping, ordering, checkbox behavior, and progress aggregation. |
| Medium | Display **—** for unavailable duration and size. | Make missing values intentional rather than apparently broken. Explain unavailable values on hover without adding per-cell spinners. Retain current background metadata loading, actual finished-file sizes, and the indication that a partially known group duration is incomplete. |
| Medium | Reduce competing text emphasis. | Keep book titles prominent, use regular weight for repeated series names, and retain secondary styling for authors and season/episode details. Use Qt fonts and palette colors; preserve readable selection contrast and accessible text. |
| Low | Simplify the overall task counter. | Show **3 of 8 tasks** beside the existing overall bar instead of repeating completed and remaining counts. Preserve the current task-count meaning, error/cancellation states, and detailed progress tooltips. |

### Scope and validation criteria

- Review the proposed changes and settle any requested adjustments with the user.
- Keep the existing two-line rows, separate progress column, metadata scanning, and backup behavior. This phase concerns presentation and wording, not storage or scheduling changes.
- Use standard Qt controls, layouts, delegates, and accessibility roles. Do not introduce another custom-painted control workaround.
- Verify idle, active, mixed-selection, missing-metadata, and failure states, plus resizing and keyboard interaction. Ensure hidden/filtered selected books remain valid action targets.
- Preserve a Git baseline before implementation. Track source, tests, dependency definitions/lockfile, and sanitized documentation only; exclude account data and all real library metadata, including real book names, authors, and IDs. Use clearly synthetic examples and fixtures.

Implementation validation: idle, active/failure, expanded, and resized synthetic previews were inspected. Native checkbox/keyboard behavior, action scope, unavailable metrics, sidebar details, Activity disclosure, and task-counter regressions pass. See VALIDATION.md for check results. Changes remain uncommitted under the standing AGENTS.md instruction.

### Metadata inspector follow-up (2026-11-25)

The user requested a Finder-style inspector in place of the formatted text editors. This supersedes the expandable-details presentation above: use standard selectable Qt labels and label/value grids for Information, Description, Chapters, and Identifiers, in one scroll area. Remove the Details toggle and keep Open audiobook fixed outside the scrolling area. Preserve full metadata, plain-text rendering, keyboard copying, and cover decoding. No commits are authorized.

### Modeless utility windows (2026-11-25)

Replaced the inline settings and Activity disclosures with separate owned, modeless Qt windows. Their launch buttons are grouped at the left of the bottom global status row, distinct from the selected-book actions above. Reopening raises the same window. Settings has Apply/Cancel with draft edits separated from applied values, and is read-only during foreground work. Activity keeps the existing bounded, copyable log. Normal window geometry is stored in the existing app-data preferences; no backup choices or credentials are added to those geometry records. Closing either window leaves work running; closing the application closes both. Changes remain uncommitted.

### Second UX review implementation (2026-11-25)

Implemented reading-stable Activity updates, folder commit on editing completion or picker selection, filtered-selection counts, Apply dirty-state feedback, a conditional one-time cover-choice reminder, typed website-session rejection feedback, contextual empty-list pages, compact interactive column defaults, Download limit/Unlimited wording, action-specific destructive confirmations with Cancel as default, and left-aligned multiline chapter values. Filtering also clears the highlight when its row becomes hidden, keeping sidebar and highlight consistent. Existing Qt split-button rendering and live screen-reader qualification remain separate follow-up work; no new control-painting workaround was introduced. No commits are authorized.

## Backup order follows the library tree (2026-11-25)

Checked-book requests traverse the tree in displayed group and numeric episode order, including hidden/collapsed checked children, without changing the cached provider catalog. The desktop coordinator retains contiguous batches of fresh work or the same saved run, rather than globally putting saved runs ahead of fresh books. If the same saved run appears again later in the queue, locate its remaining child after the earlier split. Resume supplies an explicit runtime book order while retaining frozen inputs and persisted recovery data. Scheduler admission retains finalization priority, then follows submitted book order; later chapter/cover transfers wait for earlier transfer work, while verification/build lanes remain concurrent. Active work is not reordered by later checkbox or filter edits. Existing chapter order is unchanged. No commit is authorized.
