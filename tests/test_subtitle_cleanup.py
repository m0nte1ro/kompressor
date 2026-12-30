"""Real MKV fixtures and scheduler/API safety regressions for subtitle cleanup."""
from pathlib import Path
import json
import os
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.container import build_media_processor
from app.main import create_app
from app.models.queue import QueueJob
from app.services.subtitles import subtitle_reasons
from app.tools.audio_cleanup import streamhash
from app.workers.lane_lock import acquire_lane
from app.workers.subtitle_remux import mkv_plan, raw_probe, retained_streams
from app.services.errors import Conflict
from tests.test_filesystem_discovery import scan


@pytest.fixture
def library(tmp_path, request):
    if any(not shutil.which(binary) for binary in ("ffmpeg", "ffprobe", "mkvmerge")):
        pytest.skip("FFmpeg and MKVToolNix are required for real-media tests.")
    movies = tmp_path / "movies"
    movies.mkdir()
    target = movies / "Subtitle Fixture (2020).mkv"
    subtitles = []
    for i, line in enumerate(("English dialogue", "Portuguese dialogue", "French dialogue")):
        p = tmp_path / f"track{i}.srt"
        p.write_text(f"1\n00:00:00,000 --> 00:00:01,000\n{line}\n", encoding="utf-8")
        subtitles.append(p)
    attachment = tmp_path / "attachment.txt"
    attachment.write_text("Preserve these attachment bytes.", encoding="utf-8")
    chapters = tmp_path / "chapters.txt"
    chapters.write_text(";FFMETADATA1\ntitle=Subtitle fixture\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=2000\ntitle=Chapter 1\n")
    command = ["ffmpeg", "-v", "error", "-nostdin",
               "-f", "lavfi", "-i", "testsrc2=s=128x72:r=5:d=2",
               "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
               "-f", "lavfi", "-i", "sine=frequency=660:duration=2"]
    for p in subtitles:
        command += ["-i", str(p)]
    profile = getattr(request, "param", "sdr")
    if profile == "sdr":
        video_options = ["-c:v", "libx264", "-pix_fmt", "yuv420p",
                         "-x264-params", "colorprim=bt709:transfer=bt709:colormatrix=bt709",
                         "-color_range", "tv", "-color_primaries", "bt709",
                         "-color_trc", "bt709", "-colorspace", "bt709"]
    elif profile == "hevc-webdl":
        video_options = ["-c:v", "libx265", "-pix_fmt", "yuv420p",
                         "-x265-params", "pools=1:frame-threads=1:log-level=error:aud=1:repeat-headers=1:colorprim=bt709:transfer=bt709:colormatrix=bt709",
                         "-color_range", "tv", "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
    else:
        transfer = "arib-std-b67" if profile == "hlg" else "smpte2084"
        x265 = f"pools=1:frame-threads=1:log-level=error:colorprim=bt2020:transfer={transfer}:colormatrix=bt2020nc"
        if profile != "hlg":
            x265 += ":hdr10=1:master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1):max-cll=1000,400"
        video_options = ["-c:v", "libx265", "-pix_fmt", "yuv420p10le",
                         "-x265-params", x265, "-color_range", "tv",
                         "-color_primaries", "bt2020", "-color_trc", transfer, "-colorspace", "bt2020nc"]
    command += ["-f", "ffmetadata", "-i", str(chapters), "-map", "0:v"]
    if profile == "hdr10-two-video":
        command += ["-map", "0:v"]
    command += ["-map", "1:a", "-map", "2:a", "-map", "3:s", "-map", "4:s", "-map", "5:s",
                "-map_metadata", "6", "-map_chapters", "6", *video_options,
                "-c:a", "aac", "-c:s", "srt",
                "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=por",
                "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=English Forced",
                "-metadata:s:s:1", "language=por", "-metadata:s:s:1", "title=Portuguese",
                "-metadata:s:s:2", "language=fre",
                "-disposition:s:0", "default+forced", "-disposition:s:1", "0", "-disposition:s:2", "0",
                "-attach", str(attachment), "-metadata:s:t:0", "mimetype=text/plain", str(target)]
    subprocess.run(command, check=True, capture_output=True, timeout=45)
    if profile not in ("sdr", "hevc-webdl"):
        # Establish a normal MKVToolNix-authored HDR source (as found in UHD
        # REMUX libraries); the second mux must preserve this signalling.
        normalized = tmp_path / "normalized.mkv"
        subprocess.run(["mkvmerge", "-o", str(normalized), str(target)],
                       check=True, capture_output=True, timeout=30)
        os.replace(normalized, target)
    workspace = tmp_path / "workspace"
    (workspace / "jobs").mkdir(parents=True)
    config = Settings(media_backend="filesystem", movies_root=movies, shows_root=None,
                      cartoons_root=None, cartoons_filmes_root=None,
                      workspace_root=workspace, database_path=tmp_path / "data" / "state.sqlite3")
    return config, target


def preview(client):
    item = client.get("/api/library").json()["movies"][0]
    return item, client.get(f"/api/media/movie/{item['id']}/subtitles").json()


def payload(item, plan, keep):
    return {"scope": "movie", "media_id": item["id"], "revision_id": plan["revision_id"],
            "keep_indices": keep}


def run_job(config, job_id):
    processor = build_media_processor(config, process_role="worker", worker_backend="remux")
    worker = processor.queue.worker
    job = processor.queue.claim_next("remux")
    assert job and job.id == job_id
    worker._run_job(job)
    return processor.queue.repository.get(job_id)


def test_real_remux_preserves_video_audio_subtitles_flags_attachments_chapters_and_revision(library):
    config, target = library
    original = raw_probe("ffprobe", target)
    kept_original = [s for s in original["streams"] if s["codec_type"] in ("video", "audio")
                     or (s["codec_type"] == "subtitle" and s["tags"]["language"] in ("eng", "por"))]
    hashes = [streamhash(target, s["index"], "ffmpeg") for s in kept_original]
    sidecar = target.with_suffix(".pt.srt")
    sidecar.write_text("External subtitles must not change.")
    with acquire_lane(config.database_path, "remux"), TestClient(create_app(config=config)) as client:
        assert scan(client).json()["state"] == "completed"
        item, plan = preview(client)
        assert plan["eligible"], (plan["reasons"], item.get("hdr"), original["streams"][0])
        assert len(plan["tracks"]) == 3
        assert 'id="subtitles-dialog"' in client.get("/movies").text
        assert 'data-subtitles' in client.get("/movies").text
        keep = [s["index"] for s in plan["tracks"] if s["language"] in ("eng", "por")]
        request = payload(item, plan, keep)
        response = client.post("/api/subtitle-cleanup", json=request)
        assert response.status_code == 201, response.text
        job = response.json()
        assert job["preset"] is None and job["backend"] == "remux"
        assert job["subtitle_removed_count"] == 1
        assert client.post("/api/subtitle-cleanup", json=request).status_code == 409
        assert client.post("/api/queue", json={"scope": "movie", "media_ids": [item["id"]],
                          "preset_id": "movie-streaming-quality"}).json()["excluded"]
        assert any(l["backend"] == "remux" and l["queued"][0]["id"] == job["id"]
                   for l in client.get("/api/queue").json()["lanes"])
        result = run_job(config, job["id"])
        assert result.status == "completed", (result.error_message, result.validation_errors)
        assert result.source_replaced and result.output_path == str(target)
        assert result.preset is None
        new_item, new_plan = preview(client)
        assert new_item["id"] == item["id"]
        assert new_item["revision_id"] != item["revision_id"]
        assert len(new_plan["tracks"]) == 2
        assert client.post("/api/subtitle-cleanup", json=request).status_code == 409
        out = raw_probe("ffprobe", target)
        actual = [s for s in out["streams"] if s["codec_type"] != "attachment"]
        assert [streamhash(target, s["index"], "ffmpeg") for s in actual] == hashes
        assert [s["tags"]["language"] for s in actual if s["codec_type"] == "subtitle"] == ["eng", "por"]
        assert actual[-2]["disposition"]["forced"] == 1
        assert actual[-2]["disposition"]["default"] == 1
        assert actual[-1]["disposition"]["default"] == 0
        assert out["chapters"][0]["tags"]["title"] == "Chapter 1"
        assert next(s["extradata_hash"] for s in out["streams"] if s["codec_type"] == "attachment") == next(
            s["extradata_hash"] for s in original["streams"] if s["codec_type"] == "attachment")
        assert sidecar.read_text() == "External subtitles must not change."
        assert not list(target.parent.glob(".*.kompressor-*"))
        assert client.post(f"/api/queue/{job['id']}/replace-source").status_code == 409


def test_removing_all_requires_explicit_confirmation_and_validation_failure_preserves_original(library, monkeypatch):
    config, target = library
    before = target.read_bytes()
    with acquire_lane(config.database_path, "remux"), TestClient(create_app(config=config)) as client:
        assert scan(client).json()["state"] == "completed"
        item, plan = preview(client)
        request = payload(item, plan, [])
        assert client.post("/api/subtitle-cleanup", json=request).status_code in (400, 409, 422)
        response = client.post("/api/subtitle-cleanup", json={**request, "confirm_remove_all": True})
        assert response.status_code == 201, response.text
        from app.workers import subtitle_remux
        monkeypatch.setattr(subtitle_remux, "metadata_errors", lambda *args: ["Injected validation mismatch"])
        result = run_job(config, response.json()["id"])
        assert result.status == "failed"
        assert "Injected validation mismatch" in result.error_message
        assert target.read_bytes() == before
        assert not list(target.parent.glob(".*.kompressor-*"))


def test_queued_remux_cannot_use_unknown_indices_and_restarts_from_zero(library):
    config, target = library
    before = target.read_bytes()
    with acquire_lane(config.database_path, "remux"), TestClient(create_app(config=config)) as client:
        assert scan(client).json()["state"] == "completed"
        item, plan = preview(client)
        keep = [plan["tracks"][0]["index"]]
        for invalid in ([0], [999], keep + keep, [s["index"] for s in plan["tracks"]]):
            assert client.post("/api/subtitle-cleanup", json=payload(item, plan, invalid)).status_code == 409
        response = client.post("/api/subtitle-cleanup", json=payload(item, plan, keep))
        assert response.status_code == 201, response.text
        id = response.json()["id"]
        first = build_media_processor(config, process_role="worker", worker_backend="remux")
        assert first.queue.claim_next("remux").id == id
        assert first.queue.repository.get(id).status == "encoding"
        restarted = build_media_processor(config, process_role="worker", worker_backend="remux")
        job = restarted.queue.repository.get(id)
        assert job.status == "queued" and job.progress == 0
        assert job.subtitle_keep_indices == keep
        assert target.read_bytes() == before
        assert client.post("/api/queue/workers/remux/pause").status_code == 200
        assert restarted.queue.claim_next("remux") is None
        assert client.post("/api/queue/workers/remux/resume").status_code == 200
        assert restarted.queue.claim_next("remux").id == id


def test_hardlinked_source_refused_before_any_mutation(library):
    config, target = library
    os.link(target, target.parent / "Other (2020).mkv")
    before = target.read_bytes()
    with acquire_lane(config.database_path, "remux"), TestClient(create_app(config=config)) as client:
        assert scan(client).json()["state"] == "completed"
        item, plan = preview(client)
        assert not plan["eligible"]
        assert "hardlink" in " ".join(plan["reasons"]).lower()
        assert client.post("/api/subtitle-cleanup", json=payload(item, plan, [plan["tracks"][0]["index"]])).status_code == 409
        assert target.read_bytes() == before


def test_remux_policy_is_separate_from_compression_for_all_hdr_formats():
    from app.models.media import Movie
    from app.models.probe import MediaProbeResult, StreamFacts
    probe = MediaProbeResult(container="matroska,webm", streams=[
        StreamFacts(index=0, kind="video", codec="hevc"),
        StreamFacts(index=1, kind="subtitle", codec="subrip"),
        StreamFacts(index=2, kind="subtitle", codec="subrip")])
    item = Movie(id="movie", revision_id="revision", name="REMUX", source="REMUX",
                 path="/media/movie.mkv", width=1920, height=1080, resolution="1080p",
                 video_codec="hevc", video_bitrate=None, duration_seconds=10,
                 size=1000, hardlinks=1, probe=probe, processing_supported=False)
    assert not subtitle_reasons(item, ["Preserve Audio", "Preserve Video"], [1])
    assert subtitle_reasons(item, ["Preserve A/V"], [1])
    for hdr in (None, "hdr10", "dolby_vision", "dolby_vision_hdr10", "hdr10plus", "unknown", "hlg"):
        assert not subtitle_reasons(item.model_copy(update={"hdr": hdr}), [], [1])
    from app.models.probe import HDRSignalling
    for signalling in (HDRSignalling(transfer="smpte2084", primaries="bt2020", bit_depth=10),
                        HDRSignalling(dolby_vision_rpu=True, dolby_vision_config={"dv_profile": 7}),
                        HDRSignalling(hdr10plus_metadata=True)):
        altered = probe.model_copy(update={"streams": [
            probe.streams[0].model_copy(update={"hdr": signalling}), *probe.streams[1:]]})
        assert not subtitle_reasons(item.model_copy(update={"probe": altered}), [], [1])


def test_mkvtoolnix_ids_are_not_ffprobe_indices():
    raw = {"streams": [{"index": 0, "codec_type": "video"},
                       {"index": 7, "codec_type": "subtitle"},
                       {"index": 9, "codec_type": "subtitle"}]}
    mkv = {"tracks": [{"id": 20, "type": "video"}, {"id": 21, "type": "subtitles"},
                      {"id": 22, "type": "subtitles"}]}
    args, tracks = mkv_plan("mkvmerge", Path("/movie.mkv"), raw, mkv, [9])
    assert args[args.index("--subtitle-tracks") + 1] == "22"
    assert [t["id"] for t in tracks] == [20, 22]
    args, _ = mkv_plan("mkvmerge", Path("/movie.mkv"), raw, mkv, [])
    assert "--no-subtitles" in args
    with pytest.raises(Conflict):
        retained_streams(raw, [20])


@pytest.mark.parametrize("library,expected_hdr,video_count", [
    ("hdr10", "hdr10", 1), ("hlg", "hlg", 1), ("hdr10-two-video", "hdr10", 2),
], indirect=["library"])
def test_real_hevc_hdr_remux_preserves_every_video_track(library, expected_hdr, video_count):
    from app.workers.ffmpeg import FFmpegEncoder
    from app.workers.matroska_extensions import inspect_extensions, extension_errors
    from app.workers.subtitle_remux import identify
    config, target = library
    original = raw_probe("ffprobe", target)
    source_extensions = inspect_extensions(target)
    with acquire_lane(config.database_path, "remux"), TestClient(create_app(config=config)) as client:
        assert scan(client).json()["state"] == "completed"
        item, plan = preview(client)
        assert plan["hdr"] == expected_hdr
        assert plan["eligible"], plan["reasons"]
        keep = [s["index"] for s in plan["tracks"] if s["language"] in ("eng", "por")]
        retained = retained_streams(original, keep)
        expected = [streamhash(target, s["index"], "ffmpeg") for s in retained
                    if s["codec_type"] != "attachment"]
        response = client.post("/api/subtitle-cleanup", json=payload(item, plan, keep))
        assert response.status_code == 201, response.text
        result = run_job(config, response.json()["id"])
        assert result.status == "completed", (result.error_message, result.validation_errors)
        assert result.source_replaced
        output = raw_probe("ffprobe", target)
        videos = [s for s in output["streams"] if s["codec_type"] == "video"]
        assert len(videos) == video_count
        assert all(s["codec_name"] == "hevc" and s["pix_fmt"] == "yuv420p10le" for s in videos)
        assert [streamhash(target, s["index"], "ffmpeg") for s in output["streams"]
                if s["codec_type"] != "attachment"] == expected
        uids = [t["properties"]["uid"] for t in identify("mkvmerge", target)["tracks"]]
        assert not extension_errors(source_extensions, inspect_extensions(target), uids)
        new_item, new_plan = preview(client)
        assert new_item["revision_id"] != item["revision_id"]
        assert new_plan["hdr"] == expected_hdr and len(new_plan["tracks"]) == 2


def test_hdr_extension_failure_preserves_original(library, monkeypatch):
    config, target = library
    before = target.read_bytes()
    with acquire_lane(config.database_path, "remux"), TestClient(create_app(config=config)) as client:
        assert scan(client).json()["state"] == "completed"
        item, plan = preview(client)
        response = client.post("/api/subtitle-cleanup",
                               json=payload(item, plan, [plan["tracks"][0]["index"]]))
        assert response.status_code == 201, response.text
        from app.workers import subtitle_remux
        monkeypatch.setattr(subtitle_remux, "extension_errors",
                            lambda *args: ["Dolby Vision configuration changed"])
        result = run_job(config, response.json()["id"])
        assert result.status == "failed"
        assert "Dolby Vision configuration changed" in result.error_message
        assert target.read_bytes() == before
        assert not list(target.parent.glob(".*.kompressor-*"))


def test_ffmpeg_plan_maps_only_retained_streams_and_never_encodes():
    from app.workers.ffmpeg import PacketAudit
    from app.workers.subtitle_remux import ffmpeg_plan, packet_errors
    streams = [{"index": 0, "codec_type": "video", "codec_name": "hevc"},
               {"index": 2, "codec_type": "subtitle", "codec_name": "subrip",
                "disposition": {"default": 1, "forced": 1}},
               {"index": 6, "codec_type": "attachment"}]
    command = ffmpeg_plan("ffmpeg", Path("/film.mkv"), streams)
    assert [command[i+1] for i, x in enumerate(command) if x == "-map"] == ["0:0", "0:2", "0:6"]
    assert command[command.index("-c")+1] == "copy"
    assert command[command.index("-fflags")+1] == "-autobsf"
    assert command[command.index("-disposition:1")+1] == "default+forced"
    video = PacketAudit(2, "a", "p", "d", "t")
    subtitle = PacketAudit(3, "b", "p", "d", "t")
    errors = packet_errors(streams, [video, subtitle], [PacketAudit(2, "x", "p", "d", "t"), subtitle])
    assert len(errors) == 1 and "stream #0 (video/hevc)" in errors[0]


@pytest.mark.parametrize("library", ["sdr", "hevc-webdl"], indirect=True)
def test_ffmpeg_primary_can_succeed_without_mkvmerge_remux(library, monkeypatch):
    from app.workers.ffmpeg import FFmpegEncoder
    config, target = library
    # No complex chapter/attachment mapping in this regression, as in the
    # user's failing HEVC/AAC/SRT WEB-DL. Use real mux/packet/UID audits.
    simple = target.with_name("simple.mkv")
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(target), "-map", "0:v",
                    "-map", "0:a", "-map", "0:s", "-map_chapters", "-1",
                    "-c", "copy", str(simple)], check=True)
    os.replace(simple, target)
    original = raw_probe("ffprobe", target)
    original_streams = [s for s in original["streams"] if s["codec_type"] != "subtitle"]
    original_streams += [next(s for s in original["streams"] if s["codec_type"] == "subtitle")]
    expected = [streamhash(target, s["index"], "ffmpeg") for s in original_streams]
    calls = []
    run = FFmpegEncoder.remux_subtitles
    def observe(self, job, source, command, progress, **kwargs):
        calls.append(command[0])
        return run(self, job, source, command, progress, **kwargs)
    monkeypatch.setattr(FFmpegEncoder, "remux_subtitles", observe)
    with acquire_lane(config.database_path, "remux"), TestClient(create_app(config=config)) as client:
        assert scan(client).json()["state"] == "completed"
        item, plan = preview(client)
        response = client.post("/api/subtitle-cleanup", json=payload(item, plan, [plan["tracks"][0]["index"]]))
        assert response.status_code == 201, response.text
        result = run_job(config, response.json()["id"])
        assert result.status == "completed", (result.error_message, result.validation_errors)
        assert calls == [config.ffmpeg_binary], calls
        assert len(preview(client)[1]["tracks"]) == 1
        assert [streamhash(target, s["index"], "ffmpeg") for s in raw_probe("ffprobe", target)["streams"]] == expected
        assert "Validated remux engine: FFmpeg." in result.reasons


@pytest.mark.parametrize("normalize", [False, True], ids=["ffmpeg-source", "mkvmerge-source"])
def test_rejected_ffmpeg_candidate_falls_back_to_mkvtoolnix(library, monkeypatch, normalize):
    from app.workers import subtitle_remux
    from app.workers.ffmpeg import FFmpegEncoder
    config, target = library
    # MKVToolNix may regenerate AAC timing on its first mux of an FFmpeg source.
    # Also exercise a stable fallback with an MKVToolNix-authored source.
    if normalize:
        normalized = target.with_name("normalized.mkv")
        subprocess.run(["mkvmerge", "-o", str(normalized), str(target)],
                       check=True, capture_output=True, timeout=30)
        os.replace(normalized, target)
    original = target.read_bytes()

    def audio_times(path):
        # Independent oracle for this small fixture, grouped by track to ignore interleaving.
        data = subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "a", "-show_packets",
            "-show_entries", "packet=stream_index,pts_time,dts_time,duration_time",
            "-of", "json", str(path)], timeout=15)
        times = {}
        for packet in json.loads(data)["packets"]:
            times.setdefault(packet["stream_index"], []).append(
                tuple(packet.get(key) for key in ("pts_time", "dts_time", "duration_time")))
        assert len(times) == 2
        return times

    source_times = audio_times(target)
    fallback_times = {}
    calls = []
    run = FFmpegEncoder.remux_subtitles
    def observe(self, job, source, command, progress, **kwargs):
        calls.append(command[0])
        output = run(self, job, source, command, progress, **kwargs)
        if command[0] == config.mkvmerge_binary:
            fallback_times.update(audio_times(output.partial_path))
        return output
    monkeypatch.setattr(FFmpegEncoder, "remux_subtitles", observe)
    def reject(*args):
        raise Conflict("Injected FFmpeg metadata mismatch")
    monkeypatch.setattr(subtitle_remux, "restore_track_headers", reject)
    with acquire_lane(config.database_path, "remux"), TestClient(create_app(config=config)) as client:
        assert scan(client).json()["state"] == "completed"
        item, plan = preview(client)
        response = client.post("/api/subtitle-cleanup", json=payload(item, plan, [plan["tracks"][0]["index"]]))
        assert response.status_code == 201, response.text
        result = run_job(config, response.json()["id"])
        assert calls == [config.ffmpeg_binary, config.mkvmerge_binary]
        assert fallback_times
        if not normalize and source_times != fallback_times:
            assert result.status == "failed"
            assert "MKVToolNix: Retained packet timing differs" in result.error_message
            assert not result.source_replaced
            assert target.read_bytes() == original
            return
        assert fallback_times == source_times
        assert result.status == "completed", (result.error_message, result.validation_errors)
        assert "Validated remux engine: MKVToolNix." in result.reasons
        assert len(preview(client)[1]["tracks"]) == 1


def test_timing_mismatch_prevents_replacement(library, monkeypatch):
    from dataclasses import replace
    from app.workers.ffmpeg import FFmpegEncoder

    config, target = library
    original = target.read_bytes()
    audit = FFmpegEncoder.remux_packet_hashes

    def shift_candidate(self, job_id, ffprobe, path, streams):
        hashes = audit(self, job_id, ffprobe, path, streams)
        if path != target:
            hashes[0] = replace(hashes[0], pts="shifted")
        return hashes

    monkeypatch.setattr(FFmpegEncoder, "remux_packet_hashes", shift_candidate)
    with acquire_lane(config.database_path, "remux"), TestClient(create_app(config=config)) as client:
        assert scan(client).json()["state"] == "completed"
        item, plan = preview(client)
        response = client.post("/api/subtitle-cleanup",
                               json=payload(item, plan, [plan["tracks"][-1]["index"]]))
        assert response.status_code == 201, response.text
        result = run_job(config, response.json()["id"])
        assert result.status == "failed"
        assert "packet timing differs for stream #0" in result.error_message
        assert "PTS" in result.error_message
        assert not result.source_replaced
        assert target.read_bytes() == original


def packet_sequences(path):
    """Independent packet content/timing oracle, keyed by source/output stream index."""
    data = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_packets", "-show_data_hash", "sha256",
        "-show_entries", "packet=stream_index,size,data_hash,pts_time,dts_time,duration_time",
        "-of", "json", str(path)], timeout=15)
    packets = {}
    for packet in json.loads(data)["packets"]:
        packets.setdefault(packet.pop("stream_index"), []).append(packet)
    return packets


@pytest.mark.parametrize("mode", ["combined", "default-only", "fallback"])
def test_explicit_default_remux_preserves_every_other_flag_and_packet(library, monkeypatch, mode):
    from app.workers import subtitle_remux
    from app.workers.subtitle_remux import identify, metadata_errors
    config, target = library
    if mode == "fallback":
        normalized = target.with_name("normalized.mkv")
        subprocess.run(["mkvmerge", "-o", str(normalized), str(target)],
                       check=True, capture_output=True, timeout=30)
        os.replace(normalized, target)
        def reject(*args):
            raise Conflict("Injected FFmpeg metadata mismatch")
        monkeypatch.setattr(subtitle_remux, "restore_track_headers", reject)
    else:
        # Simple WEB-DL with explicit flags; FFmpeg must work without fallback.
        simple = target.with_name("simple.mkv")
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(target), "-map", "0:v",
                        "-map", "0:a", "-map", "0:s", "-map_chapters", "-1",
                        "-c", "copy", "-disposition:s:0", "default+forced",
                        "-disposition:s:1", "0", "-disposition:s:2", "0", str(simple)], check=True)
        os.replace(simple, target)
    original = raw_probe("ffprobe", target)
    mkv = identify("mkvmerge", target)
    before_packets = packet_sequences(target)
    sidecar = target.with_suffix(".pt.srt")
    sidecar.write_bytes(b"untouched external subtitle")
    with acquire_lane(config.database_path, "remux"), TestClient(create_app(config=config)) as client:
        assert scan(client).json()["state"] == "completed"
        item, plan = preview(client)
        assert plan["eligible"], plan["reasons"]
        english, portuguese, french = plan["tracks"]
        assert english["dispositions"]["default"] and english["dispositions"]["forced"]
        assert not portuguese["dispositions"].get("default")
        default = portuguese["index"]
        all_indices = [t["index"] for t in plan["tracks"]]
        keep = all_indices if mode == "default-only" else all_indices[:-1]
        request = payload(item, plan, keep)
        # Both removed and non-subtitle defaults are invalid. No unchanged no-op.
        for invalid in (0, 999, -1, True, "4"):
            assert client.post("/api/subtitle-cleanup", json={**request, "default_index": invalid}).status_code in (409, 422)
        if mode != "default-only":
            assert client.post("/api/subtitle-cleanup", json={**request, "default_index": french["index"]}).status_code == 409
        assert client.post("/api/subtitle-cleanup", json={
            **payload(item, plan, all_indices), "default_index": english["index"]}).status_code == 409
        response = client.post("/api/subtitle-cleanup", json={**request, "default_index": default})
        assert response.status_code == 201, response.text
        job = response.json()
        assert job["subtitle_default_index"] == default
        assert job["subtitle_removed_count"] == len(all_indices) - len(keep)
        result = run_job(config, job["id"])
        assert result.status == "completed", (result.error_message, result.validation_errors)
        assert result.source_replaced and result.subtitle_default_index == default
        assert any(f"Default subtitle set to original stream #{default}." in reason for reason in result.reasons)
        engine = "MKVToolNix" if mode == "fallback" else "FFmpeg"
        assert f"Validated remux engine: {engine}." in result.reasons
        output = raw_probe("ffprobe", target)
        out_mkv = identify("mkvmerge", target)
        retained = retained_streams(original, keep, default)
        _, kept_tracks = mkv_plan("mkvmerge", target, original, mkv, keep, default)
        assert not metadata_errors(original, output, retained, mkv, out_mkv, kept_tracks)
        after_packets = packet_sequences(target)
        for old, new in zip(retained, output["streams"]):
            assert old.get("disposition", {}) == new.get("disposition", {})
            assert before_packets.get(old["index"]) == after_packets.get(new["index"])
        _, updated = preview(client)
        assert len(updated["tracks"]) == len(keep)
        assert [t["language"] for t in updated["tracks"] if t["dispositions"].get("default")] == ["por"]
        assert updated["tracks"][0]["dispositions"]["forced"]
        assert sidecar.read_bytes() == b"untouched external subtitle"
