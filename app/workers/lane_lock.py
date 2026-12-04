"""Kernel-backed lane ownership shared across native and container processes."""
import fcntl
import os
import sys
from pathlib import Path
from typing import IO

def acquire_lane(database_path: Path, backend: str) -> IO[str] | None:
    """Hold an exclusive lock for this lane for the life of the process.

    Startup recovery requeues the lane's active job and deletes its workspace,
    so a second worker for the same lane (e.g. an old qsv unit next to the gpu
    unit) would destroy the first one's running encode. The kernel drops the
    lock when the process exits, however it exits.
    """
    database_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lane_path(database_path, backend).open("a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.seek(0)
        owner = handle.read().strip() or "unknown"
        handle.close()
        print(f"Another {backend.upper()} worker (pid {owner}) already owns this lane; exiting.", file=sys.stderr)
        return None
    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle



def lane_path(database_path: Path, backend: str) -> Path:
    if backend not in {"cpu", "gpu", "remux"}:
        raise ValueError(f"Unknown worker lane: {backend}")
    return database_path.parent / f".kompressor-worker-{backend}.lock"


def lane_is_owned(database_path: Path, backend: str) -> bool:
    """A stale lock file or PID from a different namespace is not liveness."""
    try:
        with lane_path(database_path, backend).open("r") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False
    except OSError:
        return False
