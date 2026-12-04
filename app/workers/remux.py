"""Dedicated remux worker: same durable scheduler, only the remux lane."""
from __future__ import annotations

import logging
import shutil
import signal
import subprocess
from pathlib import Path
from threading import Event

from app.config import Settings
from app.services.encoding_runtime import workspace_writable
from app.workers.lane_lock import acquire_lane, lane_is_owned

log = logging.getLogger(__name__)


def remux_preflight(config: Settings) -> str | None:
    if config.media_backend != "filesystem":
        return "Remux worker requires KOMPRESSOR_MEDIA_BACKEND=filesystem."
    for binary in (config.mkvmerge_binary, config.ffmpeg_binary, config.ffprobe_binary):
        if shutil.which(binary) is None:
            return f"Required remux executable not found: {binary}"
    if not workspace_writable(config.workspace_root):
        return f"Workspace jobs directory is missing or not writable: {config.workspace_root / 'jobs'}"
    try:
        result = subprocess.run([config.mkvmerge_binary, "--version"], capture_output=True,
                                text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"MKVToolNix startup check failed: {error}"
    if result.returncode != 0:
        return f"MKVToolNix startup check failed (exit {result.returncode}): {result.stderr[-500:]}"
    return None


def remux_status(database_path: Path, mkvmerge_binary: str, *, filesystem: bool) -> dict:
    """Observe process ownership without acquiring or deleting an existing lane."""
    installed = shutil.which(mkvmerge_binary) is not None if filesystem else None
    running = filesystem and lane_is_owned(database_path, "remux")
    return {"mkvmerge_binary": mkvmerge_binary, "mkvmerge_available": installed,
            "running": running, "accepting_jobs": bool(running and installed),
            "state": "idle" if running else "stopped" if filesystem else "disabled"}


def run_remux_worker(config: Settings, stopping: Event | None = None) -> int:
    if config.media_backend != "filesystem":
        log.error("Remux worker requires KOMPRESSOR_MEDIA_BACKEND=filesystem.")
        return 2
    if stopping is None:
        stopping = Event()

        def request_stop(*_args):
            stopping.set()

        signal.signal(signal.SIGTERM, request_stop)
        signal.signal(signal.SIGINT, request_stop)
    # Check before owning the lane so health checks cannot report a failed preflight.
    if reason := remux_preflight(config):
        log.error("%s", reason)
        return 3
    lane = acquire_lane(config.database_path, "remux")
    if lane is None:
        return 4
    with lane:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        if stopping.is_set():
            return 0
        from app.container import build_media_processor
        processor = build_media_processor(config, process_role="worker", worker_backend="remux")
        worker = processor.queue.worker
        if not worker.enabled:
            log.error("%s", worker.unavailable_reason or "Remux worker unavailable.")
            return 3
        worker.start()
        log.info("Remux worker ready; accepting subtitle cleanup jobs.")
        try:
            while not stopping.wait(1.0):
                worker.wake()
        finally:
            worker.shutdown()
            if processor.discovery:
                processor.discovery.close()
        log.info("Remux worker stopped.")
    return 0
