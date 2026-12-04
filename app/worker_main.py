"""Standalone real encoder process.

The web application owns HTTP/UI only. Real ffmpeg subprocesses are owned by this
process so restarting the WebUI cannot interrupt an active encode.
"""
from __future__ import annotations

import signal
import sys
from typing import Literal
from threading import Event

from app.config import settings
from app.container import build_media_processor
from app.models.preset import normalize_backend
from app.workers.real import RealEncoderWorker
from app.workers.lane_lock import acquire_lane, lane_is_owned


# Another worker already owns the lane. systemd must not keep retrying it.
EXIT_LANE_OWNED = 4


def run(backend: str = "cpu") -> int:
    if backend == "remux":
        from app.workers.remux import run_remux_worker
        return run_remux_worker(settings)
    # "qsv" is the GPU worker's name before the rename; old service units still pass it.
    if backend == "qsv":
        print("Worker argument 'qsv' is deprecated; use 'gpu' (kompressor-worker-gpu.service).", file=sys.stderr)
    backend = normalize_backend(backend)
    if backend == "cpu":
        selected_backend: Literal["cpu", "gpu"] = "cpu"
    elif backend == "gpu":
        selected_backend = "gpu"
    else:
        print(f"Unknown real worker backend: {backend}", file=sys.stderr)
        return 2

    lane = acquire_lane(settings.database_path, selected_backend)
    if lane is None:
        return EXIT_LANE_OWNED
    processor = build_media_processor(settings, process_role="worker", worker_backend=selected_backend)
    worker = processor.queue.worker
    if not isinstance(worker, RealEncoderWorker):
        print("Real worker requires KOMPRESSOR_MEDIA_BACKEND=filesystem.", file=sys.stderr)
        return 2
    if backend not in worker.supported_backends or not worker.enabled:
        # Usually transient (the render device or driver is not ready yet after a
        # host/LXC boot): exit 3 so systemd retries, unlike configuration errors (2).
        print(worker.unavailable_reason or f"{backend.upper()} worker is unavailable in this runtime.", file=sys.stderr)
        return 3

    stopping = Event()

    def request_stop(*_args):
        stopping.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    worker.start()
    try:
        while not stopping.wait(1.0):
            worker.wake()
    finally:
        worker.shutdown()
        if processor.discovery:
            processor.discovery.close()
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--health":
        backend = sys.argv[2]
        if backend not in {"cpu", "gpu", "remux"}:
            raise SystemExit(2)
        raise SystemExit(0 if lane_is_owned(settings.database_path, backend) else 1)
    raise SystemExit(run(sys.argv[1] if len(sys.argv) > 1 else "cpu"))
