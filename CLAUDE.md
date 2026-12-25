# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Install dependencies
uv sync

# Run the application
uv run python -m navaar

# Run all tests
uv run pytest tests/ -v

# Run a single test file
uv run pytest tests/unit/test_identifier.py -v

# Run a single test by name
uv run pytest tests/unit/test_tg_to_yt.py -v -k "test_process_pending_no_tracks"

# Lint
uv run ruff check src/ tests/

# Docker build & run
docker compose -f deploy/docker-compose.yml build
docker compose -f deploy/docker-compose.yml up
```

## Architecture

Navaar is a fully async Python service that syncs music across three services: a Telegram channel, a YouTube Music playlist, and a Spotify playlist. Six sync directions run concurrently via asyncio. All components are wired together in `__main__.py`.

### Component Wiring

```
__main__.py
├── Settings (pydantic-settings, env prefix NAVAAR_)
├── Database (SQLAlchemy async + aiosqlite)
│   └── 3 Repositories: TrackRepository, SyncStateRepository, SyncLogRepository
├── External Clients
│   ├── YTMusicClient (YouTube Data API v3, OAuth token refresh)
│   ├── YTDownloader (yt-dlp via subprocess)
│   ├── SpotifyClient (spotipy, PKCE or OAuth) — conditional on playlist_id
│   └── TelegramClient (python-telegram-bot)
├── Sync Layer (dict-based, N-direction)
│   ├── TgToYtSync  → process_pending()      (push)
│   ├── YtToTgSync  → process_new_tracks()   (pull, snapshot diff)
│   ├── TgToSpSync  → process_pending()      (push)     ← conditional
│   ├── SpToTgSync  → process_new_tracks()   (pull)     ← conditional
│   ├── YtToSpSync  → process_pending()      (push)     ← conditional
│   ├── SpToYtSync  → process_pending()      (push)     ← conditional
│   └── SyncEngine  → runs N concurrent polling loops
├── NavaarBot (telegram command handlers + channel_post listener)
└── FastAPI Server (/healthz, /metrics, /api/*)
```

Startup order matters: DB → repositories → clients → sync modules → bot (then inject engine via `set_sync_engine()`) → API server. The bot and engine reference each other, so the engine is injected after bot construction.

Spotify is **enabled only when `NAVAAR_SPOTIFY_PLAYLIST_ID` is set**. Without it, only TG↔YT runs (2 directions). With it, all 6 directions are active.

### Sync Engine Model

`SyncEngine` accepts `sync_modules: dict[str, object]` and `intervals: dict[str, int]`. It introspects each module for either `process_pending()` (push-based) or `process_new_tracks()` (pull-based) and stores the callable in `_cycle_methods`.

`run()` launches one `_run_loop(direction, interval)` task per direction. Each loop:
1. Runs a cycle via the stored callable
2. Waits via `asyncio.wait(FIRST_COMPLETED)` on three events: shutdown, force-sync, or sleep timer
3. Loops until shutdown event is set

Force-sync from bot commands interrupts the sleep per-direction. Shutdown via SIGTERM/SIGINT sets the event and cancels tasks.

### Sync Module Patterns

The six sync modules are thin subclasses over two shared base classes. The concrete
modules (e.g. `tg_to_yt.py`) are ~20 lines: they set class attributes and wire clients.

**Push-based** (`process_pending()`): tg_to_yt, tg_to_sp, yt_to_sp, sp_to_yt
- `BasePushSync` (`sync/_base_push.py`) holds the whole flow. Per-service differences
  live in a `TargetAdapter` (`sync/_targets.py`: `YT_TARGET`/`SP_TARGET`) — match id/name
  keys, db field, no-match reason, search metrics. Subclasses set `direction`, `target`,
  and `identify_from_telegram` (tg_* download+identify the audio first).
- Fetch pending tracks from DB → identify/search → add to target service → mark synced/failed
- **Preset target id**: a pending row that already has the target's id (`yt_video_id` / `sp_track_id`)
  skips identification and search and is added as-is (a retry after the add itself failed, or an
  operator repair that resolved the song from its audio — re-reading a mislabeled file's tags would
  undo the fix, and YouTube allows only 100 searches/day). The playlist snapshot taken at cycle start
  is updated after each add, so two copies of a song in one cycle add the entry once.

**Pull-based** (`process_new_tracks()`): yt_to_tg, sp_to_tg
- `BasePullSync` (`sync/_base_pull.py`) holds the retry-then-snapshot-diff skeleton plus the
  shared `_download_and_upload()` (yt-dlp download → Telegram upload → mark synced). Subclasses
  implement `_retry_track`/`_sync_new` and set `snapshot_key`/`id_key`/`id_field`.
- Phase 1: retry previously failed tracks
- Phase 2: fetch playlist, diff against stored snapshot (in SyncState), process new IDs
- Snapshots stored as JSON in SyncState (`yt_playlist_snapshot`, `sp_playlist_snapshot`)
- **First observation** (snapshot key absent → `get_json` returns `None`, distinct from an
  empty `[]`) **seeds** the snapshot with the whole current playlist and processes nothing —
  otherwise every pre-existing track (e.g. when Spotify is first enabled on an already-populated
  playlist) would be treated as new and mass-uploaded into the channel.
- The snapshot **advances only for ids that reached the DB** (`has_track_for_direction` is true
  after the attempt): a new id whose `_sync_new` raised *before* creating its row is left out of
  the snapshot so the next cycle re-diffs and retries it, instead of being permanently and
  silently lost. Ids removed from the playlist naturally drop out.

**Blocking clients**: spotipy/ytmusic methods are synchronous; the base classes call them via
`asyncio.to_thread(...)` so a slow/backed-off external call can't stall the event loop (and the
other five loops, the bot, and `/healthz`).

**Download flows**: sp_to_tg and yt_to_tg both download audio via yt-dlp (YouTube). Spotify has no audio download API, so sp_to_tg searches YouTube for the same track and downloads from there. yt-dlp is invoked as `python -m yt_dlp` (via `sys.executable`) so it resolves regardless of PATH. `YTDownloader` re-encodes any file larger than `NAVAAR_TELEGRAM_MAX_UPLOAD_MB` (default 50, the Bot API limit) to a lower mp3 bitrate that fits, computed from the track duration via ffprobe — so long tracks still sync.

### Fan-Out Strategy

When a track arrives from any source, tracks are created for ALL other targets. The
secondary-target creation is centralized in `FanOut` (`sync/fanout.py`) with one consistent
dedup rule (`TrackRepository.has_track_for_direction`); the caller creates the primary/source
track (already deduped) itself:
- TG channel post → bot creates `tg_to_yt`, then `FanOut.from_telegram` → `tg_to_sp` (if SP enabled)
- YT playlist new track → `yt_to_tg` created, then `FanOut.from_youtube` → `yt_to_sp` (if SP enabled)
- SP playlist new track → `sp_to_tg` created, then `FanOut.from_spotify` → `sp_to_yt`

Cross-service dedup prevents loops: `has_track_for_direction` checks whether a track already
exists for the target direction keyed by the same external id before creating a fan-out row.

### Local Music Library

`LibrarySync` (`library/sync.py`) is a seventh engine loop (`direction = "library"`,
`process_pending()`), enabled when `NAVAAR_LIBRARY_DIR` is set. It mirrors **every song in the
channel** into that folder as a car-player-friendly MP3, and it is the single source for the
rest of the music stack: Navidrome (`deploy/k8s/navidrome.yaml`, https://music.aminsaedi.com),
Music Assistant on mx (NFS, read-only) and the car USB stick (`deploy/host/thinkcentre/`).

- **What's in it**: `TrackRepository.get_channel_tracks()` — rows with `tg_message_id` (exactly
  one per logical track: the channel audio message), excluding `duplicate`/`unsynced`, oldest
  first. `LibrarySync.plan()` drops the same song posted twice (same `yt_video_id` or same
  artist+title, case/space-insensitive), keeping the oldest.
- **Identity**: `str(tg_message_id)`, also written into each file as ID3 `TXXX:NAVAAR_ID`.
  State is `SyncState['library_manifest']`; if it is lost, existing files are *adopted* by
  that tag instead of re-downloaded. Unknown `.mp3` files in the folder are deleted — the
  folder is derived state.
- **Source**: the channel's own file via Bot API `getFile` when the row has `tg_file_id`
  (channel posts); YouTube via yt-dlp for bot uploads (yt→tg/sp→tg rows store no file id) and
  for files over the 20 MB `getFile` cap. The library uses its own `YTDownloader` with a 4 GB
  cap so nothing is down-encoded to fit Telegram's upload limit.
- **Format** (`library/audio.py`): MP3 sources are stream-copied, others encoded CBR
  `NAVAAR_LIBRARY_BITRATE_KBPS` (320). Tags rewritten as **ID3v2.3** + v1 (many head units can't
  read v2.4), album "Navaar"/compilation, ≤500 px square baseline-JPEG cover (embedded art,
  else the YouTube thumbnail). Names are `Artist - Title.mp3`, FAT32-safe (`library/naming.py`).
- **Atomicity**: built under `<dir>/.navaar-tmp/` and `os.replace`d into place; readers
  (Navidrome's watcher, NFS, rsync to the stick) never see partial files. `Navaar.m3u8`
  (UTF-8, relative paths, channel order) is rewritten only when it changes.
- **Failures**: per-song exponential backoff (5 min doubling to 1 day) recorded in the
  manifest; one bad song never blocks the others. `NAVAAR_LIBRARY_MAX_PER_CYCLE` (10) bounds a
  cycle so the first fill can't trip `/readyz` staleness. A missing library dir raises (→
  engine backoff + Telegram alert).
- **Bot**: `/library` (counts, size, failing songs), `/library sync` / `/sync library`.
- **Deployment**: hostPath `/home/amin/music/navaar` (type `Directory`; created by
  `deploy/host/thinkcentre/install.sh` owned by uid 1000, SELinux `container_file_t`) mounted at
  `/library`. The pod is already pinned to thinkcentre.

### Status Cards

`TrackCardService` (`telegram/cards.py`) replies, in the channel, to each track's audio
message with a live "status card": where it was first seen (TG/YT/SP), per-platform sync
status, and inline URL buttons to the YT Music / Spotify entries once they exist. The card
also shows the track duration, "added by …" (from a signed channel post's
`author_signature`), the failure reason on a failed target, a one-tap "🔄 Retry" button per
failed target (fires the admin-gated `retry_<id>` callback), and a "🎉 On all platforms"
line once every target service has the track.

- A *logical track* is the set of `Track` rows sharing the origin's external id
  (`TrackRepository.get_sibling_tracks` keys off the direction's source prefix). One card
  per logical track; its `tg_message_id` (the card reply) is stamped onto every sibling row
  via `set_card_message_id`, so any direction can find and edit the same card.
- The card is posted once (the bot on a channel post, or `_download_and_upload` once the
  TG upload creates the anchor message) and **edited in place** thereafter. Both sync base
  classes call `_emit_card(track_id)` after every terminal state, so all six directions
  refresh the same card. A per-logical-track `asyncio.Lock` prevents two concurrent loops
  double-posting the first card.
- Best-effort: `refresh()` swallows all its own exceptions and an "is not modified" edit is
  a no-op — a card failure can never break a sync.
- `/card [id]` (admin) posts/refreshes a card on demand (defaults to the most recent track)
  — used to backfill. Gated by `NAVAAR_TRACK_CARDS_ENABLED` (default on).

### Other bot commands (admin)

Beyond the monitoring/action commands, the bot exposes: `/link [id]` (tappable YT/SP/TG
links for a logical track, DM-friendly), `/health` (logical tracks that landed on some
services but failed on others — the mesh's partial-sync gap, with inline retry buttons),
`/digest [days]` (recap of what was added in the window, one line per logical track, default
7 days). `/search` and `/search_sp` results carry a "➕ Add" button per result
(`add_yt_<videoId>` / `add_sp_<trackId>` callbacks): tapping adds the track to that source
playlist and force-syncs the corresponding pull loop, which ingests + fans it out through the
normal machinery. `/delete <id>` (and the card/`/track` Delete button) performs a **full
logical delete** via `_purge_logical_track`: removes each populated external id from its
YT/SP playlist, deletes the channel audio + status-card messages, and deletes every sibling
row — matching the agent's documented "delete" semantics (it previously removed only one DB
row while leaving the song live everywhere).

### Listener Dislike Vote

A track whose channel audio message **or** its status card collects
`NAVAAR_DISLIKE_REMOVAL_THRESHOLD` (default 2; 0 disables) reactions from
`NAVAAR_DISLIKE_EMOJIS` (default 👎) is removed everywhere via `_purge` (the same full
logical delete as `/delete`), then the bot posts a "… was removed — Reason: …" message to the
channel and logs `track_removed_by_vote`. Not a blocklist: the song can be added again.

- **No actor, no veto.** Channel reactions are anonymous — the Bot API only delivers
  `message_reaction_count` (totals per message), never who reacted. So it's a head-count; a
  per-user veto is impossible. The two messages are judged independently (not summed) so one
  listener reacting to both isn't double-counted.
- **Opt-in update type**: reaction updates are only sent when listed in `allowed_updates`, so
  `start_polling` passes `Update.ALL_TYPES`. The bot must be a channel admin (it is).
- `_vote_lock` serializes removals (audio + card updates can both cross the threshold).
- **Mid-flight purges** (vote or `/delete` while a sync is working the row): `BasePushSync`
  checks `mark_synced(...)` — `None` means the row vanished, so it removes the entry it just
  added (otherwise the song lingers on the target and the opposite pull loop re-imports it);
  `BasePullSync` likewise deletes an upload whose row was purged during download/upload.

### Conversational Control

`NavaarAgent` (`telegram/agent.py`) lets you manage Navaar in natural language: reply to a
track's audio message or status card in the channel and @-mention the bot ("unsync this from
spotify"), or DM the bot (admin-gated; "how many failed tracks are there?").

- It's a **real agentic coder**: the **Claude Agent SDK** (`claude-agent-sdk`) runs Claude
  Code *inside the pod*. `NavaarAgent.run()` calls `query()` with
  `permission_mode="bypassPermissions"`, `cwd`/`HOME` = `nl_workspace_dir` (`/data/agent`),
  `max_turns`, and `setting_sources=["project"]`; it reads `ResultMessage.result` for the final
  reply. The model backend is the **Anthropic-style** endpoint (`ANTHROPIC_BASE_URL` +
  `ANTHROPIC_API_KEY`, read from the env). The image installs the `claude` CLI (native binary
  via `claude.ai/install.sh`, on PATH; Node stays only for yt-dlp).
- **No custom tools by design.** The agent only has Claude Code's built-ins — **Bash, Read,
  Write, Edit, Glob, Grep** — and does *everything* (analysis AND mutations) by writing and
  running its own scripts. "List duplicates" → it writes a Python/sqlite script over
  `/data/navaar.db`, runs it, validates, answers. "Unsync" → it scripts the YT/Spotify removal
  (it can read `/app/src/navaar` and use the installed `ytmusicapi`/`spotipy` + the token files).
- **`CLAUDE.md` as the operating manual**: `NavaarAgent.__init__` writes a Navaar context file
  to `<workspace>/CLAUDE.md` on startup (DB schema, `/data/navaar.db`, token paths, source at
  `/app/src/navaar`, playlist-id/bot-token env, what unsync/resync/delete mean, and an honesty
  mandate — it only sees ingested tracks, a bot can't read older channel history). It loads
  because options set `setting_sources=["project"]` (verified: with `[]` the CLAUDE.md is *not*
  read). Edit `_NAVAAR_CLAUDE_MD` in `agent.py` to change the agent's context.
- **Conversation memory**: one shared session across the channel and all DMs. `run()` passes
  `resume=<session_id>` so messages accumulate into a single conversation; the id is persisted
  in `SyncState` (`agent_session_id`) and the transcript on the `/data/agent` PVC, so memory
  survives restarts. Managed by three admin slash commands (DM, or channel via `@bot /cmd`):
  `/context` (token/turn/cost readout + % of the window), `/compact` (summarize → delete →
  reseed a fresh, smaller session), `/reset` (`delete_session` + clear). Claude Code's
  autocompact is also on. A stale/missing resumed session is auto-cleared so it can't wedge
  the bot.
- **DM feedback**: an admin DM (`_run_agent_with_feedback`) posts an immediate "🤖 Navaar agent
  is handling your request…" placeholder, keeps a `ChatAction.TYPING` indicator alive (re-sent
  every 4s via `_keep_typing`, since Telegram clears it after ~5s), then deletes the placeholder
  and sends the real reply. All feedback is best-effort (suppressed exceptions) so it can never
  block or break the answer.
- **Turn limit**: the SDK *raises* when Claude Code stops at `max_turns`. `_run_query` catches
  that one case (message contains "maximum number of turns"), returns the partial assistant text
  it already streamed plus a "stopped at my N-turn limit — reply 'continue'" note, and keeps the
  session (it's not a real failure — the agent usually did useful work). Other exceptions still
  fall through to the generic error reply. Defaults raised to `max_turns=40` / `timeout=600s`
  because monitor-and-verify tasks poll the 120s sync loops and need headroom (16/300 surfaced a
  spurious "I hit an error" even though the track had synced).
- **Security**: this is Bash-in-the-pod as uid 1000 next to the DB and the YT/SP/bot tokens,
  driven by Telegram messages (track titles are attacker-influenceable). `bypassPermissions`
  approves everything. Bounded by an enable flag, `max_turns`, an overall `wait_for(timeout)`,
  a single-flight `asyncio.Lock`, and the channel-mention / admin-DM gates. Accepted tradeoff.
- **Chat context**: a Telegram bot cannot fetch channel history, so every channel post and
  admin DM is recorded (upsert) in the `chat_messages` table by a group `-1` recorder handler
  (`_record_incoming` → `ChatMessageRepository`). Each agent request passes a recent window
  (last 20 messages with ids, timestamps, sender names, reply-to ids) plus the current
  message's sender as `chat_context`, and `_reply_context` walks the replied-to message's
  reply chain through `chat_messages` and the track table (so "^^" replying to "داشتیم"
  replying to a track resolves to the track). The recorded window starts when the table
  fills; older replies fall back to track lookup or say "not in recorded history". The
  agent is told to use this context instead of assuming a short message refers to an old
  agent request.
- Target resolution: `get_logical_track_by_message_id` (matches `tg_message_id` or
  `card_message_id`) + `get_sibling_tracks`, passed to the agent as prompt context. Channel
  gate = posting rights (channel posts have no `from_user`); DM gate = `_is_admin`. Config:
  `NAVAAR_NL_AGENT_ENABLED`, `NAVAAR_NL_MODEL`, `NAVAAR_NL_MAX_TURNS`,
  `NAVAAR_NL_REQUEST_TIMEOUT`, `NAVAAR_NL_WORKSPACE_DIR`, plus `ANTHROPIC_BASE_URL` /
  `ANTHROPIC_API_KEY` / `HOME` in the configmap.

### Resilience & Alerting

- **Auth errors** (`auth_errors.py`): permanent failures (401/403/`invalid_grant`/revoked) are
  classified centrally. Tenacity uses `retry_if_transient` so the clients don't waste attempts
  retrying a revoked token. The engine's crash handler classifies the service, increments
  `AUTH_ERRORS{service}`, and tags the error `auth_error` (vs `cycle_crash`).
- **Quota errors** (`auth_errors.is_quota_error`): HTTP 429, or a 403 whose body names a Google
  quota reason (`quotaExceeded`, `rateLimitExceeded`, …). The YouTube Data API reports its
  daily quota as a **403**, which used to be classified as a revoked token ("🔐 AUTH FAILURE …
  re-auth required"). Quota errors are not auth errors, are not retried by tenacity, and are
  metered as `error_type="quota"`.
  - **Push directions** (`BasePushSync`): a quota error puts the track back to `pending`, leaves
    the rest queued, and pauses that direction until `quota_retry_after(exc)` (Google per-day
    quota → next midnight Pacific; `Retry-After` header honoured; otherwise 2–5 min). Paused
    cycles return 0 without any API call, so `/readyz` stays green and nothing alerts. A bulk
    post therefore drains a day's quota at a time instead of burning every remaining track to
    `failed` (failed rows are never retried automatically). The pause is in-memory (a restart
    costs one refused call to re-learn it).
  - **Pull directions** (`BasePullSync`): a quota error on the playlist fetch pauses the diff
    the same way (no crash, no alert, `/readyz` stays green); nothing is lost, the first diff
    after the reset sees every new id. A quota error that still reaches the engine (any other
    path) alerts "⏳ API QUOTA EXHAUSTED" once per incident (no 30-minute reminders; the
    signature drops the URL query so varying page tokens don't re-alert), then "recovered".
  - **YouTube limits for the project** (`n8n-integration-456918`, default, readable via the
    Service Usage API): **10,000 units/day** and, separately, **100 `search.list` calls/day**
    (+100/min). The search cap binds first — `find_best_match` makes 1–3 searches per track, so
    at most ~100 tracks/day can be matched (tg_to_yt + sp_to_yt + bot `/search` share it). A
    normal day uses ~3k units (the yt_to_tg poll reads every playlist page each cycle, 720
    polls/day; `YTMusicClient` caches video durations so `videos.list` runs only for new ids);
    each `playlistItems.insert` costs 50.
- **Engine backoff/circuit breaker**: `SyncEngine` tracks consecutive failures per direction,
  applies exponential backoff to the next sleep (capped by `backoff_max_seconds`), and sets
  `DIRECTION_HEALTH{direction}=0` after `circuit_open_after` crashes. One bad credential degrades
  only its directions; the rest keep running.
- **Telegram alerts** (`telegram/alerts.py`): `AlertNotifier` DMs the admin/alert chat on systemic
  crashes — auth failures escalate on the first crash, generic crashes after `alert_consecutive_crashes`,
  with a cooldown so a crash loop sends one alert (not one per cycle) plus a "recovered" message.
  All methods swallow their own exceptions. Configured via `NAVAAR_ALERT_*` (falls back to the first
  admin id when `alert_chat_id` is unset).
- **Stranded tracks**: `identifying`/`searching`/`syncing` mean a cycle is actively working the
  row, and nothing queries for them — so a process that dies mid-cycle strands the track forever
  (one sat in `identifying` for six months while its sibling synced). `TrackRepository.reset_stranded()`
  runs once at startup and requeues them to `pending`; safe there because Recreate + single writer
  means no cycle can be in flight.
- **Readiness**: `/healthz` is lenient (liveness only). `/readyz` returns 503 `degraded` when a
  direction's `last_{direction}_sync` is older than `interval * readiness_stale_multiplier`, so a
  silent crash-loop flips the pod NotReady instead of staying `1/1 Ready`.
- **Logging**: the prod (JSON) structlog chain includes `format_exc_info`, so `logger.error(..., exc_info=True)`
  emits a real traceback string (no frame locals — avoids leaking tokens).

### Spotify Client

`SpotifyClient` supports two auth modes:
- **PKCE** (default): No client_secret needed. Uses public client_id `5c098bcc800e45d49e476265bc9b6934`. Works on free Spotify accounts.
- **OAuth**: Requires own client_id + client_secret (needs Premium for developer app creation).

Mode is selected automatically: if `client_secret` is provided and non-empty, uses OAuth; otherwise PKCE. All methods are synchronous (matching YTMusicClient pattern). Token cache stored in `.spotify_cache`.

### Track Identification Pipeline

`identifier.py` runs three stages in order: ID3 tags (mutagen) → Telegram audio metadata → filename parsing. First success wins. The filename parser splits on `" - "` (dash/emdash/endash) and strips common suffixes like `(Official Video)`.

ID3 needs the bytes, and the Bot API refuses `getFile` above 20 MB. `TelegramClient.download_file`
raises `FileTooBigError` for that (and skips the retries, since it can never succeed); the push
base class catches it and identifies from the Telegram metadata instead of failing the track.

### Match Plausibility

`matching.py` guards what `find_best_match` returns. Search always yields a confident top hit
even for something that isn't on the service, and the clients used to take `results[0]`
unconditionally — a 51-minute radio programme got matched to an unrelated 5-minute song and
silently added to both playlists.

A candidate is accepted when **either** signal holds, and rejected only when both fail:
- **Title containment** (not similarity): correct YouTube matches routinely score low on
  similarity because the uploader's title carries the artist and a Persian rendering
  (`Moein - Parvardegara معین پروردگارا` for `Parvardegar`), so a similarity threshold would
  discard good matches wholesale.
- **Duration within 4x**: generous on purpose — a 26-minute live "Shabe Meykhooneh" against the
  short studio cut is a *correct* match, carried by the title signal.

When every candidate fails both, `find_best_match` returns `None` → an honest `no_yt_match` /
`no_sp_match` rather than a wrong playlist entry. An unknown duration on either side passes
(absence of evidence), so `yt_to_sp` — which stores no duration — is unchanged. YouTube search
doesn't return durations, so a `videos.list` call enriches the hits (1 quota unit against the
100 the search already spent) and is only made when a source duration exists; if it fails the
guard degrades to the title signal alone. Thresholds were calibrated against, and validated to
reject none of, the tracks already synced in production.

### Repository Pattern

All three repositories take `async_sessionmaker` and create a new session per method call. No shared transactions. `TrackRepository` has convenience methods (`mark_synced`, `mark_failed`, `mark_duplicate`, `reset_for_retry`) that wrap `update_track()`. Key Spotify additions: `get_track_by_sp_track_id()` (uses `.limit(1)` because fan-out creates multiple tracks with same sp_track_id across directions) and `get_track_by_tg_file_id_and_direction()` for fan-out dedup.

### Metrics

All Prometheus metrics are defined in `metrics.py` and pre-initialized with all label combinations via `init_metrics()` at startup. Key labels: `direction` (all 6), `error_type`, `method`, `result`. Gauges (pending/failed/synced counts, success rate) are refreshed every cycle in `_update_gauges()`. Spotify-specific: `SP_SEARCH_TOTAL` counter and `SP_SEARCH_DURATION` histogram.

## Key Conventions

- **Direction strings**: `"tg_to_yt"`, `"yt_to_tg"`, `"tg_to_sp"`, `"sp_to_tg"`, `"yt_to_sp"`, `"sp_to_yt"` (plain strings, not enums)
- **Status strings**: `pending` → `identifying` → `searching` → `syncing` → `synced` / `failed` / `duplicate`
- **All modules** use `from __future__ import annotations`
- **Logging**: `structlog.get_logger()` per module, snake_case event names, JSON in production / pretty in TTY
- **Retries**: tenacity decorators on external API calls (3 attempts, exponential backoff). Exception: `send_audio` has no retry (timeout likely means upload succeeded)
- **Cleanup**: downloaded files use `tempfile.mkdtemp(prefix="navaar_")`, cleaned in `finally` blocks
- **Bot commands**: all gated by `_is_admin(update)` check against configured user IDs
- **DB migrations**: `engine.py` runs `_run_migrations()` after `create_all` to handle schema changes on existing SQLite DBs (e.g., adding `sp_track_id`, `card_message_id`, `added_by` columns via ALTER TABLE)
- **SQLite concurrency**: `init_db` opens the engine with `connect_args={"timeout": 30}` and a `connect` event listener that sets `PRAGMA journal_mode=WAL` + `busy_timeout=30000` + `synchronous=NORMAL` on every connection. Six sync loops + the bot + the API + the in-pod agent all write through independent sessions; WAL + a generous busy timeout keep a colliding writer waiting instead of raising `database is locked` (a silently-failed sync cycle)

## Testing

- `pytest-asyncio` with `asyncio_mode = "auto"` in pyproject.toml
- Fixtures in `conftest.py` provide in-memory SQLite session factory, three repositories, `mock_sp_client`
- External clients are mocked with `MagicMock` (sync methods) and `AsyncMock` (async methods)
- When mocking sync modules for the engine, use `spec=["process_pending"]` or `spec=["process_new_tracks"]` — plain `MagicMock` returns True for any `hasattr`, which breaks the engine's introspection logic
- Unit tests cover: identifier pipeline, repository CRUD/aggregations, all 6 sync directions
- Integration test covers the full sync engine orchestration

## Deployment

CI/CD: push to main → GitHub Actions (ruff lint + pytest w/ coverage gate, then build Docker image → GHCR) → ArgoCD auto-syncs `deploy/k8s/` to k3s cluster. Secrets are managed manually in-cluster (ArgoCD ignores Secret data diffs via `ignoreDifferences`). The deployment uses `Recreate` strategy (SQLite; single pod, but many concurrent in-process writers — see the WAL/busy_timeout note under Repository Pattern) and node affinity to avoid the control-plane node.

The pod runs as non-root (uid 1000); an init-container chowns `/data` to 1000:1000 on start, so `kubectl cp` of files (which land as the local user's uid) no longer needs a manual chown. A `backup-cronjob.yaml` runs a daily SQLite online `.backup` into `/data/backups` (keeps the last 14) on the same node.

The `.spotify_cache` file must be copied to the PVC's `/data` directory. Generate it locally with `scripts/spotify_auth.py` (run via `uv run` so the pinned spotipy is used), then `kubectl cp` to the pod. Spotify's shared public PKCE client periodically has its refresh token revoked — when that happens all SP directions alert via Telegram and `/readyz` goes degraded; re-run the auth script and re-copy the cache.
