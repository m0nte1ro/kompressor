"""Contract tests for the narrowly scoped default-flag exception."""
from copy import deepcopy
from pathlib import Path
import unittest
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from pydantic import ValidationError

from app.models.subtitles import SubtitleCleanupRequest
from app.models.probe import MediaProbeResult, StreamFacts
from app.services.subtitles import subtitle_reasons
from app.services.errors import Conflict
from app.workers.ffmpeg import FFmpegEncoder
from app.workers.subtitle_remux import (ffmpeg_plan, metadata_errors, mkv_plan,
                                         packet_errors, raw_probe, retained_streams)


class SubtitleDefaultTests(unittest.TestCase):
    def setUp(self):
        self.raw = {"streams": [
            {"index": 0, "codec_type": "video", "disposition": {"default": 1}},
            {"index": 1, "codec_type": "audio", "disposition": {"default": 1}},
            {"index": 7, "codec_type": "subtitle", "disposition": {"default": 1, "forced": 1}},
            {"index": 8, "codec_type": "subtitle", "disposition": {"default": 0}},
            {"index": 9, "codec_type": "subtitle", "disposition": {"default": 0, "forced": 0},
             "tags": {"language": "por", "title": "Iberian"}}]}
        self.mkv = {"tracks": [
            {"id": 20 + i, "type": "subtitles" if s["codec_type"] == "subtitle" else s["codec_type"],
             "properties": {"uid": 100 + i, "default_track": bool(s["disposition"]["default"]),
                            "forced_track": bool(s["disposition"].get("forced")), "enabled_track": True}}
            for i, s in enumerate(self.raw["streams"])]}

    def test_plans_expect_only_subtitle_default_flags_to_change(self):
        original, original_mkv = deepcopy(self.raw), deepcopy(self.mkv)
        retained = retained_streams(self.raw, [7, 9], 9)
        args, tracks = mkv_plan("mkvmerge", Path("/film.mkv"), self.raw, self.mkv, [7, 9], 9)
        ffmpeg = ffmpeg_plan("ffmpeg", Path("/film.mkv"), retained)
        self.assertEqual([s["index"] for s in retained], [0, 1, 7, 9])
        self.assertEqual([s["disposition"]["default"] for s in retained], [1, 1, 0, 1])
        self.assertEqual([ffmpeg[ffmpeg.index(f"-disposition:{i}") + 1] for i in range(4)],
                         ["default", "default", "forced", "default"])
        self.assertEqual([args[i + 1] for i, arg in enumerate(args) if arg == "--default-track-flag"],
                         ["20:1", "21:1", "22:0", "24:1"])
        self.assertEqual([t["properties"]["uid"] for t in tracks], [100, 101, 102, 104])
        self.assertEqual(self.raw, original)
        self.assertEqual(self.mkv, original_mkv)
        output = {"streams": deepcopy(retained)}
        out_mkv = {"tracks": deepcopy(tracks)}
        self.assertFalse(metadata_errors(self.raw, output, retained, self.mkv, out_mkv, tracks))
        # Verify candidates that ignore the requested default or alter other
        # flags/metadata cannot pass even if packet bytes remain identical.
        for i, key, value in [(0, "default", 0), (1, "default", 0), (2, "forced", 0),
                              (2, "default", 1), (3, "default", 0)]:
            bad = deepcopy(output)
            bad["streams"][i]["disposition"][key] = value
            self.assertTrue(metadata_errors(self.raw, bad, retained, self.mkv, out_mkv, tracks))
        bad_mkv = deepcopy(out_mkv)
        bad_mkv["tracks"][3]["properties"]["default_track"] = False
        self.assertTrue(metadata_errors(self.raw, output, retained, self.mkv, bad_mkv, tracks))

    def test_old_behavior_and_invalid_defaults(self):
        retained = retained_streams(self.raw, [7, 9])
        self.assertEqual([s["disposition"]["default"] for s in retained], [1, 1, 1, 0])
        self.assertEqual(len(retained_streams(self.raw, [7, 8, 9], 9)), 5)
        for keep, default in [([7, 9], 8), ([7, 9], 1), ([], 9), ([7, 7], 7), ([7, 8, 9], None)]:
            with self.assertRaises(Conflict):
                retained_streams(self.raw, keep, default)
        self.mkv["tracks"][-1]["properties"]["enabled_track"] = False
        with self.assertRaises(Conflict):
            mkv_plan("mkvmerge", Path("/film.mkv"), self.raw, self.mkv, [7, 9], 9)

    def test_policy_requires_real_change_and_retained_default(self):
        item = SimpleNamespace(path="/film.mkv", revision_id="rev", hardlinks=1,
                               probe=MediaProbeResult(container="matroska,webm", streams=[
            StreamFacts(index=0, kind="video", codec="hevc"),
            StreamFacts(index=7, kind="subtitle", codec="subrip", dispositions={"default": True}),
            StreamFacts(index=9, kind="subtitle", codec="subrip", dispositions={"default": False})]))
        self.assertFalse(subtitle_reasons(item, [], [7, 9], 9))
        self.assertFalse(subtitle_reasons(item, [], [9], 9))
        self.assertTrue(subtitle_reasons(item, [], [7, 9], 7))
        self.assertTrue(subtitle_reasons(item, [], [7, 9]))
        self.assertTrue(subtitle_reasons(item, [], [7], 9))
        self.assertTrue(subtitle_reasons(item, ["Preserve A/V"], [7, 9], 9))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    def test_real_ffmpeg_changes_default_without_changing_packets(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "source.mkv", root / "output.mkv"
            inputs = []
            for i in range(3):
                path = root / f"{i}.srt"
                path.write_text(f"1\n00:00:00,000 --> 00:00:01,000\nExample {i}\n")
                inputs += ["-i", str(path)]
            subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *inputs,
                            "-map", "0:s", "-map", "1:s", "-map", "2:s", "-c", "copy",
                            "-disposition:s:0", "default+forced", "-disposition:s:1", "0",
                            "-disposition:s:2", "0", str(source)], check=True, timeout=15)
            raw = raw_probe("ffprobe", source)
            encoder = FFmpegEncoder("ffmpeg", root)
            for keep in ([0, 2], [0, 1, 2]):
                with self.subTest(keep=keep):
                    retained = retained_streams(raw, keep, 2)
                    command = ffmpeg_plan("ffmpeg", source, retained)
                    subprocess.run([*command[:-1], str(output)], check=True, timeout=15,
                                   capture_output=True)
                    new = raw_probe("ffprobe", output)["streams"]
                    self.assertEqual([s["disposition"] for s in new],
                                     [s["disposition"] for s in retained])
                    before = encoder.remux_packet_hashes("test", "ffprobe", source, retained)
                    after = encoder.remux_packet_hashes("test", "ffprobe", output, new)
                    self.assertFalse(packet_errors(retained, before, after))
                    output.unlink()

    def test_request_default_is_optional_strict_index(self):
        data = {"scope": "movie", "media_id": "id", "revision_id": "rev", "keep_indices": [7, 9]}
        self.assertIsNone(SubtitleCleanupRequest(**data).default_index)
        self.assertEqual(SubtitleCleanupRequest(**data, default_index=9).default_index, 9)
        for value in (True, -1, "9", 9.0):
            with self.assertRaises(ValidationError):
                SubtitleCleanupRequest(**data, default_index=value)


if __name__ == "__main__":
    unittest.main()
