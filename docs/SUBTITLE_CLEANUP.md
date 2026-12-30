# Lossless embedded subtitle cleanup

## UI workflow

Movies, Shows (individual episodes), Cartoons and Cartoons Filmes share the
library table. The CC button before Policy / tags shows the embedded subtitle
count from the inventory. No new full-file scan is needed to open the dialog.
A missing probe is shown as unknown. Zero or unknown counts are disabled.

The modal starts with **every track selected (keep)**. Unchecked tracks will
be removed. The header checkbox selects/deselects all tracks, including
filtered-out tracks; partial selection is indeterminate. Search filters only
the display, not the selection. Keep English + Portuguese uses the tagged
language (eng/en, por/pt including regional variants), never guesses untagged
language from audio or subtitles. Titles and SDH/Forced/Default flags help
distinguish tracks. Removal of default/forced/all tracks is explicitly warned.

Use **Default subtitle** to select a specific retained stream by index, language,
codec and title. For example, choose an Iberian / Portuguese (Portugal) SRT
instead of a Brazilian or PGS track, even when both use the same `por` tag.
The initial **Preserve existing defaults** option keeps every retained flag as
before. An explicit choice sets that subtitle's Default flag and clears it on
all other retained subtitles. It does not change Forced, SDH, language tags,
track order or audio/video defaults. Unchecking the chosen track resets the
choice with a warning; filtering does not affect it. A default-only change
is supported; an unchanged selection is not queued. The final confirmation
identifies the chosen track. A player such as Zidoo can still override the
container default according to its settings, so verify playback on your device.
Confirm the final counts to queue a replacement. No batch destructive action.

The Remux Queue is distinct from CPU and GPU. Priority, Move next, pause/resume,
quiet hours, cancellation and recovery use the existing scheduler. Pending jobs
reserve a media file across all lanes. Stop & Skip can interrupt remux/hashing;
the final journalled source swap is not stoppable from the UI.

## Supported sources and safety

- Probed MKV, a captured filesystem revision, one hardlink, writable source
  directory and sufficient workspace/media free space. No arbitrary client path.
- SDR, HDR10, HDR10+, HLG, Dolby Vision (including P5/P7 FEL/MEL/P8 and
  multiple video tracks), and unknown HDR are eligible. No HDR allowlist or
  inference of absent dynamic metadata is needed. Actual packet and extension
  equality determines success. There is no fallback to encoding; CPU/GPU
  transcoding restrictions are unchanged.
- Preserve A/V blocks modification. Preserve Video and Preserve Audio are
  satisfied by passthrough. Automatic compression blockers (REMUX, source
  codec, bitrate, quality floor) do not themselves block subtitle-only remux.
- Data streams and attached-picture video streams are refused. External SRT
  files and hardcoded subtitles are not modified. Seed mode is preview-only.
- No minimum saving is required, even if Matroska overhead makes the result
  slightly larger. Actual bytes saved/added are measured in History.
- As with encoding, don't modify library files concurrently via other services.
  Fresh physical/source revision checks reject unexpected changes.

## Execution

The UI passes FFprobe stream indices plus the inventory revision and an optional
default stream index. A selection must be a subset of the actual subtitle
indices. Keeping all tracks requires an actual default change; an empty subset
requires explicit confirmation and cannot have a new default. The chosen default
must be retained. Both engines apply the flag change in the same remux (no
second pass). The worker repeats policy and source checks, probes the
source, identifies MKVToolNix track IDs and checks stream ordering. FFmpeg
stream copy is attempted first with explicit maps, timestamps and dispositions,
and automatic bitstream filters disabled. mkvpropedit restores original TrackUIDs
and extended language tags on the temporary candidate where needed. If muxing or
any validation fails, discard that candidate and retry once with MKVToolNix
using explicit subtitle selection and preserved track order. Both candidates
must pass the same checks; the original is never edited by either engine.
There is no decode/encode of retained tracks during remux. FFprobe may decode
a small sample during stream discovery to determine timing. It hashes
the demuxed packets directly, without re-encoding them. MKVToolNix warnings
are treated as failures.

Before replacing anything, compare the number, order, size and SHA-256 digest
of every retained video, audio and subtitle packet (including in-band HEVC
RPU/EL and HDR10+ SEI), codecs, private data, track UIDs/flags and supported
metadata. The requested Default flags are compared against the exact expected
outputs in both FFprobe dispositions and MKVToolNix track properties; all other
checks remain unchanged. The source probe/identification is not mutated.
A disabled Matroska track cannot be chosen as default. The EBML audit accepts valid Block TrackNumbers across
VINT width boundaries (including track 127 encoded as `0xFF`); the unknown-size
sentinel applies only to element sizes. Zero/undeclared track numbers,
malformed headers and invalid element sizes still fail closed. A bounded-memory EBML audit also compares original Colour/Mastering
fields, codec BlockAdditionMapping configuration (including dvcC/dvvC), and
each BlockAdditional payload bound to its block/track. This covers opaque
extension bytes that streamhash does not expose. No DV profile conversion,
tone mapping, EL removal, or RPU rewriting is performed. Verify chapters and attachments,
including attachment byte digests. Muxer statistics and creation timestamps
may be regenerated. A rejected candidate is logged with its engine and specific stream or metadata
mismatch; if neither engine passes, the job fails closed. A successful fallback
is recorded in History notes. SourceReplacer stages a
verified copy on the source filesystem, compares the full copy digest and
journalled rename/rollback, validates metadata again at the actual source
path, and only then removes the original backup. A new inventory revision is
recorded using the existing reconciliation service; a failed refresh reports
the completed replacement and asks for a rescan rather than claiming the
original was preserved. An interrupted non-swap job restarts from zero; a swap
is recovered from its journal. An unknown recovery state needs manual review.
The UI refreshes the library after observing the completed remux.

## Packet timing checks

Identical packet bytes can still play out of sync. During each existing packet
scan, the worker also hashes the ordered presentation timestamps (PTS), decode
timestamps (DTS) and durations separately for every retained video, audio and
subtitle stream. FFprobe stream discovery stays enabled so it can resolve
timings such as AAC durations. Only running hashes and counters are kept per
stream. There is no extra full-file pass.

Each integer tick value is multiplied by its stream time base as an exact
fraction of a second. For example, 1,000 ticks at 1/1,000 and 90,000 ticks at
1/90,000 both mean one second. There is no tolerance for an actual shift, even
a constant offset. An explicit `N/A` must match `N/A` at the same position
(e.g. initial DTS with reordered frames). This verifies availability, not an
unknown timestamp. Missing fields, malformed values and invalid time bases
fail validation. Removed tracks and external subtitles are outside this audit.

A rejection such as `Retained packet timing differs for stream #8 (subtitle/subrip): PTS, DTS.`
refers to the source index even if the output track was renumbered. A rejected
FFmpeg candidate can still be followed by a validated MKVToolNix fallback.
MKVToolNix may regenerate AAC timestamps or durations on its first remux of
an FFmpeg-authored file. Even when the audio payload matches, a change to the
reported timeline rejects that candidate. If neither engine passes, the
original stays in place. Existing History records are not rechecked retroactively.

## API

- `GET /api/media/{scope}/{media_id}/subtitles`: read-only plan including
  name, revision, tracks, eligibility and reasons.
- `POST /api/subtitle-cleanup`: queues a remux job. Example:

```json
{
  "scope": "movie",
  "media_id": "file-id-from-inventory",
  "revision_id": "revision-from-preview",
  "keep_indices": [8, 11],
  "confirm_remove_all": false,
  "default_index": 11
}
```

Indices are per-file FFprobe indices, not ordinal numbers or MKVToolNix IDs.
Omit `default_index` or use `null` to preserve existing default flags (including
older clients and persisted jobs). Explicit `default_index` must be a retained
subtitle index, not an audio/video index or a removed track. It is persisted as
`subtitle_default_index` on the queue job and reported using the original stream
index in Queue and History.
Existing `/api/queue` endpoints manage the job. `kind=subtitle_cleanup`,
`backend=remux` and `preset=null` distinguish it from encoding. Completed
subtitle jobs do not offer VMAF/Compare/Replace source; no kept encode exists.

## Docker / native operation

Update the image and recreate all containers at the same revision; see the
[Docker deployment guide](DOCKER_DEPLOYMENT.md). The remux worker's media
mount is now read-write. It uses no GPU or libx265. Check availability in
Settings or `/api/settings/runtime`; queue controls show paused/quiet states.

```sh
docker compose --env-file .env.docker build web
docker compose --env-file .env.docker up -d --wait --no-build
docker compose --env-file .env.docker logs -f worker-remux
docker compose --env-file .env.docker restart --no-deps worker-remux
docker compose --env-file .env.docker exec worker-remux mkvmerge --version
```

For native filesystem mode install MKVToolNix and use
`python -m app.worker_main remux` in a separate process with the same
configuration as web/other workers. Optional `KOMPRESSOR_MKVMERGE_BINARY`
selects the executable; Docker ships `/usr/bin/mkvmerge`. Only one remux
owner per database directory is allowed.

## Performance and acceptance

I/O dominates: reading and writing the full MKV, reading retained streams
for hashes, staging and verifying the replacement. Peak free-space needs
can be close to one full source-sized copy in workspace plus another beside
the original, with a safety margin. Disk capacity/throughput and concurrent
CPU/GPU encoding determine actual duration; no universal ETA is promised.
No new GPU work. Use a disposable small SDR MKV first, verify Jellyfin/Zidoo
playback and subtitle list, then try a larger source. Then test copies of HDR10, HDR10+, HLG and Dolby Vision P5/P7 MEL/P7 FEL/P8
sources. Those formats are enabled, not gated pending player tests. A
validation mismatch reports a failure and leaves the original intact; inspect
the History error and report the input profile. Playback compatibility on
Jellyfin/Zidoo and actual commercial DV FEL/MEL samples are still to be tested
on the target environment. The automated suite covers real SDR/HDR/HLG MKVs,
all HDR policy classifications and synthetic binary DV extension fixtures
(including deliberate config/payload corruption); synthetic fixtures are not
a claim of full Dolby Vision playback certification.

History displays successful remux notes in green, informational notes in muted
text, fallback/recovery advisories in amber, and actual errors in red. Existing
completed jobs are rendered the same way without modifying their records.
Worker logs report elapsed time at source audit, remux, candidate audit, verified
replacement and inventory refresh boundaries to help correlate slow I/O or
memory pressure. These diagnostics do not change cache or swap policy.
