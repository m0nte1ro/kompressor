"""Run the actual History benchmark path for both bundled VMAF models.

Usage: python -m app.tools.vmaf_smoke
Small generated clips only; no library files, database or production jobs.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import shutil
import subprocess
import time

from app.config import Settings
from app.models.probe import HDRSignalling, StreamFacts
from app.services.analysis import AnalysisService, AnalysisTarget


def main():
    config = Settings()
    if not config.vmaf_ffmpeg_binary:
        raise SystemExit("Set KOMPRESSOR_VMAF_FFMPEG_BINARY to the benchmark binary.")
    with TemporaryDirectory(prefix="kompressor-vmaf-") as directory:
        root = Path(directory)
        for width, height, model in ((320, 240, "vmaf_v0.6.1"),
                                     (3840, 2160, "vmaf_4k_v0.6.1")):
            source = root / f"source-{height}.mkv"
            output = root / f"output-{height}.mkv"
            subprocess.run([config.ffmpeg_binary, "-hide_banner", "-v", "error", "-f", "lavfi",
                            "-i", f"testsrc2=size={width}x{height}:rate=2:duration=6",
                            "-c:v", "mpeg4", "-q:v", "2", "-threads", "2",
                            "-pix_fmt", "yuv420p", str(source)], check=True, timeout=120)
            shutil.copyfile(source, output)
            video = StreamFacts(index=0, kind="video", codec="mpeg4", width=width, height=height,
                                pixel_format="yuv420p", frame_rate="2",
                                hdr=HDRSignalling(bit_depth=8))
            target = AnalysisTarget(f"smoke-{height}", "VMAF smoke", source, output, 6, video)
            recorded = []
            service = AnalysisService(config.ffmpeg_binary, root / "compare", lambda _: target,
                                      lambda *args: recorded.append(args),
                                      vmaf_ffmpeg=config.vmaf_ffmpeg_binary)
            try:
                assert service.vmaf_available(), "libvmaf filter not available"
                service.start_benchmark(target.job_id, 5)
                deadline = time.monotonic() + 180
                while service.status()["state"] == "running" and time.monotonic() < deadline:
                    time.sleep(0.1)
                status = service.status()
                assert status["state"] == "completed", status
                result = status["result"]
                assert result["model"] == model and result["frames"] > 0, result
                assert result["mean"] > 90 and recorded, result
                print(json.dumps({"model": model, "mean": result["mean"], "frames": result["frames"]}), flush=True)
            finally:
                service.close()


if __name__ == "__main__":
    main()
