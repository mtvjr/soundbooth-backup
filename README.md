# Soundbooth Backup

Select titles from your Soundbooth library and create verified chaptered M4B audiobooks with metadata and cover art. Original chapter files are verified during the backup and reclaimed after the finished audiobook is safely published. This is a new application; it does not modify or migrate files produced by `download_soundbooth.py`.

Downloads run one at a time while source verification and M4B encoding can overlap. SQLite records resumable work, captured assets are checksummed, and completed audiobooks are published only after validation.

## Native Qt GUI

From this project directory:

```bash
uv run --locked --extra gui soundbooth-backup gui
```

From another directory, add `--project` followed by the path to this checkout.

The GUI uses **PySide6/Qt**, not a browser or local web server. The optional `gui` extra installs Qt Essentials (no WebEngine/browser modules); ordinary CLI commands do not need it. A pip installation can use `python -m pip install ".[gui]"` instead.

1. The library opens from saved information in the selected download folder, without contacting the website. All saved purchases appear, including seasons with no backups; audiobook-file verification runs afterward and cannot remove the saved purchase list if it fails. On the first run, a separate Connection Setup window opens with a scrollable guide. Sign in in your browser, copy the session-cookie value as instructed, paste it into Settings, and click Apply. Return to the library and click **Refresh Library** to fetch your purchases. A status line below the cookie updates on every edit: grey Cookie format looks valid means its format is valid; green Cookie verified means that cookie completed a successful library refresh in this app session. An empty field shows grey guidance. Invalid format or a known server rejection appears in red with the reason. Loading saved library metadata does not verify a cookie.
2. Choose the backup folder in Settings with the native folder picker or type a path, then click Apply. Unapplied edits do not change the active folder. Select titles using the checkboxes; filtering preserves selections, including hidden rows. **Select visible** adds matching titles; **Select none** clears all selections.
3. Click **Back up selected**. Request/bandwidth limits, verification, metadata, artwork, and M4B encoding run in the background. The tree remains available for browsing.
4. **Cancel** requests a safe stop; closing while busy offers to cancel and waits for workers before exiting.
5. **Back up selected** automatically continues checked unfinished books before starting new checked downloads. Completed books are skipped. Saved captures and work stay recoverable for unchecked books. Offline recovery needs no cookie; new downloads and online recovery need a valid session.
6. Check downloaded books and choose **Verify** to verify them as one batch. A failed book is reported and the remaining checked books are still verified. Highlighting controls the metadata panel; **Open audiobook** inside that panel opens only the displayed book. Finished M4Bs are already in your download folder; there is no separate export action in the GUI.

**Backup Settings…** in the File menu (application menu on macOS) opens a modeless settings window. The Library section contains the session cookie and backup folder. All settings remain drafts until Apply; Cancel or closing the window discards them. The Backup options section contains Include cover art, request spacing, and the download limit. A zero download limit is shown as Unlimited. Apply is enabled only when settings have changed. Invalid cookie or folder entries are reported beside their fields and prevent the whole draft from being applied. Credential-store errors appear beside the cookie; general saving errors appear inside Settings. Controls are read-only while a foreground operation is active. Include cover art is enabled by default. The choice is saved in application preferences and persists across backups and app restarts until changed and applied. Disabling it shows Cover art off beside the batch actions. It controls new backups; unfinished work retains its existing artwork policy. Completed-file metadata and the task plan still describe whether artwork belongs in that output. The GUI uses the validated default AAC conversion setting and has no bitrate control. Rates remain current runtime controls, outside saved backup settings.

The library tree groups books by series and season, sorted alphabetically by show and then season without regard to letter case. Books within a group sort numerically by episode, with specials and unnumbered books afterward. Expand or collapse a season using its disclosure arrow. Each series/season group remembers its expanded or collapsed state across library refreshes and app restarts; new groups start expanded. These view preferences are saved in OS app data. Native Qt checkboxes select individual books or a whole season; a partially selected season shows a partial check. A season checkbox includes all its books, even when some are filtered out. **Select visible** selects only matching books (including matches inside collapsed groups); **Select none** clears all selections. Checkboxes also work with the Space key. Groups are not sent to the downloader. Checked books are queued in the table’s displayed group/episode order, including filtered or collapsed books. This order is captured when Back up selected is pressed; later selection edits affect the next action. Fresh and unfinished books keep their positions instead of putting all recovery work first. Chapter and cover transfers for a later book wait for earlier books’ transfers, while verification and encoding retain their separate workers; completion times can differ from transfer order.

The Title column uses two lines: the title, then episode and author separated by a middle dot. Season groups show series and season on the first line, followed by a collapsed episode range and distinct authors on the second. There is no separate Series column. Square cover thumbnails appear beside titles, center-cropped without stretching; missing or invalid covers use a book icon. Season groups have no cover icons. Thumbnails reuse cached artwork, decode in a background worker, and refresh as automatic metadata loading completes. Backup Progress, Duration, and File Size remain separate columns. Rows have a uniform height calculated from font metrics; long lines are elided with complete text available in tooltips and the details pane. Accessible text includes the title, episode information, and authors. Missing values show an em dash; partially known group durations retain their lower-bound marker. The selected count sits next to the batch actions and includes a hidden count when filtering hides selected books. Overall progress reads “3 of 8 tasks” without repeating the remaining count.

The sidebar uses selectable label-and-value rows in Information, Description, Chapters, and Identifiers sections. All metadata shares one scroll area, without nested text editors or a Details toggle. Open audiobook stays fixed beneath the scrolling content. **Help → View Logs** opens a separate modeless log window. Failures remain visible in the main status area. The log follows new messages only when already at the bottom without a text selection; reading older messages preserves the current position and selection. Both windows remain single instances, remember size and position in app preferences, and can close independently without stopping backups. They use standard Qt controls and remain keyboard accessible.

Drag any column boundary or the divider beside the details sidebar to adjust widths; column widths are remembered. Hover over a cell to read its full text. Season rows list the distinct authors in that group. Metadata, ordered chapter lists, and covers are scanned automatically after the library loads, without selecting a row or starting a backup. Saved previews live under `.soundbooth/previews/<book-id>/`; downloaded-book metadata and disk caches are read before missing details are fetched. The in-memory cache is bounded to 16 books / 32 MiB, with the highlighted book retained. Restarting the application reuses previews from disk.

Highlighting a book prioritizes that book's metadata and cover above queued backup transfers. The current metadata task or transfer finishes first. All GUI network clients share one transfer queue and request-spacing history: selected previews have first priority, backup transfers second, automatic preview scanning third. Verification and encoding can run alongside that network work. Preview scanning does not disable the library or the backup controls, and does not download audio. Selection checkboxes choose targets for bottom-row actions independently of the highlighted preview. The bottom row contains Verify, Delete Selected, and the split Back up selected button. Open Downloads Folder and Clear Cache live in the File menu and apply to the entire chosen folder. Open audiobook belongs to the metadata panel and applies to its highlighted book. Actions skip checked books that have no applicable saved download or unfinished work; they never substitute the highlighted row.

**Back up selected** handles checked books without downloads and checked unfinished work, including failed Cleanup tasks. It resumes saved captures automatically; finished books are skipped. Offline-only recovery works without a cookie. **Delete Selected** is enabled only when a checked book has a downloaded audiobook, and skips checked books without downloads. Availability updates on checkbox changes and after operations finish.

**Delete Selected** acts on checked downloaded books and confirms the affected titles before removing their downloaded audiobooks, original captures, and unfinished work. Their purchased-library entries and cached descriptive metadata/cover previews remain. **Clear cache** removes temporary working files and original chapter bytes belonging to completed books. It keeps finished M4Bs, library metadata, covers, and source bytes still needed by unfinished work. Both actions wait for foreground work to stop and allow the current preview task to finish before deleting files.

The **Backup Progress** column shows completed steps/total steps for each book, plus a native icon and stage label. Hover over an indicator or bar to see all active work or the failure message. When work overlaps, the displayed stage prioritizes saving, final M4B validation, encoding, downloads, source/cover verification, then metadata; the final Cleanup stage has its own indicator. Queued, complete, failed, and cancelled work have separate indicators. The overall **X of Y tasks** bar sums the book counters independently of current checkboxes or filtering. Totals remain unknown while chapter metadata is being discovered. Steps count metadata, individual chapter and cover transfers/verifications, encoding, output validation, durable publication, and per-book cleanup. Accepted cached work counts too. These are task counts, not elapsed-time estimates; failures and cancellation leave unfinished tasks incomplete. Once a failed run stops, the counter explicitly says **Finished with failures** without counting unfinished tasks as completed. A failure in one book allows independent books to finish; an unsafe storage failure stops the run safely. Stopped runs remain resumable through Back up selected, and controls are re-enabled after workers exit.

Series/season groups roll up all participating books, including filtered or collapsed children. Any failure takes priority over active work; the hover text lists failed books first. Group rows do not add duplicate tasks to the overall counter. Book and group bars and step counts appear only for the active backup or a failed row. Once the run stops, successful rows retain their status text without a bar; failed rows keep their progress and error details. Browsing metadata later does not make old progress bars reappear.

A new backup verifies and reuses an existing completed backup when its metadata, source descriptors, artwork policy, and encoding settings match and the finished M4B still matches its recorded size and SHA-256. Original chapter bytes are not required for reuse, even after cache cleanup. It shows **Checking**, then **Reused** with an information icon, without downloading or encoding again. Continuing a partly finished book reports **Completed** after it builds; files previously built by that same run also remain **Completed**. Back up selected uses one native QToolButton in MenuButtonPopup mode with a QAction for its primary command. The primary action is disabled when no checked book needs backup, while the native menu remains available for replacement. The arrow beside Back up selected remains available for downloaded checked books. Choose **Replace Backups 🗑️** to confirm a fresh replacement of all checked books, including completed ones. Each replacement starts with a counted Clear cache task before Fetch metadata; it removes that book’s existing generated files and audio cache while preserving library metadata, cover previews, and unrelated books. A completed clear task is retained across recovery and never reruns simply because the backup resumes. The replace/refresh request is not stored as a run setting. Existing files are removed before the new download succeeds, as the confirmation explains.

Choose **File → Backup Settings…** (the application menu on macOS) to edit the session cookie and backup folder; click Apply to activate and save changes. Cancel discards all edits. **Refresh Library** sits beside the library filter. **File → Open Downloads Folder** opens the current destination, and **File → Clear Cache** removes temporary data. **Help → Connection Setup…** and Settings’ **How to connect…** open the same modeless guide window. It has selectable, wrapping instructions in one scroll area, an Open Soundbooth button, and an Open Backup Settings button. Preferences opens Settings without changing its layout. The guide remembers its size and position and can stay open beside Settings and the browser. The app never collects a Soundbooth password. Settings and Refresh Library have platform keyboard shortcuts, with Ctrl+, and Ctrl+R fallbacks (Command on macOS).

The initial GUI download folder is `Soundbooth Theater` inside your OS-configured Downloads folder. The `.soundbooth` metadata folder uses the Windows Hidden attribute on Windows and its dot-prefixed name on macOS/Linux. Your selected folder and column widths are saved by Qt QSettings in `settings.ini` under the OS app-data directory: `~/Library/Application Support/Soundbooth Backup` on macOS, `%LOCALAPPDATA%/Soundbooth Backup` on Windows, or `$XDG_DATA_HOME/Soundbooth Backup` (normally `~/.local/share/Soundbooth Backup`) on Linux. `gui --root PATH` overrides the remembered folder. Window geometry is stored as native Qt byte arrays.

The GUI saves the session cookie separately in the OS credential store (macOS Keychain, Windows Credential Locker, or Linux Secret Service), under service **Soundbooth Backup**, account **session-token**. It never writes the cookie into settings files or the download folder. If credential storage is unavailable, a message explains that the session remains in memory only. Clear the cookie field to remove the saved cookie; incomplete/invalid edits do not overwrite a saved cookie. Your OS may ask to unlock or authorize credential-store access.

Refresh Library updates the cached purchase list in `.soundbooth/library.json`. It saves descriptive entries and a session fingerprint, never the cookie itself. Existing local backups remain discoverable without a saved catalog. If you replace the cookie, refresh the library before starting a new selection; continuation uses the frozen run. Foreground operations are serialized. The separate preview worker shares the paced network lane, while verification and encoding run concurrently.

Delete Selected and Clear cache are available in the GUI. Advanced run abandonment and retention-policy cleanup remain CLI operations. Launch it from the command line; standalone installers are not provided yet.

## Install and run on Windows, Linux, or macOS

Requires Python 3.11+, [uv](https://docs.astral.sh/uv/), and both `ffmpeg` and `ffprobe` on your PATH. Install FFmpeg through your preferred system package manager or distribution, then confirm `ffmpeg -version` and `ffprobe -version` work in the same terminal used to launch the application. The GUI also requires a desktop session. Linux credential persistence requires an available Secret Service; otherwise the cookie stays in memory.

Open a terminal in this checkout and run:

```sh
uv run --locked --extra gui soundbooth-backup gui
```

For a numbered library selection in the terminal:

```sh
uv run --locked --extra gui soundbooth-backup backup --clipboard --root "./backups"
```

The first run installs the locked dependencies. `--clipboard` uses Qt's system clipboard and requires the `gui` extra on all platforms. Without it, omit `--clipboard` for a hidden prompt, or set `SOUNDBOOTH_SESSION_TOKEN` in the process environment. Do not put credentials in command-line arguments. A CLI-only installation needs no Qt.

Alternatively, create a virtual environment with Python 3.11+ and run `python -m pip install ".[gui]"` inside it (`python -m pip install .` for CLI only). Then invoke `soundbooth-backup` directly. `python -m soundbooth_backup` is also supported.

Audiobook filenames and path components use pathvalidate’s universal filename rules; source-path containment and collision handling remain enforced by the application. Sizes and transfer rates use Qt’s locale-aware IEC formatter.

Domain values, provider responses, manifests, and resource/network limits use strict Pydantic validation. Domain models are immutable and use Pydantic’s standard validation and serialization APIs. Typed manifests validate nested books/assets/settings and their chapter, artwork, and fingerprint associations. Filesystem boundaries separately enforce owned paths and byte checksums. Provider fallbacks and stream locations are validated only when used.

File ownership uses Portalocker. Windows filesystem operations use pywin32, installed automatically only on Windows; the application does not maintain its own Windows C bindings.

Use a local backup filesystem. Native file locking protects ownership; finished files are moved into place without overwriting an existing destination. On Windows, publication uses write-through moves and flushed file contents; directory fsync is unavailable, so power-loss durability is not identical to Unix. Network shares and removable filesystems have not been qualified. The test workflow covers Windows, Linux, and macOS; a passing local Mac test run alone does not establish Windows/Linux support.

## Get the session token

This is a login session token, not an API key.

1. Sign in to Soundbooth in your browser and open its player.
2. Open your browser’s developer tools.
3. Find **Cookies → soundbooth.app** under **Storage** or **Application**, depending on your browser.
4. Copy the **Value** of `__Secure-authjs.session-token`, without its name or other cookies.
5. Run with `--clipboard` (with the `gui` extra installed), or paste the value into the GUI cookie field.

Keep the token private and clear the clipboard afterward. CLI tokens stay in memory; the GUI remembers its cookie in the OS credential store as described above. Tokens are excluded from catalogs, manifests, and the job database. Cross-host redirects and public artwork requests do not receive the session cookie.

An expired session requires a new token when resuming network work.

## Review and pin a selection

List titles without fetching audio or requiring FFmpeg:

```bash
uv run --locked --extra gui soundbooth-backup library --clipboard --save catalog.json
```

A catalog saves descriptive library entries and their stable IDs, without credentials or listening progress. The destination must not exist, so an earlier pinned catalog is not silently overwritten.

Download against those exact numbers:

```bash
uv run --locked --extra gui soundbooth-backup backup --clipboard --catalog catalog.json --select '1,3-5' --root "./backups"
```

Other explicit selections:

```bash
# Stable IDs; repeat --book for several titles.
uv run --locked --extra gui soundbooth-backup backup --clipboard --book BOOK_ID --book ANOTHER_BOOK_ID --root "./backups"

# Every title in this pinned catalog.
uv run --locked --extra gui soundbooth-backup backup --clipboard --catalog catalog.json --all --root "./backups"
```

The provider reads an undocumented player format. It rejects recognizable malformed or partial records, but reports overall library completeness as **unknown**. Check the displayed selection against your library; this is not a supported publisher export API.

## What a backup contains

Each book has one current M4B in the download folder and one `manifest.json` in its hidden book directory. No historical revisions or duplicate finished M4Bs are retained. The manifest records the book title, author, series, contributors, chapter order and labels, source identities and hashes, normalized frame counts, cover identity, and build settings/provenance. Fields are limited to what the provider exposes; missing credits or descriptions are not invented.

Original MP3 bytes and normalized JPEG artwork are stored by SHA-256 in the managed asset store. Books and unfinished runs may share captured assets. The M4B embeds title/author tags, contributor credits, cover art, and chapter markers. It uses a continuous AAC encode targeting 192 kbps, stereo, 48 kHz; this is lossy conversion. Original chapter bytes are reclaimed after successful publication.

Use `--bitrate 256` for another AAC target, `--no-cover` to explicitly omit artwork, or `--ffmpeg PATH --ffprobe PATH` for tools outside PATH. Supplied artwork that cannot be fetched/decoded prevents that title from publishing rather than silently disappearing.

A typical managed root:

```text
~/Downloads/Soundbooth Theater/   # or your selected folder
  Author - Book title.m4b         # verified, independent listening copy
  .soundbooth/                    # hidden application storage
    downloads.json               # current filenames linked to books by SHA-256
    state.sqlite3
    objects/<prefix>/<sha256>     # retained artwork and unfinished chapter cache
    previews/<book-id>/           # persistent metadata and cover previews
    library.json                 # all purchased titles, including unbacked seasons
    books/<book-id>/
      manifest.json              # current book metadata, hashes, and provenance
    staging/                     # pending/recoverable work
    adoptions/                   # crash-recovery journals
    publications/                # crash-recovery journals
```

Completed M4Bs appear directly in your selected folder after verification. Names use the metadata author and book title, with unsafe filename characters replaced. Existing unrelated or edited files are preserved; collisions receive a suffix. Publication moves the verified file into this folder; hidden storage keeps no second finished M4B. A replacement becomes current before the unchanged prior file is removed. Externally edited files are preserved.

On opening the app, changing download folders, refreshing the library, or beginning a backup, the app checks current backup metadata against the finished files by SHA-256 and size. Renaming an M4B within the folder (including changing extension capitalization) is supported: the app finds it by checksum and updates the hidden link. Missing or changed files are reported and can be downloaded again; there is no hidden recovery copy. Moving a file outside the chosen folder is treated as missing. Old managed revisions are not retained.

Your existing application directory was updated once during development. The app uses the new layout directly; it does not include an old-layout migration system. The legacy `download_soundbooth.py` directory is unaffected. Preferences remain in OS app data and the session stays in the OS credential store. Restart the app after updating.

The final **Cleanup** task removes temporary files for that book and reclaims its original chapter cache after publication. Cover art and descriptive/chapter metadata remain. Shared chapter bytes still needed by unfinished work are retained. Cleanup failure leaves the finished M4B intact and the run resumable; Back up selected retries unfinished cleanup without downloading or encoding again. Changing encoding settings after cleanup requires downloading the source chapters again. A visible M4B can be used directly in a listening library such as Audiobookshelf. New files embed the series/season as `show` (for example, `Example Series - Season 1`) and the book order as `episode_id`, both recognized by Audiobookshelf. Existing completed files are not automatically retagged; their frozen metadata stays unchanged. Preserve the entire selected folder, including `.soundbooth`, to preserve the saved library, metadata, covers, current M4Bs, and resumable work.

## Pacing, concurrency, and disk limits

Defaults:

- One network transfer at a time, at least two seconds between request starts, and a 2 MiB/s application bandwidth cap.
- One verification lane and one encoding lane, with single-threaded FFmpeg operations. A build has at most one encoder plus one active chapter decoder; audio is streamed without a full-book PCM scratch file.
- Three retries within one complete-transfer budget, including interrupted body reads and expired-location retries. Respect numeric/date `Retry-After`. Public artwork failures do not mean the login session expired.
- Four unverified chapters, a 512 MiB soft unverified backlog, a 2 GiB hard source-asset limit, and a 1 GiB free-space safety reserve. Known transfer lengths reserve their declared bytes before body reads; unknown lengths require the hard maximum to fit. One larger-than-soft-budget chapter is allowed while the backlog is empty.
- Scratch/output reservations and free-space checks run during online and offline encoding. These are cooperative application limits, not OS filesystem quotas; external disk users and storage hardware remain outside the application's control.

For slower transfers:

```bash
uv run --locked --extra gui soundbooth-backup backup --clipboard --root "./backups" --request-interval 5 --mib-per-second 1
```

Resource flags: `--max-asset-mib`, `--backlog-mib`, `--backlog-count`, and `--safety-mib`. Keep the safety reserve unless testing small isolated fixtures. If capacity cannot be freed by runnable work, the run exits resumably with a capacity explanation instead of waiting forever. Only one mutating application may own a root at a time; separate roots do not share one global rate limiter.

## Resume and captured-source policy

On failure, the application prints a run ID. Inspect runs and resume:

```bash
uv run --locked --extra gui soundbooth-backup status --root "./backups"
uv run --locked --extra gui soundbooth-backup resume --clipboard --root "./backups" --run RUN_ID
```

Status shows age and the bytes pinned by resumable work. Ctrl-C stops admission, cancels/reaps workers, and leaves completed backups available. Published titles in a partially successful run are verified and retained rather than rebuilt on resume. Verified sources and captured cover art are frozen per run, even if another backup later refreshes the same provider IDs.

Default reuse proves local bytes still match their capture baseline; it does **not** prove Soundbooth still serves identical bytes. If no trustworthy provider revision/checksum exists, upstream freshness is explicitly unknown. `backup --refresh-sources` captures sources again for a new run. Resuming that run reuses what that run already captured; it does not continually refresh completed transfers.

Changed chapter identities/order or known source descriptors during URL refresh pause the affected title rather than silently mixing content. When a new build is needed, changes to relevant decoder/resampler libraries or normalization settings require local remeasurement of original bytes. Completed, checksum-verified M4Bs remain reusable across tool updates; an unrelated build flag or ffprobe version change does not invalidate measurements.

## Verify, export, and rebuild offline

Verify a managed book directory or its manifest:

```bash
uv run --locked --extra gui soundbooth-backup verify "/path/to/downloads/.soundbooth/books/BOOK_ID/manifest.json"
```

Verify checks the finished M4B checksum, fully decodes its audio, and validates AAC format, embedded tags/artwork, chapter names/times, and duration against captured measurements. It does not need the original chapter cache. Full source verification is performed before a newly built M4B is published. A checksum protects against changes since capture, not independent publisher authenticity or malicious rewriting of both files and manifests.

Routine reuse checks saved checksums and metadata without decoding a completed book again. A single owned operation shares checksum results for unchanged files; edits invalidate those results, and the next operation starts fresh. **Verify** and the `verify` command still perform full decoding and structural validation. Newly built manifests preserve complete FFmpeg/ffprobe build information in `tools`, separately from the narrower audio-measurement identity.

Each chapter's decoded duration is compared with the provider's estimate. Differences up to and including 2 seconds are accepted silently; differences greater than 2 seconds but less than 60 seconds produce a warning in the progress log; differences of 60 seconds or more fail verification. This applies to both shorter and longer audio. Warnings include the chapter, expected duration, actual duration, and difference. Compiled M4B chapter boundaries and total duration use the measured audio timeline. The provider's original estimates remain in the manifest for provenance. Full decoding, transfer integrity, and the strict validation of the compiled M4B remain in place.

The advanced archive export/rebuild utilities below require original assets to still be present (for example, a previously saved full archive). Normal backups reclaim those assets during Cleanup, so their M4B is the portable listening file; exporting a full source bundle after cleanup is unavailable.

Export an existing full backup as a self-contained directory at a new destination:

```bash
uv run --locked --extra gui soundbooth-backup export --root "./backups" --book BOOK_ID --to /path/to/portable-book
```

Exports copy all referenced originals, cover art, M4B, metadata, and provenance, verify copied hashes, and install atomically without merging into an existing destination. Internal paths remain relative. Move the entire export directory as your portable backup.

Verify and rebuild a moved export without the original root/database or a Soundbooth login:

```bash
uv run --locked --extra gui soundbooth-backup verify /path/to/portable-book
uv run --locked --extra gui soundbooth-backup build --from-export /path/to/portable-book --root /path/to/new-managed-root
```

`build --from` also accepts a managed backup. It imports verified assets or reuses matching captures, then replaces the current backup. Failed offline builds use `resume --root ROOT --run RUN_ID` without a token. Keep the source bundle available until import/build has completed; a publication already finalized before interruption is recovered without needing the bundle again.

## Retention and cleanup

Per-book Cleanup automatically removes that book’s disposable working files and original chapter cache after its M4B is verified and published. Metadata, covers, completed M4Bs, and unfinished work’s required source bytes are retained. General cleanup reclaims unreferenced assets and ended runs’ staging. It preserves the current backup and source bytes pinned by unfinished work; there is no generation-retention policy.

```bash
uv run --locked --extra gui soundbooth-backup cleanup --root "./backups" --dry-run
uv run --locked --extra gui soundbooth-backup cleanup --root "./backups" --apply
```

To release abandoned work before explicit cleanup:

```bash
uv run --locked --extra gui soundbooth-backup abandon --root "./backups" --run RUN_ID
```

Abandonment releases resumability pins; it does not itself remove completed backups. Lost/corrupt database state is reconstructed conservatively from artifacts, and cleanup is disabled when lost pending references cannot be established safely. A busy inherited audio-writer lock blocks mutation until the old writer has stopped; do not bypass it by deleting the lock file.

## Development and validation

The GitHub Actions workflow in `.github/workflows/tests.yml` tests Python 3.12–3.15
on the latest GitHub-hosted Ubuntu, Windows, and macOS runner images, plus an
explicit macOS 26 runner for the minimum supported Mac version (Apple Silicon).
This produces 16 test jobs, plus one shared quality job and one package build job. The two Mac labels can temporarily resolve to the same
OS release; the explicit target preserves minimum-version coverage as latest advances. Actions
follow major release tags. Python patch versions, uv, and direct Python dependencies
are pinned. `uv.lock`
fixes transitive Python dependencies and artifact hashes; setuptools is pinned
separately in `[build-system]` for isolated builds. Development checks use the
locked `dev` dependency group, included by default by uv.

Runner labels follow GitHub’s latest OS images rather than immutable VM images,
and FFmpeg and native libraries installed through apt, Chocolatey, and Homebrew
still follow their package repositories. Their full dependency trees are not frozen.
The workflow prints FFmpeg/ffprobe versions for diagnosis. Python patch pins use
uv-managed interpreters across all platforms, avoiding Ubuntu-specific
`actions/setup-python` binary availability. Older Python branches may have newer
source-only security releases beyond the pinned patches.

Pull requests run the full workflow, including PRs targeting another branch in a
native stack. Pushes run it only on `main`, avoiding a second matrix for each PR
commit. Manual runs remain available. A newer run cancels the superseded run for
the same PR or branch. Each test job has a 20-minute execution limit; shared
quality and package jobs have 10-minute limits (runner queue time is separate).
Formatting, lint, and offline notice validation run once. Type checks remain in
the platform/Python matrix. The package job builds the source distribution and a
wheel, installs the wheel into a clean environment, checks dependencies, and
exercises the CLI and bundled resources outside the source checkout.

To update dependencies, edit the exact versions in `pyproject.toml`, run `uv lock`,
and validate the changes. Update Python patch versions, uv, and Action release tags
in the workflow separately. Run local checks with the same locked tools:

```bash
uv sync --locked --extra gui --group attributions
uv run --locked ruff format --check soundbooth_backup tests tools
uv run --locked ruff check --no-cache soundbooth_backup tests tools
uv run --locked --extra gui mypy --follow-imports=silent soundbooth_backup
```

```bash
uv run --locked python -m unittest discover -s tests -v

# Include native Qt regressions in a headless test run:
QT_QPA_PLATFORM=offscreen uv run --locked --extra gui python -m unittest discover -s tests -v
```

For a local run using the same Python selection as CI, set `UV_PYTHON` to a
matrix patch version and `UV_MANAGED_PYTHON=1` before the commands above; run
`uv python install` first. Use a separate `UV_PROJECT_ENVIRONMENT` for each
Python version to avoid replacing your development environment.

These commands execute repository code with your user permissions; a virtual
environment isolates packages, not access to files or credentials. Use a disposable
VM without credentials or personal-library mounts for untrusted code. Linux checks
can run in a disposable Linux VM/container, but Windows and macOS behavior requires
those operating systems. Local runs do not replace the hosted matrix.

Tests generate their own MP3/artwork fixtures and use mocked HTTP responses. They do not need your token or download purchased audio. The media tests need FFmpeg/ffprobe; inspect test skips if running without them.

See [AUDIO_SPIKE.md](AUDIO_SPIKE.md) for measured audio-pipeline evidence.

Unexpected programming failures show a short error and emit stack locations to the launching terminal. Diagnostics exclude exception payloads, local variables, and source text so they do not print session tokens or signed URLs. Expected operational errors retain their actionable messages.

The footer shows recent download throughput beside the overall task count, in KiB/s or MiB/s. It averages recent transferred bytes and hides when transfers are idle.

If recovery bookkeeping was lost, automatic cleanup remains disabled to protect unfinished work. After resolving any reported file transactions or damaged backup metadata, explicitly discard unfinished recovery state with:

```sh
uv run --locked soundbooth-backup reset-recovery --root /path/to/downloads --discard-unfinished
```

This abandons unfinished runs and releases cleanup protection. It does not delete completed audiobooks.

## Third-party notices

Choose **Help → Third-party notices…** for a searchable native window with Component and Version columns, upstream links, and full license/notice text. It reads offline resources and does not inspect the user's Python installation or fetch web pages. [Combined notices](soundbooth_backup/third_party/THIRD_PARTY_NOTICES.txt) are available separately.

For maintainers, regenerate or validate with:

```sh
uv run --locked --extra gui --group attributions tools/collect_attributions.py
uv run --locked --extra gui --group attributions tools/collect_attributions.py --check
uv run --locked --extra gui --group attributions tools/collect_attributions.py --validate
```

`python-licenses.json` is saved byte-for-byte from `pip-licenses`; its records are never rewritten or merged with manual metadata. Runtime dependencies are selected as inputs to the producer, including transitive dependencies and GUI extras, with installed versions checked against `uv.lock`. The integrity manifest and human-readable notices are separate derived views. Supplemental upstream documents and their provenance are recorded in `tools/attributions/sources.json`; they cannot override producer inventory fields. License texts retain their original contents.

Internal release review tracking lives only in `tools/attributions/review.json` and is not shipped or shown in the app or notices. `--release-check` checks that tracking separately. Packaging remains a separate step. Attribution does not choose the application's own license or replace applicable license obligations.

Episode descriptions use the player API when available. If it omits the description, the app reads the matching episode’s Synopsis from its public store page, verifies the episode ID and slug, and saves plain text. Store requests carry no session cookie. A missing or unavailable synopsis does not prevent an audio backup. Refresh Library retries blank descriptions; selecting a row does not trigger another lookup. Previously saved descriptions survive incomplete metadata responses. Refreshing details does not retag existing M4Bs; a later requested backup follows the normal metadata comparison and rebuild behavior.

Library operations use the displayed series/season/episode order by default. Automatic metadata loading follows that same order; highlighting a book prioritizes it after the current metadata task finishes. Checked backup, verification, deletion, and replacement requests retain tree order, including checked books hidden by filtering or collapsed groups. The saved catalog keeps the endpoint’s original order.
