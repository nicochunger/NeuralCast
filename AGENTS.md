# Repository Guidelines

## Start Here

- Work from the repository root and work directly on `main` unless the user explicitly asks for a branch.
- Treat station data, generated media, and live AzuraCast state on this VPS as operational data. Inspect the relevant pipeline before deleting files, running sync, or deploying.
- Preserve unrelated user changes in a dirty worktree.
- Prefer package entrypoints and code under `src/neuralcast/`; do not add root command shims.
- The supported station slugs are `neuralcast` and `neuralforge`. The CLI default is `neuralforge`.
- **Communication style:** Summarize changes at a product/behavior level—what changed, why it happened in plain terms, any trade-offs or caveats, and what was verified or deployed. Skip low-level implementation details (CSS class names, internal helper/function names, exact line-by-line mechanics) unless the user asks for them or a specific config/code detail is directly relevant to a decision or problem being discussed.

## Current Architecture

The project is package-first under `src/neuralcast/`:

- `cli/`: stable command entrypoints for playlist sync, new releases, host orchestration, schedule generation, and the admin API.
- `pipelines/station_sync/`: authoritative station playlist/media synchronization package.
- Every substantial pipeline lives in its own package directory. Module filenames name
  their responsibility (`service.py`, `storage.py`, `discovery.py`), without
  repeating the parent pipeline name.
- `pipelines/new_releases/`: Deezer-backed new-release discovery and playlist updates.
- `pipelines/host_orchestrator/`: AzuraCast queue inspection, story generation, TTS, upload, cleanup, and interrupting-request insertion.
- `pipelines/host_orchestrator/archetype_policies.py`: authoritative validation and resolution for reusable archetype profiles and per-channel overrides.
- `pipelines/schedule_generator/`: weekly AzuraCast schedule planning and application.
- `playlists/catalog.py`: authoritative playlist CSV parsing, round-tripping, deletion markers, YouTube overrides, and New Releases companion metadata. It does not own discovery, validation, audio processing, remote media synchronization, or release-selection policy.
- `playlists/library.py`: MP3/library reconciliation, filename sanitation, and deletion helpers.
- `audio/`: yt-dlp download, ID3 tagging, ReplayGain, and album-art handling.
- `metadata/`: album lookup, track resolution, and station metadata storage.
- `services/`: validation and AI/provider clients.
- `admin_api/`: authenticated HTTP API and disk-backed jobs for host/schedule operations plus read-only live station views.
- `assets/`: fallback images and story prompt/style assets.

Use `python -m neuralcast.cli.<command>` entrypoints; do not add repository-root command shims.

Station directories (`NeuralCast/` and `NeuralForge/`) contain:

- `playlists/`: CSV source of truth for station playlists.
- `songs/<playlist>/`: MP3 files mirrored per playlist.
- `metadata/`: New Releases metadata/artist caches and host/schedule runtime state.
- `tts_snippets/`: station-local scripted/generated drops.

Story assets shared by both stations live under `src/neuralcast/assets/stories/`. Host brands, locales, and channels are configured in `host_channels.json`; reusable archetype behavior is configured separately in `archetype_profiles.json`. Generated host snippets live under `src/neuralcast/assets/stories/snippets/<station>/<YYYY-MM-DD>/`. Do not move these paths; deployment and cleanup code depend on them.

## Installation and Tests

Editable/repository-layout installs are the supported runtime model:

```bash
python -m pip install -e .
python -m pip install -e '.[dev]'
```

Run the default offline suite with:

```bash
python -m pytest
```

`pyproject.toml` excludes `integration` and `live` tests by default. Only run those markers when the task requires external tools/services and the necessary credentials are available. Tests are organized under `tests/unit/`, `tests/boundary/`, and opt-in `tests/integration/`.

For CSV-only edits, also parse every changed CSV with Python's `csv` module or pandas and verify:

- every row has exactly the header's fields;
- every new row has `Validated=False`;
- commas and embedded quotes are correctly CSV-escaped;
- no unintended same-playlist artist/title duplicate was introduced.

Playlist sync `--dry-run` is read-only for station CSV, metadata, and media files,
but it still performs live provider lookups. Mock those boundaries in tests.

## Playlist CSV Contract

Before selecting songs or editing playlists, read the station's editorial definitions:
[NeuralCast](NeuralCast/playlist_descriptions.md) or
[NeuralForge](NeuralForge/playlist_descriptions.md).

Normal playlist rows use these logical fields:

```text
Artist,Title,Album,Year,Validated
```

Some existing files use `Artist,Title,Year,Album,Validated`. The catalog resolves columns by name, so preserve each file's existing header order rather than mechanically reordering it.

When editing playlists:

- Set `Validated` to `False` on every added or materially changed row. The resolver owns validation.
- Keep the displayed artist/title canonical because the pair is the song identity and becomes the MP3 filename.
- MP3 names are `Artist - Title.mp3`, with `/` and `\` replaced by spaces through `sanitize_filename_component`.
- Same-playlist identity is case-insensitive after trimming. Do not add the same artist/title pair twice.
- Cross-playlist repetition is allowed and intentional. The sync writes a station-level report to `<station>/duplicate_analysis.log`; do not “clean up” cross-playlist repeats unless asked.
- Preserve optional/extra CSV columns. `StationPlaylistCatalog` round-trips existing columns.
- Do not hand-edit generated `duplicate_analysis.log` files.

### CSV Rows and Existing MP3s Must Be Changed Together

The sync reconciles each `songs/<playlist>/` directory back into its CSV. If an MP3 remains after its CSV row is removed, `backfill_songs_from_library` can add the row back on the next run.

Therefore:

- When removing only a redundant spelling/version from one playlist, remove both that CSV row and its exact MP3 from that playlist directory.
- Leave MP3s and rows in other playlists untouched.
- Before deleting an MP3, verify that the retained duplicate exists and identify the exact filename being removed.
- Do not use `[DEL]` for a playlist-local cleanup when the artist/title should remain in another playlist; `[DEL]` is global within the station sync.

### `[DEL]` Global Deletion Marker

Prefix either the `Artist` or `Title` field with `[DEL]` to request deletion:

```csv
[DEL] Old Artist,Old Song,Old Album,1999,False
```

Actual behavior is broader than the row's source playlist:

- The catalog strips `[DEL]` and creates a deletion request for the artist/title identity.
- Before syncing individual playlists, the station sync collects all deletion requests globally.
- It deletes `Artist - Title.mp3` from every playlist directory under that station's `songs/` root.
- It removes the matching artist/title row from every loaded playlist, then drops the marker row when CSVs are saved.

Use `[DEL]` only when the recording should disappear from the entire station. Search all station playlists first. In `--dry-run`, matching deletions are reported without changing CSVs or MP3s.

For `New Releases.csv`, removals also clean matching entries from `metadata/New Releases.metadata.json`.

### Forced YouTube Replacement

To force a specific YouTube source, prefix the `Artist` field with a bracketed YouTube URL and keep the artist after it:

```csv
[https://youtu.be/VIDEO_ID] Artist,Title,Album,2024,False
```

Supported hosts are `youtube.com` and `youtu.be`. On a non-dry sync, the pipeline:

1. targets `songs/<playlist>/Artist - Title.mp3`;
2. renames an existing file to `.mp3.bak`;
3. downloads the exact URL with yt-dlp (no search fallback);
4. tags the replacement and reapplies art/ReplayGain;
5. deletes the backup and removes the bracketed URL from the CSV after success.

If replacement fails, the original backup is restored and the override remains available for retry. In `--dry-run`, the replacement is only reported and the URL remains in the CSV.

Use this syntax to replace a bad recording, live version, cover, or incorrect search result. Do not put the URL in `Title`, `Album`, or a separate invented column.

## Playlist Sync Commands and Side Effects

Preview planned playlist and media changes:

```bash
python -m neuralcast.cli.sync_playlists --station neuralcast --dry-run
```

Apply changes directly to the live AzuraCast media tree:

```bash
python -m neuralcast.cli.sync_playlists --station neuralcast
```

Playlist `--dry-run` performs the same inventory, validation, album lookup, tag
inspection, and action planning as apply mode, but it does not create directories,
write CSV/metadata/report files, rename or delete media, repair tags, apply
overrides, or download tracks. It can still make read-only network requests to
validation and metadata providers.

Normal apply mode executes the planned changes, including repair of mismatched
existing ID3 tags, album art, and ReplayGain.

`<station>/songs` is a symlink to that station's AzuraCast media directory. The VPS media tree is authoritative, so playlist sync writes and deletes operate on the live media files directly.

## New Releases and Station Metadata

Preview/apply with:

```bash
python -m neuralcast.cli.update_new_releases -s neuralcast --dry-run
python -m neuralcast.cli.update_new_releases -s neuralcast
```

New-release discovery is Deezer-backed and does not require Spotify credentials. Optional Spotify album-lookup fallbacks still use `SPOTIFY_CLIENT_ID` and `SPOTIFY_CLIENT_SECRET`.

Keep these station metadata files synchronized and committed when release data changes:

- `<station>/metadata/New Releases.metadata.json`
- `<station>/metadata/ArtistIDs.json`

The storage helpers may read legacy locations but canonical writes belong under `metadata/`. Do not delete that directory.

## Manual Podcast Episodes

For podcast requests, read [docs/episode_producer.md](docs/episode_producer.md) and
[episode_producer/AGENTS.md](src/neuralcast/pipelines/episode_producer/AGENTS.md).
Use `python -m neuralcast.cli.episode_producer`; domain code lives in
`pipelines/episode_producer/`. The main writing path is documented in
[docs/episode_editorial.md](docs/episode_editorial.md): discuss and approve the
concept and candidate-song brief, run `editorial` for Codex research/write, three
parallel focused reviews (Codex facts; Gemini narrative and voice), and one direct
Gemini content/delivery edit. Then obtain explicit owner approval of the
final Markdown manuscript with `approve-manuscript --hash MANUSCRIPT_HASH` before
`prepare`. Complete existing manual scripts use the same manuscript approval;
preparation no longer generates missing scripts. For a delivery-only revision of
an unpublished complete manuscript with an approved editorial brief, use
`delivery --feedback '...'`: one search-disabled pass saves before/after snapshots
and updates the plan and manuscript together. Default episode language is
Argentinian Spanish (`es-AR`) unless explicitly overridden. The owner chooses
NeuralForge or NeuralCast during concept building; ask if unspecified, resolve
its current Spanish channel, and pass the station explicitly to commands rather
than relying on the CLI default or a previous episode. Its opening must welcome newcomers to a
new episode of the configured brand's podcast, introduce the theme, and briefly
preview the journey in the host language. Follow the podcast guide at
`src/neuralcast/assets/stories/prompts/episode_editorial/writing_guide.md` for
writing guidance, including manually supplied scripts.

The standard episode structure is one continuous host passage per
music gap, alternating opening/song/bridge/song/closing. Keep host chapter titles
at most 40 characters. Rendering adds 1.5 seconds of silence before each host
passage; do not add a mandatory leading pause tag. Generated recordings,
approvals and published snapshots are immutable production data.

`prepare` renders and automatically uploads an unassigned AzuraCast file for
review. `publish --hash <reviewed-render-hash>` publishes the permanent website
podcast and Episode guide after explicit public-release approval. Respect
approvals already given in the session. Production is podcast-only; do not queue or schedule these recordings
through alternate tools as part of this workflow. Do not change live host cadence.

Preserve runtime receipts, including historical queue records, and resolve
uncertain uploads before retrying. Preserve and back up the published catalogue
and guide artwork under `runtime/episodes/catalogue/` with the referenced AzuraCast
MP3s. Apply new writing guidance to future productions, not existing published
audio. Station RSS feeds and cloud chapters are generated read-only from the
published catalogue. The private Episodes admin workspace and optional weekly
preparation from approved briefs are documented in [docs/episode_admin.md](docs/episode_admin.md).

## Host Orchestrator, Scheduler, and Admin API

Prefer module entrypoints for cron and other operational work in this VPS-resident checkout:

```bash
python -m neuralcast.cli.host_orchestrator --dry-run -s neuralforge
python -m neuralcast.cli.schedule_generator --dry-run -s neuralforge
python -m neuralcast.cli.admin_api
```

Host and schedule dry-runs still read live AzuraCast APIs and require valid credentials. Remove `--dry-run` only when uploads, queue changes, or schedule application are intended.

The host orchestrator uses prompts under `src/neuralcast/assets/stories/prompts/`, channel/locale definitions in `src/neuralcast/assets/stories/host_channels.json`, archetype policies in `src/neuralcast/assets/stories/archetype_profiles.json`, persistent style history at `src/neuralcast/assets/stories/style_history.json`, and generated snippets under `src/neuralcast/assets/stories/snippets/`. Keep `style_history.json` checked in and preserve generated snippet directories during deployment.

### Host Archetype Policy Configuration

Treat `archetype_profiles.json` as the source of truth for configurable host-archetype behavior. It owns:

- canonical news-topic IDs and their localized display labels;
- canonical concert-country codes, localized labels, and accepted aliases;
- reusable profiles and inheritance;
- song-spacing range, speaking deadline, and cooldown multiplier;
- enabled/automatic state, selection weight, cooldown, lead time, generation ranges, hook-free probability, and search behavior;
- news topic scope and freshness windows;
- concert country scope.

Channels select a combined cadence/archetype policy with `host_profile` in `host_channels.json`. Cadence (`wait_range_songs`, `speak_deadline_minutes`, `cooldown_multiplier`) inherits alongside archetype settings in `archetype_profiles.json`. Use `archetype_overrides` for channel-specific differences. List-valued settings use explicit `add`, `remove`, or `replace` operations; do not copy an entire inherited list merely to remove one item. Resolution order is root profile, inherited profile overrides, then channel overrides. Run one normal cron cycle per active channel every minute; the policy gates speaking. Profile edits reload between cycles and reconcile persisted timing automatically. Do not reintroduce separate cadence/archetype selectors or station-specific cadence constants in Python.

Use stable IDs in configuration and structured model metadata, not translated labels. News uses IDs such as `switzerland_general`; concerts use uppercase country codes such as `CH`. Localized labels belong in the catalogs in `archetype_profiles.json`. When adding a topic or country, add every required locale label and, for countries, unambiguous normalized aliases.

Do not reintroduce station- or language-specific topic/country constants in Python or hardcode geographic scope in prompt templates. Effective policy must flow through archetype selection, prompt construction, repair prompts, validation, state updates, and logging. Prompt instructions are not sufficient enforcement: generated news and concert metadata must be checked against the resolved channel policy.

Configuration loading is intentionally fail-fast. Preserve validation for unknown fields/IDs, inheritance cycles, invalid ranges, duplicate aliases, and empty effective topic/country lists. Add focused tests for profile inheritance, channel resolution, localized prompt rendering, and rejection of out-of-scope generated facts whenever this format changes. See `docs/host_channels.md` for examples.

### Host Profile System and Profile Changes

`host_channels.json` defines each channel's station, brand, locale, voice, and
selected `host_profile`. `archetype_profiles.json` defines reusable, inheritable
profiles that combine speaking cadence, enabled archetypes, cooldowns, and
content policy. Channel-specific `archetype_overrides` apply after inheritance.
Read the current definitions rather than assuming fixed values for a profile.
See `docs/host_channels.md` for the format and examples.

When the user asks to change a host profile:

1. Identify the target channel and requested profile. Resolve legacy station
   names through `legacy_station_channels`; do not change other language
   channels unless they are included in the request.
2. Set that channel's `host_profile` to the existing profile that matches the
   request. Preserve its other settings and channel overrides. For a new
   behavior, derive a reusable profile rather than modifying one shared by
   unrelated channels.
3. Validate the effective configuration offline using `get_channel_registry()`
   from `neuralcast.pipelines.host_orchestrator.channels`, and inspect the target
   channel's resolved cadence and archetype policy.
4. Report the selected profile and effective behavior. Valid configuration
   changes reload next cycle in cron and the admin API, without a restart.

Cron stays at one normal check per minute per active channel; the selected
profile controls speaking frequency. Profile changes automatically reconcile
saved timing while preserving history. Do not edit cron, add duplicate jobs,
or manually reset runtime state for a profile switch. Write complete JSON edits
atomically; invalid configuration fails fast.

The admin API requires `NEURALCAST_ADMIN_HTTP_TOKEN`; live station views also require `AZURACAST_BASE_URL` and `AZURACAST_API_KEY`. Its persistent jobs/logs live under `runtime/admin_http/`. The canonical service unit is `deployment/systemd/neuralcast-admin-api.service`.

## VPS-Resident Development and Media

This repository is the production and development workspace on the VPS at `/root/projects/NeuralCast`. Run tests, commit, and push from this checkout; do not treat another local checkout as a deployment source.

Keep all project-local operational state close to the checkout:

- `.env`: Git-ignored VPS secrets;
- `.venv/`: Git-ignored runtime environment;
- `runtime/admin_http/`: admin API jobs and job logs;
- `runtime/logs/`: scheduled-service logs;
- `NeuralCast/songs` and `NeuralForge/songs`: symlinks to their existing AzuraCast media roots.

AzuraCast's media directories are the only MP3 copies. Do not replace the `songs/` symlinks or introduce another media mirror. This checkout and its linked media tree are authoritative.

After a runtime code change, restart `neuralcast-admin-api` when applicable and verify `/healthz`. Cron-launched host/schedule commands load new code on their next invocation. See `deployment/INSTRUCTIONS.md` for the current service and cron layout.

### Companion Web App (`neuralcast.fm`)

The public Next.js frontend lives on this VPS at `/root/projects/neuralcast-web` (`master` branch) and is served directly from this host:

- Runtime service: `neuralcast-web.service` (`/etc/systemd/system/neuralcast-web.service`), binding Next.js production server to `127.0.0.1:3000` with `NODE_OPTIONS=--max-old-space-size=256` and `MemoryMax=384M`.
- Secrets: Git-ignored `/root/projects/neuralcast-web/.env.local` (`chmod 600`), including `NEXTAUTH_URL=https://neuralcast.fm` and `HOST_ADMIN_BASE_URL=https://neuralcast.duckdns.org/admin-http` (keep the public URL so listener audio and RSS links resolve externally).
- Public ingress: Cloudflare DNS and the `cloudflared` systemd service (`neuralcast-vps` tunnel) route `https://neuralcast.fm` and `https://www.neuralcast.fm` to `http://127.0.0.1:3000`.
- UI styling: Never add colored accent bars, stripes, or thick edge indicators on the left or top edge of cards, nav items, list rows, banners, or notices (`border-left`, `border-top`, `border-inline-start`, `border-block-start`, one-sided `box-shadow: inset`, or pseudo-element strips). Use uniform `1px` all-around borders and subtle tints instead.
- Deploy workflow: from `/root/projects/neuralcast-web`, run `npm run typecheck && npm run build`, restart `neuralcast-web.service`, verify `http://127.0.0.1:3000/` and `https://neuralcast.fm/`, and commit/push to `origin/master`.

## Environment and External Tools

Keep secrets out of Git. Relevant variables include:

- `AZURACAST_API_KEY`, `AZURACAST_BASE_URL`, `AZURACAST_STATION`
- `GEMINI_API_KEY`, optional `GEMINI_TEXT_MODEL` and `GEMINI_TTS_MODEL`
- optional `OPENAI_API_KEY`
- optional `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`
- `NEURALCAST_ADMIN_HTTP_TOKEN`, optional admin host/port settings
- `NC_YTDLP_COOKIES_FILE` or `NC_YTDLP_COOKIES_FROM_BROWSER` when YouTube requires authentication

Music workflows require yt-dlp, ffmpeg, and mp3gain. Album art and validation may require network access to MusicBrainz/provider APIs.

The fallback cover is `src/neuralcast/assets/images/Thumbnail_logo.png`. Keep that exact filename available if the image is customized.

## Coding and Review Conventions

- Prefer the smallest change that meets the requirement using the existing
  design. Add abstractions, modes, versioning, configuration, or compatibility
  machinery only for a demonstrated need. Check whether the existing code
  already handles the requested behavior before introducing a mechanism.
- Describe only the current system in code, comments, prompts, and documentation.
  Do not retain historical comparisons, superseded workflows, or alternate
  behavior modes merely to explain a change. Preserve generated artifacts and
  operational receipts as data without adding historical narratives to the code.
- Use Black-compatible formatting, 4-space indentation, and type hints for new Python code.
- Use snake_case for functions and PascalCase for classes/dataclasses.
- Keep domain behavior in the authoritative package module rather than compatibility shims.
- Preserve atomic catalog writes and companion-metadata cleanup when changing playlist persistence.
- Add focused unit tests for behavior changes and boundary tests when several internal modules interact.
- Mock external HTTP, subprocess, filesystem, and credential boundaries in the default test suite.
- Do not commit generated runtime logs, cache files, downloaded dependencies, or temporary lock artifacts created only by local tooling.

Commits use short imperative subjects. Keep feature/code work separate from unrelated station-data edits. Pull requests should summarize behavior, include reproducible test/manual evidence, and list new environment or deployment requirements.
