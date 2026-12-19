# Multilingual host channels

The host orchestrator separates four reusable configuration layers. Three live
in `src/neuralcast/assets/stories/host_channels.json`:

- a **brand** selects the shared catalog/metadata directory, cover art,
  and language-neutral personality;
- a **locale** selects output language, TTS guidance/voice, presentation labels,
  schedule phrases, and deterministic fallback copy;
- a **channel** selects the AzuraCast target station and combines one brand with
  one locale.

Host scripts, schedule presentation, song fun facts, and Gemini episode reviews
and editing share the `gemini-4-neon` text default from `services/ai_client.py`.
`GEMINI_TEXT_MODEL` overrides it globally; `SCHEDULE_PRESENTATION_MODEL` can
override schedule presentation separately.

All channels use the shared Gemini speech-model default,
`gemini-3.8-flash-lite-tts`, from `services/ai_client.py`. Episode narration,
direct speech synthesis, and the voice-creation CLI inherit the same default.
`GEMINI_TTS_MODEL` can override it globally; episode renders can select a model
explicitly with `--tts-model`. Channel voice identities and delivery instructions
are configured separately from the model.

Combined host behavior lives separately in
`src/neuralcast/assets/stories/archetype_profiles.json`. It defines shared
archetype defaults alongside flat, standalone profiles for song spacing,
speaking deadlines, cooldown multipliers, and per-profile archetype overrides.
News topics use stable IDs and concert countries use ISO-style codes; their
spoken labels are localized in the same file.

`neuralforge-fr` targets the AzuraCast station shortcode `neuralforge_fr`. It
reads NeuralForge playlists and metadata and uses NeuralForge's shared
AzuraCast media root; it does not create a second music catalog. Its locale uses
a complete French prompt pack and a natural Swiss Romand accent direction.

Both `neuralforge-fr` and `neuralcast-en` have `enabled: false` while their
streams are paused. Disabled channels retain voice, policy, state, and historical
metadata, but are omitted from admin host options and rejected for new host
jobs. The CLI skips them before making API calls. Scheduler mirrors also skip
disabled channels. Daily snippet retention still expires their old assets
through the media-owner station. To resume French, enable the AzuraCast stream,
set `enabled: true`, restore its commented cron entry, and restore its webapp
host option. The optional `enabled` field defaults to true and must be a boolean.

`neuralcast-en` remains configured for the retained AzuraCast station
`neuralcast_shared_media_test`, but that station and its cron cycle are disabled.

Run a French test cycle with:

```bash
python -m neuralcast.cli.host_orchestrator \
  --channel neuralforge-fr \
  --force-archetype back_sell \
  --min-listeners 0 \
  --dry-run
```

Remove `--dry-run` only when the generated segment should be uploaded and
queued. Legacy `-s neuralcast` and `-s neuralforge` commands remain supported
and resolve to their Spanish channels.

Each channel has isolated state, locks, logs, generated snippets, and remote
media prefixes. A channel using shared storage must set
`media_owner_station` (or an explicit `liquidsoap_media_root`) to the station
whose physical media directory Liquidsoap can read.

Channels select one `host_profile` from `archetype_profiles.json`. This combines
cadence and archetype policy without changing the brand, catalog, language,
voice, or target stream. The former separate `cadence_profile` and
`archetype_profile` configuration fields are rejected to prevent conflicting
selections.

## Switching host profiles

For `neuralcast-es` in `host_channels.json`, change only:

```json
"host_profile": "relaxed"
```

Use `"minimal"`, `"relaxed"`, `"normal"`, or `"frequent"`. All four profiles are reusable
across channels:

| Profile | Song target | Speaking deadline | Cooldown multiplier | Archetypes |
| --- | --- | --- | --- | --- |
| `minimal` | 12–20 | 180 minutes | 3.0 | Disables short story, album spotlight, era snapshot, deep dive, news, concert check |
| `relaxed` | 7–12 | 120 minutes | 2.0 | Disables deep dive, era snapshot, concert check, album spotlight |
| `normal` | 4–8 | 75 minutes | 1.5 | All enabled |
| `frequent` | 2–5 | 45 minutes | 1.0 | All enabled |

One normal cron check runs every minute per active channel, in either mode.
It also handles scheduled block intros; no extra intro-only job is needed.
Song target OR speaking deadline opens the ordinary cadence gate. Deadlines
are eligibility thresholds, not guaranteed airtimes: listeners, lead time,
cooldowns, and queue conditions can still prevent generation. Block intros
are an explicit exception to ordinary cadence.

Configuration is reloaded between cycles, including in the long-running admin
API. No cron edit or service restart is needed for a valid profile switch.
Invalid edits fail fast; write complete JSON files atomically. A running cycle
finishes using its already-resolved profile.

On a timing change, the saved song target is clamped into the new range and
the deadline is recomputed from the last successful insertion. Cooldowns are
recomputed from recorded per-archetype insertion times. Playback progress,
host memory, news deduplication, and prepared intros remain intact. Old state
without per-archetype timestamps retains its existing cooldown expirations
on first adoption because their original durations cannot be inferred safely.
Subsequent switches reconcile automatically, and the effective timing snapshot
is stored with channel state so repeated checks do not reset the wait.

Song counting currently observes changes in the playing artist/title; polling
every minute improves accuracy but can miss songs during downtime or count
consecutive identical recordings as one. Playback-history reconciliation is
not part of profile selection.

Every profile in `profiles` is flat and self-contained (no `extends`
inheritance), defining all three `cadence` fields (`wait_range_songs`,
`speak_deadline_minutes`, `cooldown_multiplier`) plus optional
`archetype_overrides`, for example:

```json
"normal": {
  "cadence": {
    "wait_range_songs": [4, 8],
    "speak_deadline_minutes": 75,
    "cooldown_multiplier": 1.5
  }
}
```

Bounds and deadline must be positive integers; multiplier must be finite and
nonnegative. Unknown fields and unknown profile references are rejected.
Channel topic/country overrides still apply after the selected profile, so a
frequency switch preserves explicit channel geographic restrictions.

## Policy format and precedence

The policy file has four top-level sections:

- `news_topics`: stable topic IDs with localized labels;
- `concert_countries`: uppercase country codes with localized labels and input
  aliases;
- `archetypes`: complete baseline definitions for every `Archetype`;
- `profiles`: flat cadence presets (`minimal`, `relaxed`, `normal`, `frequent`) with
  optional `archetype_overrides`.

At runtime the effective values are resolved in this order:

1. Shared top-level `archetypes` defaults.
2. The selected profile's `archetype_overrides`.
3. The selected channel's `archetype_overrides`.

An archetype policy can configure:

```json
{
  "enabled": true,
  "automatic": true,
  "weight": 0.15,
  "cooldown_seconds": 7200,
  "lead_time_seconds": 90,
  "temperature_range": [0.45, 0.85],
  "top_p_range": [0.88, 0.95],
  "hook_free_probability": 0.25,
  "search_enabled": true
}
```

The `news` archetype additionally owns `news.topic_ids`, `max_age_hours`, and
`preferred_max_age_hours`. The `concert_check` archetype additionally owns
`concert_check.country_codes`. These specialized lists are the only source for
the corresponding prompt and validation scope.

Use canonical identifiers in policy configuration and structured LLM metadata:

```json
{
  "topic_id": "switzerland_general",
  "country_code": "CH"
}
```

Human-readable `topic` and `country` values remain available for presentation,
but they do not define policy. Add translations to the catalogs instead of
placing translated strings in channel overrides.

For list overrides, `replace` cannot be combined with `add` or `remove` in the
same object. An override may not resolve to an empty topic or country list.

A channel can then apply narrow `archetype_overrides` without copying an entire
profile. List-valued settings support `add`, `remove`, or `replace`. For example:

```json
{
  "host_profile": "frequent",
  "archetype_overrides": {
    "news": {
      "news": {
        "topics": {"remove": ["argentina_politics_general"]}
      }
    },
    "concert_check": {
      "concert_check": {
        "countries": {"replace": ["CH"]}
      }
    }
  }
}
```

This is the effective policy for `neuralforge-fr`: its news pool retains all
NeuralForge topics except Argentine political/general news, and its concert
check accepts Swiss dates only. `neuralforge-es` inherits the unmodified
NeuralForge profile and continues to cover both Argentina and Switzerland.

Configuration is validated at startup. Unknown archetypes, topic IDs, country
codes, fields, invalid numeric ranges, and empty effective topic/country lists
fail fast. The resolved channel policy is used by selection, prompt construction,
format repair, post-generation validation, and runtime logging, so a model
response outside the configured scope is rejected.

After changing either JSON file, run at least:

```bash
python -m json.tool src/neuralcast/assets/stories/archetype_profiles.json >/dev/null
python -m json.tool src/neuralcast/assets/stories/host_channels.json >/dev/null
python -m pytest tests/unit/neuralcast/pipelines/host_orchestrator
```

To add a language, add a locale entry, its complete prompt directory, and its TTS
instruction file, then add one or more channel entries that reference it. To add
another stream for an existing language, only a channel entry is required. Add a
new shared archetype policy only when several channels need the same behavior;
otherwise prefer a small channel override.

### Recently played recap

`recently_played` names two or three of the latest three songs, in retrospect.
It becomes eligible after at least four songs since the last host insertion,
provided the previous successfully published archetype was not `up_next_tease`.
These eligibility conditions apply only to automatic selection. Manual forcing
bypasses the song gap and previous-archetype restriction, and can use music
from before the last host snippet. It skips host snippets and recaps up to three
available songs, including just one when that is all that is known. Existing
lead-time safety checks still apply.

The base policy sets `min_songs_since_host: 4` and
`allow_after_up_next_tease: false`. Both fields are inherited and support scalar
channel overrides. Other archetypes default to zero and true respectively.
Automatic recaps require at least four verified songs, even if its configured
minimum is lower; raising the minimum requires that many verified history entries.

The now-playing song and AzuraCast song history establish the recent sequence.
The current song is included because the host is inserted after it finishes.
Only songs after the previous insertion's expected boundary are considered;
an encountered host snippet or malformed history stops the sequence. Missing
history or an unknown previous insertion boundary makes automatic recaps ineligible.
The generator receives only the latest three eligible songs, leaving the first
song of a four-song gap outside the recap, and receives no upcoming song names.
Prompts support the existing Spanish, English, and Swiss French locales.
