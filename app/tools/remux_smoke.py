"""Real HEVC/AAC/SRT FFmpeg candidate verification with the deployed tools."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import subprocess

from app.config import Settings
from app.workers.ffmpeg import FFmpegEncoder
from app.workers.matroska_extensions import inspect_extensions, extension_errors
from app.workers.subtitle_remux import (ffmpeg_plan, identify, metadata_errors, mkv_plan,
                                        packet_errors, raw_probe, restore_track_headers, retained_streams)


def main():
    config = Settings()
    with TemporaryDirectory(prefix="kompressor-remux-") as directory:
        root = Path(directory)
        src, dst = root / "source.mkv", root / "candidate.mkv"
        for i in range(2):
            (root / f"{i}.srt").write_text(f"1\n00:00:00,000 --> 00:00:01,000\nSubtitle {i}\n")
        subprocess.run([config.ffmpeg_binary, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=128x72:r=5:d=2",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                        "-i", str(root / "0.srt"), "-i", str(root / "1.srt"),
                        "-map", "0:v", "-map", "1:a", "-map", "2:s", "-map", "3:s",
                        "-c:v", "libx265", "-pix_fmt", "yuv420p", "-x265-params",
                        "pools=1:frame-threads=1:log-level=error:aud=1:repeat-headers=1",
                        "-c:a", "aac", "-c:s", "srt", "-metadata:s:s:0", "language=eng",
                        "-metadata:s:s:1", "language=por", "-disposition:s:0", "default",
                        "-disposition:s:1", "0", str(src)], check=True, timeout=60)
        raw, mkv = raw_probe(config.ffprobe_binary, src), identify(config.mkvmerge_binary, src)
        keep = [next(s["index"] for s in raw["streams"] if s["codec_type"] == "subtitle")]
        retained = retained_streams(raw, keep)
        _, tracks = mkv_plan(config.mkvmerge_binary, src, raw, mkv, keep)
        encoder = FFmpegEncoder(config.ffmpeg_binary, root)
        worker = SimpleNamespace(encoder=encoder, mkvmerge_binary=config.mkvmerge_binary)
        command = ffmpeg_plan(config.ffmpeg_binary, src, retained)
        subprocess.run([str(dst) if x == "{output}" else x for x in command],
                       check=True, capture_output=True, timeout=60)
        restore_track_headers(worker, "smoke", dst, tracks, identify(config.mkvmerge_binary, dst))
        out = raw_probe(config.ffprobe_binary, dst)
        errors = metadata_errors(raw, out, retained, mkv, identify(config.mkvmerge_binary, dst), tracks)
        before = encoder.remux_packet_hashes("smoke", config.ffprobe_binary, src, retained)
        after = encoder.remux_packet_hashes("smoke", config.ffprobe_binary, dst, out["streams"])
        errors += packet_errors(retained, before, after)
        errors += extension_errors(inspect_extensions(src), inspect_extensions(dst),
                                   [t["properties"]["uid"] for t in tracks])
        assert not errors, errors
        print("HEVC/AAC/SRT: FFmpeg stream copy, TrackUIDs and packet/metadata validation OK", flush=True)


if __name__ == "__main__":
    main()
