"""Regression for valid all-one VINT TrackNumbers in real and structural MKVs."""
from io import BytesIO
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from app.services.errors import Conflict
from app.workers.ffmpeg import FFmpegEncoder
from app.workers.matroska_extensions import Element, _block, inspect_extensions, extension_errors
from app.workers.subtitle_remux import ffmpeg_plan, packet_errors, raw_probe, retained_streams


def vint(value, *, reserve_all_ones=False):
    for width in range(1, 9):
        limit = (1 << (7 * width)) - int(reserve_all_ones)
        if value < limit:
            return ((1 << (7 * width)) | value).to_bytes(width, "big")
    raise ValueError("VINT overflow")


def element(eid, data):
    return eid.to_bytes((eid.bit_length() + 7) // 8, "big") + vint(
        len(data), reserve_all_ones=True) + data


def integer(eid, value):
    return element(eid, value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big"))


def structural_mkv(path, declared, block_number, *, unknown_block_size=False):
    track = element(0xAE, integer(0xD7, declared) + integer(0x73C5, 987))
    block = vint(block_number) + b"\x00\x00\x00" + b"packet"
    # Exercise both SimpleBlock and BlockGroup with an opaque BlockAdditional.
    simple = b"\xa3\xff" + block if unknown_block_size else element(0xA3, block)
    additional = element(0x75A1, element(0xA6, element(0xA5, b"opaque")))
    group = element(0xA0, element(0xA1, block) + additional)
    path.write_bytes(element(0x1A45DFA3, b"") + element(0x18538067,
                     element(0x1654AE6B, track) + element(0x1F43B675, simple + group)))


class MatroskaTrackNumberTests(unittest.TestCase):
    def test_track_numbers_across_all_vint_widths(self):
        for width in range(1, 9):
            max_value = (1 << (7 * width)) - 1
            for number in (max_value - 1, max_value):
                with self.subTest(width=width, number=number):
                    encoded = vint(number)
                    data = encoded + b"\x00\x00\x00" + b"payload"
                    self.assertEqual(_block(BytesIO(data), Element(0xA3, 0, len(data))),
                                     (number, len(encoded) + 3, len(data)))

    def test_invalid_zero_truncated_and_missing_marker(self):
        for data in (b"\x80\x00\x00\x00", b"\x00\x00\x00\x00",
                     b"\x40", b"\xff\x00\x00"):
            with self.subTest(data=data), self.assertRaises(Conflict):
                _block(BytesIO(data), Element(0xA3, 0, len(data)))

    def test_declared_all_ones_track_with_block_additions_survives_renumbering(self):
        with TemporaryDirectory() as directory:
            p = Path(directory) / "fixture.mkv"
            for number in (127, 128, 16383, 16384, (1 << 56) - 1):
                with self.subTest(number=number):
                    structural_mkv(p, number, number)
                    before = inspect_extensions(p)
                    self.assertEqual(before[987].number, number)
                    self.assertEqual(before[987].additions_count, 1)
                    structural_mkv(p, 1, 1)
                    after = inspect_extensions(p)
                    self.assertFalse(extension_errors(before, after, [987]))

    def test_undeclared_track_and_unknown_element_size_still_fail(self):
        with TemporaryDirectory() as directory:
            p = Path(directory) / "fixture.mkv"
            structural_mkv(p, 1, 127)
            with self.assertRaisesRegex(Conflict, "missing track identity"):
                inspect_extensions(p)
            structural_mkv(p, 127, 127, unknown_block_size=True)
            with self.assertRaisesRegex(Conflict, "unknown-sized cluster child"):
                inspect_extensions(p)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    def test_real_file_with_140_subtitle_tracks(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            srt, source, output = root / "example.srt", root / "source.mkv", root / "output.mkv"
            srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nSynthetic subtitle\n")
            subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(srt),
                            *(["-map", "0:s"] * 140), "-c", "copy", str(source)],
                           check=True, timeout=30)
            source_audit = inspect_extensions(source)
            self.assertEqual(len(source_audit), 140)
            self.assertIn(127, {track.number for track in source_audit.values()})
            raw = raw_probe("ffprobe", source)
            retained = retained_streams(raw, [0, 125, 126, 127, 139], 127)
            command = ffmpeg_plan("ffmpeg", source, retained)
            subprocess.run([*command[:-1], str(output)], check=True, timeout=30,
                           capture_output=True)
            self.assertEqual(len(inspect_extensions(output)), 5)
            actual = raw_probe("ffprobe", output)["streams"]
            self.assertEqual([s["disposition"] for s in actual], [s["disposition"] for s in retained])
            encoder = FFmpegEncoder("ffmpeg", root)
            before = encoder.remux_packet_hashes("test", "ffprobe", source, retained)
            after = encoder.remux_packet_hashes("test", "ffprobe", output, actual)
            self.assertFalse(packet_errors(retained, before, after))


if __name__ == "__main__":
    unittest.main()
