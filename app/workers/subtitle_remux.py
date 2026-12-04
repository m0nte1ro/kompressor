"""Lossless MKV subtitle cleanup, using MKVToolNix and guarded source replacement."""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from app.models.inventory import ScanSnapshot
from app.models.queue import QueueJob, ReplacementJournal
from app.services.errors import Conflict
from app.services.reconciliation import ReconciliationService
from app.services.subtitles import subtitle_reasons, subtitle_tracks
from app.workers.ffmpeg import EncodingCancelled, MKV_STATISTICS_TAGS, statistics_name
from app.workers.replacement import replacement_reasons
from app.workers.matroska_extensions import inspect_extensions, extension_errors

if TYPE_CHECKING:
    from app.workers.real import RealEncoderWorker

log = logging.getLogger(__name__)
MARGIN = 256 * 1024 * 1024
TRACK_TYPES = {"video": "video", "audio": "audio", "subtitle": "subtitles"}


def read_json(command: list[str], timeout: float = 30) -> dict:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                                stdin=subprocess.DEVNULL, check=False)
        if result.returncode:
            raise Conflict(f"Media identification failed ({result.returncode}): {result.stderr[-500:]}")
        value = json.loads(result.stdout)
        if not isinstance(value, dict):
            raise ValueError("Expected a JSON object.")
        return value
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise Conflict(f"Media identification failed: {error}") from error


def raw_probe(binary: str, path: Path) -> dict:
    return read_json([binary, "-v", "error", "-protocol_whitelist", "file,pipe",
                      "-show_streams", "-show_chapters", "-show_format",
                      "-show_data_hash", "sha256", "-of", "json", "-i", str(path)])


def identify(binary: str, path: Path) -> dict:
    value = read_json([binary, "-J", str(path)])
    container = value.get("container") or {}
    if not container.get("recognized") or not container.get("supported") or value.get("errors") or value.get("warnings"):
        raise Conflict("MKVToolNix cannot identify this source without warnings.")
    return value


def retained_streams(raw: dict, keep: list[int]) -> list[dict]:
    streams = raw.get("streams", [])
    subtitle_ids = {s["index"] for s in streams if s["codec_type"] == "subtitle"}
    if not set(keep) < subtitle_ids or len(set(keep)) != len(keep):
        raise Conflict("The selected subtitle streams no longer match the source.")
    if any(s["codec_type"] not in {*TRACK_TYPES, "attachment"} for s in streams):
        raise Conflict("Unsupported stream type.")
    return [s for s in streams if s["codec_type"] != "subtitle" or s["index"] in keep]


def mkv_plan(binary: str, path: Path, raw: dict, mkv: dict, keep: list[int]) -> tuple[list[str], list[dict]]:
    retained = retained_streams(raw, keep)
    streams = [s for s in raw["streams"] if s["codec_type"] != "attachment"]
    tracks = mkv.get("tracks", [])
    # FFprobe stream indices are NOT MKVToolNix IDs. Match ordered stream kinds,
    # preserve the original Matroska track UIDs, then verify every retained stream
    # against the exact FFprobe selection using hashes (wrong order fails closed).
    if len(streams) != len(tracks) or any(TRACK_TYPES[s["codec_type"]] != t["type"]
                                           for s, t in zip(streams, tracks)):
        raise Conflict("FFprobe and MKVToolNix disagree about track ordering.")
    retained_ids = {s["index"] for s in retained}
    kept_tracks = [t for s, t in zip(streams, tracks) if s["index"] in retained_ids]
    subtitle_ids = [str(t["id"]) for t in kept_tracks if t["type"] == "subtitles"]
    args = [binary, "--gui-mode", "-o", "{output}",
            "--track-order", ",".join(f"0:{t['id']}" for t in kept_tracks)]
    args.extend(["--subtitle-tracks", ",".join(subtitle_ids)] if subtitle_ids else ["--no-subtitles"])
    for t in kept_tracks:
        props = t.get("properties", {})
        for key, option in (("default_track", "--default-track-flag"), ("forced_track", "--forced-display-flag")):
            if key in props:
                args.extend([option, f"{t['id']}:{int(bool(props[key]))}"])
    args.append(str(path))
    return args, kept_tracks


def comparable_tags(tags: dict | None, *, container: bool = False) -> dict:
    return {key.lower(): value for key, value in (tags or {}).items()
            if statistics_name(key) not in MKV_STATISTICS_TAGS
            and not (container and key.lower() in {"encoder", "creation_time"})}


def metadata_errors(source: dict, output: dict, retained: list[dict],
                    mkv_source: dict, mkv_output: dict, kept_tracks: list[dict]) -> list[str]:
    errors: list[str] = []
    actual = output.get("streams", [])
    if len(actual) != len(retained):
        return ["Output stream count differs from the requested retained streams."]
    # Attachments are enumerated after media tracks by FFprobe, and must have
    # matching binary extradata hashes (font/image bytes), not merely names.
    keys = ("codec_type", "codec_name", "profile", "width", "height", "pix_fmt",
            "color_range", "color_space", "color_transfer", "color_primaries",
            "channels", "channel_layout", "sample_rate", "extradata_hash", "side_data_list")
    for old, new in zip(retained, actual):
        if any(old.get(key) != new.get(key) for key in keys):
            errors.append(f"Codec, private data or signalling changed for stream #{old['index']}.")
        if old.get("disposition", {}) != new.get("disposition", {}):
            errors.append(f"Track flags changed for stream #{old['index']}.")
        tags = comparable_tags(old.get("tags"))
        new_tags = comparable_tags(new.get("tags"))
        if any(new_tags.get(key) != value for key, value in tags.items()):
            errors.append(f"Track metadata changed for stream #{old['index']}.")
        if old["codec_type"] == "attachment" and not old.get("extradata_hash"):
            errors.append(f"Attachment #{old['index']} has no binary digest.")
    chapters = lambda raw: [(c.get("start_time"), c.get("end_time"), c.get("tags", {}))
                            for c in raw.get("chapters", [])]
    if chapters(source) != chapters(output):
        errors.append("Chapter timestamps or metadata changed.")
    tags = comparable_tags(source.get("format", {}).get("tags"), container=True)
    new_tags = comparable_tags(output.get("format", {}).get("tags"), container=True)
    if any(new_tags.get(key) != value for key, value in tags.items()):
        errors.append("Container metadata changed.")
    new_tracks = mkv_output.get("tracks", [])
    if len(new_tracks) != len(kept_tracks):
        errors.append("Matroska track count differs.")
    else:
        properties = ("uid", "codec_id", "codec_private_data", "language", "language_ietf", "track_name",
                      "default_track", "forced_track", "enabled_track", "flag_hearing_impaired",
                      "flag_visual_impaired", "flag_text_descriptions", "flag_original", "flag_commentary",
                      "color_transfer_characteristics", "color_primaries", "color_matrix_coefficients",
                      "color_range", "max_content_light", "max_frame_light")
        for old, new in zip(kept_tracks, new_tracks):
            props, actual_props = old.get("properties", {}), new.get("properties", {})
            if old["type"] != new["type"] or old.get("codec") != new.get("codec") or any(
                    key in props and props[key] != actual_props.get(key) for key in properties):
                errors.append(f"Matroska track metadata changed for track ID {old['id']}.")
    attachments = lambda value: [(a.get("file_name"), a.get("content_type"), a.get("size"),
                                  a.get("description")) for a in value.get("attachments", [])]
    if attachments(mkv_source) != attachments(mkv_output):
        errors.append("Matroska attachments changed.")
    return errors


def identity(path: Path) -> tuple[int, int, int, int, int, int]:
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink


def refresh_inventory(worker: RealEncoderWorker, job: QueueJob, journal: ReplacementJournal) -> None:
    reference = job.source_reference
    if reference is None or reference.root_id is None or reference.relative_path is None:
        raise Conflict("No captured source reference for inventory update.")
    path = Path(journal.target)
    current = identity(path)
    if current[:2] != (journal.incoming_device, journal.incoming_inode):
        raise Conflict("Replacement changed before inventory refresh.")
    facts = worker.probe.inspect(path)
    if identity(path) != current:
        raise Conflict("Replacement changed during inventory probe.")
    repository = worker.source.inventory
    observation = worker.source.observe(reference.root_id, reference.relative_path)
    if observation is None or observation.inode != current[1] or observation.size != current[2] or observation.mtime_ns != current[3]:
        raise Conflict("Replacement is not at the captured library path.")
    observed = observation.model_copy(update={"probe": facts})
    ReconciliationService(repository).reconcile(ScanSnapshot(
        root_id=reference.root_id, sequence=repository.scan_sequence(reference.root_id) + 1,
        status="partial", files=[observed]))


def execute_subtitle_cleanup(worker: RealEncoderWorker, job: QueueJob, entry) -> None:
    queue = worker.queue
    reference = job.source_reference
    assert queue is not None and reference is not None
    item = entry.item
    reasons = subtitle_reasons(item, entry.tags, job.subtitle_keep_indices)
    if reasons:
        raise Conflict(" ".join(reasons))
    worker.guard.before_processing(reference)
    source = worker.source.path_for(reference)
    if source is None or source.is_symlink():
        raise Conflict("Source path unavailable.")
    original = identity(source)
    if reference.ctime_ns is not None and reference.ctime_ns != original[4]:
        raise Conflict("Source changed since scanning. Rescan and review.")
    if errors := replacement_reasons(source):
        raise Conflict(" ".join(errors))
    workspace = worker.encoder.workspace_root
    if shutil.disk_usage(workspace).free < original[2] + MARGIN:
        raise Conflict("Not enough workspace space for a full-size remux.")
    same_device = workspace.stat().st_dev == source.parent.stat().st_dev
    required = original[2] * (2 if same_device else 1) + MARGIN
    if shutil.disk_usage(source.parent).free < required:
        raise Conflict("Not enough media filesystem space for a verified replacement.")
    fresh = worker.probe.inspect(source)
    if [s.model_dump() for s in subtitle_tracks(fresh)] != [s.model_dump() for s in subtitle_tracks(item.probe)]:
        raise Conflict("Subtitle metadata changed since selection; rescan and review.")
    if reasons := subtitle_reasons(item.model_copy(update={"probe": fresh}), entry.tags, job.subtitle_keep_indices):
        raise Conflict(" ".join(reasons))
    ffprobe = worker.probe.binary
    raw = raw_probe(ffprobe, source)
    mkv = identify(worker.mkvmerge_binary, source)
    retained = retained_streams(raw, job.subtitle_keep_indices)
    command, kept_tracks = mkv_plan(worker.mkvmerge_binary, source, raw, mkv, job.subtitle_keep_indices)

    def check_original():
        worker.guard.before_replacement(reference)
        if identity(source) != original:
            raise Conflict("Source changed during subtitle cleanup.")
        if "Preserve A/V" in worker.catalog.find(job.media_id, job.scope).tags:
            raise Conflict("Preserve A/V protection was applied during cleanup.")

    check_original()
    output = worker.encoder.remux_subtitles(job, source, command,
                                            lambda p, elapsed: worker._report_progress(job.id, p, elapsed))
    if not queue.set_real_validating(job.id, str(output.final_path)):
        raise EncodingCancelled("Subtitle cleanup stopped before validation.")
    dst = raw_probe(ffprobe, output.partial_path)
    out_mkv = identify(worker.mkvmerge_binary, output.partial_path)
    errors = metadata_errors(raw, dst, retained, mkv, out_mkv, kept_tracks)
    def check_cancelled():
        if worker._stop.is_set() or worker.cancelled_by_request(job.id):
            raise EncodingCancelled("Subtitle cleanup stopped during lossless verification.")

    if not errors:
        before = worker.encoder.remux_packet_hashes(job.id, ffprobe, source, retained)
        after = worker.encoder.remux_packet_hashes(job.id, ffprobe, output.partial_path, dst["streams"])
        if before != after:
            errors.append("One or more retained video, audio or subtitle packet sequences differ.")
    if not errors:
        # ffprobe cannot expose every opaque Matroska extension byte. Audit the
        # actual dvcC/dvvC mappings, mastering metadata and BlockAdditional
        # contents, including any external-to-bitstream DV enhancement data.
        uids = [t.get("properties", {}).get("uid") for t in kept_tracks]
        if any(not isinstance(uid, int) or uid <= 0 for uid in uids):
            raise Conflict("Missing stable Matroska TrackUID for lossless validation.")
        source_extensions = inspect_extensions(source, check_cancelled)
        output_extensions = inspect_extensions(output.partial_path, check_cancelled)
        errors.extend(extension_errors(source_extensions, output_extensions, uids))
    if errors:
        queue.record_validation_errors(job.id, errors)
        raise Conflict("Lossless validation failed: " + "; ".join(errors))
    check_original()
    if worker._stop.is_set() or worker.cancelled_by_request(job.id):
        raise EncodingCancelled("Subtitle cleanup stopped before replacement.")
    final = worker.encoder.promote(job.id, output)
    final_identity = identity(final)
    journal = worker.replacer.plan(job.id, source, final_identity[2])
    if not queue.set_real_replacing(job.id, journal):
        raise EncodingCancelled("Subtitle cleanup stopped before replacement.")

    def before_swap():
        check_original()
        if identity(final) != final_identity:
            raise Conflict("Validated output changed before source replacement.")

    def verify(path):
        return metadata_errors(raw, raw_probe(ffprobe, path), retained, mkv,
                               identify(worker.mkvmerge_binary, path), kept_tracks)

    notes = worker.replacer.replace(journal, final, before_swap=before_swap, verify=verify,
                                    save=lambda state: queue.update_replacement(job.id, state),
                                    should_abort=worker._stop.is_set)
    try:
        refresh_inventory(worker, job, journal)
    except Exception:
        log.exception("Verified subtitle replacement completed but inventory refresh failed")
        notes.append("Source replaced and verified; rescan to refresh the subtitle inventory.")
    notes.append(f"Lossless subtitle cleanup: {job.subtitle_removed_count} removed, {len(job.subtitle_keep_indices)} kept.")
    completed = worker._persist("record the completed remux", lambda: queue.complete_real_job(
        job.id, str(source), final_identity[2], source_replaced=True, notes=notes))
    if completed:
        worker.encoder.cleanup(job.id, remove_final=True)
    elif completed is False:
        # Keep the verified journal and workspace for startup recovery.
        log.error("Verified subtitle replacement could not be recorded: %s", job.id)
