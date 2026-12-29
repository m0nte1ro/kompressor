"""Regression tests for the streaming subtitle-remux audit."""
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app.workers.ffmpeg import FFmpegEncoder, FFmpegError
from app.workers.subtitle_remux import packet_errors, raw_probe


class RemuxTimingTests(unittest.TestCase):
    def audit(self, *, index=8, base="1/1000", pts="1000", dts="N/A", duration="250"):
        stream = {"index": index, "time_base": base, "codec_type": "subtitle", "codec_name": "subrip"}
        encoder = FFmpegEncoder("ffmpeg", Path("."))

        def probe(*args, stdout_line):
            stdout_line(f"stream_index={index}|pts={pts}|dts={dts}|duration={duration}|"
                        f"size=12|data_hash=SHA256:{'a' * 64}\n")
            return "", "", 0

        with patch.object(encoder, "_run_owned", probe):
            return encoder.remux_packet_hashes("test", "ffprobe", Path("test.mkv"), [stream])[0]

    def test_exact_rescaling_and_renumbering(self):
        self.assertEqual(self.audit(pts="-1000"), self.audit(index=3, base="1/90000",
                                                             pts="-90000", duration="22500"))

    def test_timing_only_drift_identifies_field_and_original_stream(self):
        retained = [{"index": 8, "codec_type": "subtitle", "codec_name": "subrip"}]
        before = self.audit()
        for field, value in (("pts", "1001"), ("dts", "0"), ("duration", "251")):
            with self.subTest(field=field):
                after = self.audit(index=3, **{field: value})
                self.assertEqual(before.payload, after.payload)
                self.assertEqual(packet_errors(retained, [before], [after]), [
                    f"Retained packet timing differs for stream #8 (subtitle/subrip): {field.upper()}."
                ])

    def test_sub_microsecond_change_and_known_dts_are_checked(self):
        self.assertNotEqual(self.audit(dts="1"), self.audit(dts="2"))
        self.assertNotEqual(self.audit(base="1/10000000"), self.audit(base="1/10000000", pts="1001"))

    def test_invalid_timings_and_time_bases_fail_closed(self):
        for invalid in ({"pts": ""}, {"duration": "?"}, {"dts": "1.5"},
                        {"base": "1/0"}, {"base": "0/1"}, {"base": "-1/1000"}):
            with self.subTest(invalid=invalid), self.assertRaises(FFmpegError):
                self.audit(**invalid)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    def test_real_identical_subtitle_payload_with_shifted_cue(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            encoder = FFmpegEncoder("ffmpeg", root)
            audits = []
            for start in ("000", "100"):
                subtitle = root / f"{start}.srt"
                target = subtitle.with_suffix(".mkv")
                subtitle.write_text(f"1\n00:00:00,{start} --> 00:00:01,{start}\nSame text\n")
                subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(subtitle),
                                "-map", "0:s", "-c", "copy", str(target)], check=True, timeout=15)
                streams = raw_probe("ffprobe", target)["streams"]
                audits.append(encoder.remux_packet_hashes("test", "ffprobe", target, streams))
            self.assertEqual(audits[0][0].payload, audits[1][0].payload)
            self.assertEqual(audits[0][0].duration, audits[1][0].duration)
            self.assertIn("PTS", packet_errors(streams, *audits)[0])
