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
Confirm the final counts to queue a replacement. No batch destructive action.

The Remux Queue is distinct from CPU and GPU. Priority, Move next, pause/resume,
quiet hours, cancellation and recovery use the existing scheduler. Pending jobs
reserve a media file across all lanes. Stop & Skip can interrupt remux/hashing;
the final journalled source swap is not stoppable from the UI.

## Supported sources and safety

- Probed MKV, a captured filesystem revision, one hardlink, writable source
  directory and sufficient workspace/media free space. No arbitrary client path.
- SDR and explicitly confirmed static HDR10; sampling in the current scanner
  cannot establish the absence of dynamic HDR metadata in many HDR10 sources,
  so those sources remain blocked. Dolby Vision (including P7 FEL/MEL), HDR10+,
  HLG and unknown HDR are not yet enabled. No bypass or fallback to encoding.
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

The UI passes FFprobe stream indices plus the inventory revision; only a strict
subset of the actual subtitle indices is accepted. An empty subset requires
explicit confirmation. The worker repeats policy and source checks, probes the
source, identifies MKVToolNix track IDs, checks stream ordering, and runs
`mkvmerge` using an explicit subtitle selection and preserved track order.
There is no decode/encode of retained tracks during remux. FFprobe may decode
a small sample for metadata, and FFmpeg hashes the retained packet data
without re-encoding. MKVToolNix warnings are treated as failures.

Before replacing anything, compare all retained video, audio and subtitle
SHA-256 stream hashes (a full read of source and output), codecs, private data,
track UIDs/flags and supported metadata. Verify chapters and attachments,
including attachment byte digests. Muxer statistics and creation timestamps
may be regenerated. Any disagreement fails closed. SourceReplacer stages a
verified copy on the source filesystem, compares the full copy digest and
journalled rename/rollback, validates metadata again at the actual source
path, and only then removes the original backup. A new inventory revision is
recorded using the existing reconciliation service; a failed refresh reports
the completed replacement and asks for a rescan rather than claiming the
original was preserved. An interrupted non-swap job restarts from zero; a swap
is recovered from its journal. An unknown recovery state needs manual review.
The UI refreshes the library after observing the completed remux.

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
  "confirm_remove_all": false
}
```

Indices are per-file FFprobe indices, not ordinal numbers or MKVToolNix IDs.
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
playback and subtitle list, then try a larger source. Actual dynamic HDR/DV
profiles and the user's storage/player environment require independent
acceptance tests before enabling support. Tests include real MKV files with
multiple audio/subtitle tracks, chapters and attachment data, policy refusals,
revision/duplicate checks, queue restart and injected validation failure.
