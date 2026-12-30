# Kompressor

A compact, seed-backed media inventory and compression WebUI using FastAPI,
Jinja2, vanilla JavaScript and CSS. No frontend build step or external APIs.

See the [streaming preset report](docs/STREAMING_PRESETS_REPORT.md) for the five
intent-based defaults, their audio policies, the King of Comedy example and
real-media validation assumptions.

## Docker deployment (recommended for filesystem installations)

Docker Compose builds one local image containing Python, FFmpeg/FFprobe,
MKVToolNix and Intel VA-API userspace dependencies. It runs separate containers
for the WebUI, CPU worker, optional GPU worker and dedicated remux worker.
The remux process owns its own lane and reports readiness in Settings. It
runs lossless subtitle cleanup (FFmpeg stream copy, MKVToolNix fallback, no video/audio encoding) through
the shared durable Queue and History. Existing encoding jobs, presets, tags
and history use the same shared SQLite database and workspace. No SQL schema
migration is required; job JSON gains a backward-compatible kind field.

Copy `.env.docker.example` to `.env.docker`, set the actual LXC paths and numeric
UID/GID, and create the data directory and workspace `jobs/` directory. For
Intel GPU support enable the `gpu` profile and `compose.gpu.yaml` as described
in the guide. The web port binds to localhost by default (no authentication).

```sh
docker compose --env-file .env.docker config --quiet
docker compose --env-file .env.docker build web
docker compose --env-file .env.docker up -d --wait --no-build
docker compose --env-file .env.docker ps
docker compose --env-file .env.docker logs -f worker-cpu
docker compose --env-file .env.docker restart --no-deps worker-cpu
docker compose --env-file .env.docker restart --no-deps worker-gpu
docker compose --env-file .env.docker restart --no-deps worker-remux
docker compose --env-file .env.docker restart --no-deps web
```

**Existing systemd installations:** follow the [migration, GPU setup, backups,
rollback and operations guide](docs/DOCKER_DEPLOYMENT.md) before launching Docker.
Stop and disable the old workers first; preserve database and absolute media/
workspace paths. Keep the old installation until the new one is verified. The
native deployment below remains supported for development and rollback.

## Lossless subtitle track cleanup

In Movies or a series' episode list (including cartoons), click the **CC**
button immediately before Policy / tags. The count is the number of embedded
subtitle tracks; zero and unknown counts are disabled. The modal lists stream
index, language, codec, name and Default/Forced/SDH flags. Checked tracks stay;
unchecked tracks are removed. All start checked. Use the header checkbox or
**Keep English + Portuguese** (language tags, including PT-PT/PT-BR), search,
review the selection and confirm removal.

The dedicated remux worker uses FFmpeg stream copy with MKVToolNix fallback, copies every video and audio track
and retains only the selected subtitles. In the Manage subtitles dialog, choose
a retained stream as the sole default subtitle (e.g. Portuguese / Iberian SRT)
while removing tracks, or change the default without removing any. The default
choice is optional; existing flags are preserved otherwise. Only subtitle
Default flags may change, never Forced flags or audio/video defaults. Players
may override the MKV default with their own language preferences. No preset, minimum saving, CPU encode
or GPU is needed. Before replacing the source, both engines must preserve the
retained packets’ content (SHA-256), order, PTS, DTS and duration, as well as
supported metadata, chapters and attachments. A timing mismatch identifies
the original stream and affected fields in the rejection reason.
Results appear in the Remux Queue and History. The new inventory revision keeps
the same file identity and semantic tags; open the file again in your player
and refresh Jellyfin metadata if needed. External subtitles are unchanged.

Probed MKVs are eligible regardless of HDR classification: SDR, HDR10,
HDR10+, HLG, Dolby Vision (including P7 FEL/MEL) and unknown HDR. All video
tracks, packet data and Matroska HDR/DV extensions are verified before
replacement; a mismatch fails the job, not the format classification.
Hardlinks, missing probe metadata, non-MKV files and Preserve A/V remain
protected. Seed mode is read-only for subtitle cleanup. See [subtitle cleanup safety, API, worker
operations and validation](docs/SUBTITLE_CLEANUP.md). The workspace and media
filesystems must have enough space for full-size copies; this is I/O-bound.

## Run locally

Requires Python 3.12 or newer:

```sh
python -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000>. Run tests with `.venv/bin/python -m pytest`.
Seed mode keeps its deterministic scheduler inside the web process. Filesystem
mode runs real encoders as separate worker processes.

Preferences, queue and history are stored in `data/kompressor.sqlite3` by default.
Set `KOMPRESSOR_DATABASE_PATH` (or the same variable in `.env`) to choose another
writable location. The database is created on first startup, not on import.
Stop the application before copying the database for a backup. Local databases
are excluded from Git. Tests use isolated databases in temporary directories.

## Real library encoding

Set `KOMPRESSOR_MEDIA_BACKEND=filesystem` and configure movie/show roots in Settings
(or `KOMPRESSOR_MOVIES_ROOT` / `KOMPRESSOR_SHOWS_ROOT` as defaults). Roots default to
unconfigured. Use **Settings → Rescan library** to discover and probe actual files;
scans run in the background and results update automatically without reloading the
page. Seed mode still needs no media tools and keeps its deterministic fake queue.

Filesystem mode can run independent CPU/libx265 and Intel GPU/hevc_vaapi lanes when
their runtime prerequisites are available. Each encoder is a separate process from
FastAPI, so restarting or stopping the WebUI does not terminate its ffmpeg subprocess.
Both real lanes accept only confirmed SDR progressive sources and keep resolution.
Each job writes a validated MKV under the workspace, then either keeps it there
(keep original) or swaps it in place of an MKV source (replace, the WebUI default).
Replacement happens only after output validation, a full decode of the output's
video, a bit-exact check of every copied audio track and the preset's minimum
measured saving; the original stays as a hidden
backup until the replaced file is verified. Audio is copied untouched unless the
job explicitly unticks Preserve Audio; CPU always copies audio, and GPU can then
apply the Efficient Audio rules. HDR is not enabled.

See [read-only discovery](docs/READ_ONLY_DISCOVERY.md) for scan behaviour and
[real encoding](docs/REAL_ENCODING.md) for the supported encode slice, setup,
validation and recovery details.

## Deploy discovery in an LXC

Use Python 3.12+ and the installation steps above. Install ffmpeg with libx265 and
ffprobe (Debian/Ubuntu normally provides both in the `ffmpeg` package). Give the
application user read/traverse access to media roots, a writable application data
directory outside those roots, and a separate writable workspace with a `jobs/`
subdirectory. Settings reports whether the binaries, libx265 and workspace are
usable at startup. Source replacement additionally needs the media mount to be
read-write for the worker user; on a read-only mount replace jobs are excluded with
a reason and keep-original jobs still work. Replaced files belong to the worker's
user (Kompressor restores the original owner only where chown is permitted), so the
folder's permissions or ACLs must give your media apps access.

```sh
export KOMPRESSOR_MEDIA_BACKEND=filesystem
export KOMPRESSOR_MOVIES_ROOT=/your/movies
export KOMPRESSOR_SHOWS_ROOT=/your/shows
export KOMPRESSOR_FFPROBE_BINARY=/usr/bin/ffprobe
export KOMPRESSOR_FFMPEG_BINARY=/usr/bin/ffmpeg
export KOMPRESSOR_WORKSPACE_ROOT=/mnt/kompressor
export KOMPRESSOR_GPU_DEVICE=/dev/dri/renderD128
export KOMPRESSOR_TIMEZONE=Europe/Lisbon

# Terminal/service 1: WebUI + API only
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1

# Terminal/service 2: CPU encoder owner
.venv/bin/python -m app.worker_main cpu

# Terminal/service 3: GPU encoder owner (after /dev/dri is available)
.venv/bin/python -m app.worker_main gpu
```

For systemd deployments, copy `deploy/systemd/kompressor.env.example` to
`/etc/kompressor/kompressor.env`, then install and enable `kompressor-web.service` and
`kompressor-worker-cpu.service`. After the render device is passed through and
visible at `/dev/dri/renderD128`, also install/enable
`kompressor-worker-gpu.service`. The services share SQLite state but have
independent lifecycles and lane-scoped recovery.

Open Settings, verify/save the paths, and click **Rescan library**. Navigate to
Movies/Shows while it runs: names appear first, technical details follow. Saved
paths override environment defaults, including saved empty paths. Missing
ffprobe leaves files listed with unknown metadata and reported errors.

Series discovery requires a series directory and a recognizable season/episode
marker: `S01E05`, `S01 E05`, or `01x05` (including `20x01`). Unsupported
names are reported, never guessed from external metadata. The scanner
never writes to the media roots. Only a replace job's worker writes there, and only
into the source's own directory (a job-named hidden copy and backup next to the
source, both removed afterwards). There is no authentication; use the intended
private homelab network.

See the [full Settings audit](docs/SETTINGS_AUDIT.md) and
[schema, migration and scale report](docs/INVENTORY_STORAGE.md).

## Workflows

These apply in both modes unless marked **Seed** or **Filesystem**.

- Movies and Shows list the library: the JSON inventory in seed mode, the scanned
  inventory in filesystem mode. Episode tables are flat, with season separators,
  search, filters and mass selection.
- Review opens scoped presets and reads `/api/eligibility` for each selected item.
  Technical settings are read-only. The per-job options are Preserve Audio (ticked
  by default), Preserve subtitles / chapters / attachments / metadata (ticked by
  default), output handling (replace by default) and, only when a selected file's
  size is outside the preset's bitrate table, a video bitrate for those files. The
  backend applies inherited protection tags. Show rows suggest an eligible GPU
  preset first; movies keep their CPU presets.
- Queue submissions re-evaluate every item. Blocked, missing or already pending
  items are excluded individually. Encoder settings are copied from the preset,
  never accepted as client overrides.
- CPU and GPU are independent lanes. **Seed:** fake lanes; each starts its next job
  on the next one-second scheduler tick, encoding takes 180 simulated seconds and
  validation five more. **Filesystem:** a real CPU and a real GPU worker, each when
  its runtime prerequisites are available.
- Completed, failed, skipped and blocked jobs appear in History. **Filesystem:** a
  completed keep-original encode offers **Replace source**, which re-validates the
  kept output and swaps it in on its worker lane; **Compare**, which writes random
  side-by-side screenshots to `<workspace>/compare/`; and **Benchmark**, which
  scores a chosen number of seconds with VMAF. Docker includes a separate CPU-only
  FFmpeg/libvmaf binary with standard and 4K models; encoding/Compare still use
  the normal FFmpeg. Verify both models with `docker compose --env-file .env.docker
  exec web python -m app.tools.vmaf_smoke`. Native installs may set
  `KOMPRESSOR_VMAF_FFMPEG_BINARY` independently.
- Default order is estimated bytes saved, descending. Manual priority overrides
  this order; Move next overrides priority within the same lane. Changing a job’s
  priority clears its Move next override. Active jobs require Stop & Skip.
- Queue and history survive restarts. **Seed:** interrupted simulations reset to
  zero and revalidate; simulations never change media or inventory.
  **Filesystem:** restarting the WebUI does not touch an active encode; an
  interrupted encoder worker requeues its job from zero after removing stale
  workspace output. Measured savings are recorded separately from estimates.
- Worker pause state and quiet hours are persisted in SQLite. Manual pause prevents
  new claims without killing the current job. At quiet-hours start, known progress
  at or below the configured cutoff is stopped; only progress above the cutoff and
  unknown progress are allowed to finish. No new job starts until quiet hours end.
- Settings separates movie/show presets and supports creating, editing,
  duplicating and enabling/disabling every preset. The initial presets are copied
  from the seed JSON once. Subsequent startups do not overwrite user edits.
  Preset details are collapsed by default. The Settings page also persists the
  Movies and Shows library paths in SQLite for the filesystem scanner; saving alone
  does not trigger a scan. Built-in display names are user-owned: Just convert to
  HEVC, Tone it down a bit + HEVC, and Tone it down a bit + HEVC + Efficient Audio.
  Intent is stored separately from those names. All preserve source resolution.
  Existing jobs keep a complete preset snapshot, even if that preset is later
  edited, moved to another scope or disabled. Disable affects new submissions. The
  catalogue upgrade inserts missing current presets and disables untouched legacy
  defaults once; user edits and queued snapshots are preserved. Legacy custom
  presets retain explicit source applicability rules, while target resolution is
  configured separately.
- Movies and episodes have Manage tags; episode pages also expose series and
  season tags. Select multiple rows to add/remove tags without replacing unrelated
  direct tags. The editor shows direct tags, inherited tags and their origin.

## Tag policies

Tag edits are stored separately from the seed inventory. An explicit empty
assignment removes direct seed tags; inherited tags can only be removed at their
origin. Changing tags does not bypass automatic REMUX, Dolby Vision, interlaced
or hardlink protections.

- **Preserve A/V / Preserve Video** block transcoding.
- **Preserve Audio** forces audio preservation, overriding the per-job checkbox.
- **Quality CPU** requires a CPU preset.
- **Quality Floor** requires explicit minimum output video bitrate and resolution.
  Inheritance takes the highest bitrate and resolution independently. A preset
  that would downscale below that resolution or target a lower bitrate is blocked.
  CRF/ICQ presets are also blocked because a planning range cannot guarantee a
  bitrate floor. The tag is not a perceptual-quality measurement.

## Quality modes and test output

Presets support CPU CRF, GPU ICQ and explicit ABR, along with encoder effort,
output bit depth, source applicability and SDR/HDR10 input support. Real CPU
execution consumes CRF/ABR and libx265 settings; real GPU execution consumes ICQ/ABR,
VA-API profile, output bit depth and explicit rate-control mode. HDR preset behavior remains planning-only. Filesystem encoding accepts confirmed
SDR only, and tone mapping is unavailable.
Quality modes carry planning bitrate ranges separately from encoder settings.
They do not return fake exact output sizes or savings; ranges are labeled as
planning estimates and may fall outside their bounds. Actual quality-mode savings
must be checked after encoding; pre-encode minimum-saving shortfalls produce a
warning. The editor fills these ranges from the selected intent; they are optional
advanced planning metadata, not values that control CRF, ICQ or x265.

The compression modal defaults to replacing the source. The API keeps
`replace_source: false` as its default, so scripted callers keep the original unless
they ask. Seed mode simulates either choice without touching files. In filesystem
mode a replace job swaps the validated output into the source path (MKV sources
only) when the measured saving meets the preset minimum; otherwise the source is
kept, the output discarded and the job recorded as skipped. A keep-original job
leaves its validated MKV under the workspace; it reclaims no storage and needs free
workspace space. Actual output size and saving are recorded only after validation.
See [real encoding](docs/REAL_ENCODING.md#source-replacement) for the swap and
recovery details.

Tag writes and pending-job revalidation share a transaction. Queued jobs get
updated effective audio policy and savings. Jobs that become ineligible move to
History as **blocked**, with the reason; submit a new job after resolving it.
An active fake job also becomes blocked if protection or audio requirements
change. Before every fake worker tick, policies are rechecked against current
media/tags and the job's preset snapshot.

Seed tags retain their seed IDs. Filesystem rows use persistent file IDs, with
tag assignments owned by semantic media identity; reconciliation preserves
identity across supported renames. Seed IDs are not automatically migrated.

## Architecture

HTTP and Jinja routes resolve one `MediaProcessor` per application lifespan.
`app/container.py` assembles its catalog, preset management, queue and seed
scanner/probe dependencies. In filesystem mode the WebUI, CPU encoder and GPU encoder are separate processes
coordinating through SQLite; only each lane's encoder process performs recovery for
that lane and owns its ffmpeg subprocesses. Tests may inject a processor or override the FastAPI
dependency. Application exceptions are mapped to HTTP responses centrally.

The existing `PolicyEngine` remains the source of eligibility decisions.
`CatalogService` shares media lookup and tag inheritance between the API, views
and scheduler. Server-rendered estimates use the first eligible scoped preset,
falling back to the first enabled preset to expose blockers. The modal opens the
suggested preset and calls the eligibility API again when inputs change.

`QueueService` (`services/queue.py`) coordinates ordering, claiming, revalidation and
duplicate prevention under a lock. Its other parts sit beside it: the real lanes' job
lifecycle (`queue_lifecycle.py`), startup recovery (`queue_recovery.py`), worker
controls and quiet hours (`queue_controls.py`) and History actions (`queue_history.py`).
Every status change goes through `QueueJob.move_to`, which allows only the changes in
`JOB_TRANSITIONS` (`models/queue.py`). SQLite repositories own persisted state; `FakeEncoderWorker` advances
progress independently of browser polling through the application lifespan.
Repository, scanner, probe and encoder protocols provide the adapter boundaries.
`FakeEncoder` implements encode/progress/stop without touching files; the fake
worker supplies the existing clock and validation simulation in seed mode. The
filesystem worker uses a separate `FFmpegEncoder` for process details, while
`FFprobeService` owns probing.
Real execution must run outside HTTP requests and scheduler transactions. There are
no scattered development-mode branches or application authentication. Hardware and
ffmpeg capability checks stay isolated in the optional filesystem/runtime adapters;
seed mode has no ffmpeg or GPU dependency.

SQLite uses the Python standard library with parameterized statements and
transactions shared by repositories. Schema version 4 is recorded with
`PRAGMA user_version`; unknown future versions fail explicitly. `create_app`
accepts an isolated database path and media repository for tests. The fake queue
repository remains available for in-memory simulations, but is not the app's
default repository.

Queue endpoints include `GET/POST /api/queue`, `DELETE /api/queue/{id}`,
`PATCH /api/queue/{id}/priority`, `POST /api/queue/{id}/move-next`, and
`POST /api/queue/{id}/skip`. Worker controls live under
`/api/queue/workers` for persistent pause/resume, stop-active, pause-all and
quiet-hours settings. Interactive API documentation is at `/docs`.

Preset management: `POST /api/presets`, `PUT /api/presets/{id}`,
`POST /api/presets/{id}/duplicate` and `DELETE /api/presets/{id}` for custom
presets. Tag management: `GET /api/tags?kind=movie&id=...`
(kinds: movie, show, season, episode; season targets also need `season=...`) and
`PATCH /api/tags` with targets, tags, operation and optional quality_floor.
Bulk operations accept `add` or `remove`; single targets also accept `replace`.

### Contextual rescans

The scan button in Movies, Shows, Cartoons or Cartoons Filmes scans only that
configured library. Inside a series, Rescan series discovers and reconciles
only that series (including new/deleted episodes), preserving unrelated records.
A missing or inaccessible series directory is treated conservatively as a
partial scan; use the full Shows/Cartoons scan to reconcile folder moves.
Settings > Rescan all libraries retains the original full scan. API clients
can POST `/api/library/scan` with `{"library":"show","show_id":"..."}` or
`{"library":"movie"}`; the body-less request still scans all configured roots.
