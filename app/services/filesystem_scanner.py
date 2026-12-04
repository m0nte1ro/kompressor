"""Read-only local discovery. No hashing, probing, media mutation or symlink traversal."""
from collections import defaultdict
from collections.abc import Callable
from time import monotonic
import os
import re
import stat
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from app.models.inventory import FileObservation, InventoryState, ScanSnapshot
from app.models.media import MediaScope

SUPPORTED_EXTENSIONS = {'.mkv', '.mp4', '.m4v', '.avi', '.mov', '.ts', '.m2ts', '.mpg', '.mpeg', '.webm'}
# Standard S01E02, spaced S01 E02, and common 01x02/20x01 releases.
# Boundaries prevent matching numbers embedded in unrelated titles or IDs.
EPISODE = re.compile(r'(?i)(?<![a-z0-9])(?:S(?P<s>\d{1,3})[ ._-]*E|(?P<x>\d{1,3})x)(?P<e>\d{1,4})(?!\d)')


def root_identity(scope: MediaScope, root: Path) -> str:
    return 'filesystem:' + str(uuid5(NAMESPACE_URL, f'{scope}:{root.absolute()}'))


def series_name(relative: str) -> str | None:
    path = Path(relative)
    match = EPISODE.search(path.stem)
    if match is None:
        return None
    # Keep the exact existing inventory grouping, including flat-file names.
    return path.parts[0] if len(path.parts) > 1 else path.stem[:match.start()]


def series_identity(root_id: str, relative: str) -> str | None:
    name = series_name(relative)
    return ('filesystem:' + str(uuid5(NAMESPACE_URL, f'{root_id}:show:{name}'))
            if name is not None else None)


def semantic_key(scope: MediaScope, relative: str) -> str | None:
    path = Path(relative)
    if scope == 'movie':
        return str(path.with_suffix(''))
    match = EPISODE.search(path.stem)
    if match is None:
        return None
    show = path.parts[0] if len(path.parts) > 1 else path.stem[:match.start()].strip(' .-_')
    return f'{show}:S{int(match.group("s") or match.group("x"))}E{int(match.group("e"))}'


class FilesystemScanner:
    def scan(self, root: Path, scope: MediaScope, state: InventoryState, on_batch: Callable[[list[FileObservation]], None] | None = None,
             cancelled: Callable[[], bool] | None = None, *,
             show_id: str | None = None) -> tuple[ScanSnapshot, list[str]]:
        root = root.absolute()
        root_id = root_identity(scope, root)
        sequence = state.scan_sequences.get(root_id, 0) + 1
        snapshot = ScanSnapshot(root_id=root_id, sequence=sequence, status='complete', show_id=show_id)
        errors: list[str] = []
        batch: list[FileObservation] = []
        last_publish = monotonic()
        existing = [f for f in state.files.values() if f.root_id == root_id and
                    (show_id is None or series_identity(root_id, f.relative_path) == show_id)]
        if show_id is not None and (scope != "show" or not existing):
            raise ValueError("A series scan requires a known series in a show root.")
        by_path = {f.relative_path: f for f in existing}
        by_physical = defaultdict(list)
        for f in existing:
            obs = f.observation
            by_physical[(obs.filesystem_id, obs.inode, obs.size, obs.mtime_ns)].append(f)
        def failure(error: OSError):
            errors.append(str(error))
            snapshot.status = 'partial'
        try:
            if not root.is_dir() or root.is_symlink():
                raise OSError(f'Root is unavailable or a symlink: {root}')
            # Explicitly test enumeration; os.walk otherwise reports a missing root ambiguously.
            with os.scandir(root) as entries:
                empty = next(entries, None) is None
            # An unmounted mount point is an empty directory. Scanning it as complete
            # would mark every file missing and block their queued jobs.
            present = sum(f.presence == 'present' for f in existing)
            if empty and present:
                raise OSError(f'Root is empty but held {present} files at the last scan; '
                              f'it may be unmounted: {root}')
        except OSError as error:
            snapshot.status = 'unavailable'
            return snapshot, [str(error)]
        def target_walk():
            if show_id is None:
                yield from os.walk(root, followlinks=False, onerror=failure)
                return
            # Resolve the folder from inventory, never from a client-supplied path.
            # Flat series files at root level share the same identity; enumerate
            # root entries but never descend into or stat unrelated media.
            name = series_name(existing[0].relative_path)
            assert name is not None
            try:
                with os.scandir(root) as entries:
                    flat = [entry.name for entry in entries
                            if series_identity(root_id, entry.name) == show_id
                            and Path(entry.name).suffix.lower() in SUPPORTED_EXTENSIONS]
                yield str(root), [], flat
                if name not in ("", ".", ".."):
                    folder = root / name
                    if folder.is_symlink():
                        raise OSError(f'Series folder is a symlink: {folder}')
                    if folder.is_dir():
                        yield from os.walk(folder, followlinks=False, onerror=failure)
                    elif any(len(Path(record.relative_path).parts) > 1 for record in existing):
                        # A missing/unmounted/renamed folder is not proof of
                        # deletion. A full show-library scan can reconcile moves.
                        raise OSError(f'Series folder is unavailable: {folder}')
            except OSError as error:
                failure(error)

        for directory, folders, filenames in target_walk():
            if cancelled and cancelled():
                snapshot.status = 'partial'
                break
            folders[:] = sorted(name for name in folders if not Path(directory, name).is_symlink())
            for name in sorted(filenames):
                if cancelled and cancelled():
                    snapshot.status = 'partial'
                    break
                path = Path(directory, name)
                if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                    continue
                relative = path.relative_to(root).as_posix()
                if show_id is not None and series_identity(root_id, relative) != show_id:
                    continue
                try:
                    info = path.stat(follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    if not os.access(path, os.R_OK):
                        raise OSError(f'File is not readable: {path}')
                    same_path = by_path.get(relative)
                    physical = by_physical[(str(info.st_dev), info.st_ino, info.st_size, info.st_mtime_ns)]
                    previous = same_path or (physical[0] if len(physical) == 1 else None)
                    key = semantic_key(scope, relative)
                    if previous is None and key is None:
                        errors.append(f'Unrecognized episode name (expected SxxExx): {relative}')
                        continue
                    media_id = previous.media_id if previous else 'filesystem:' + str(uuid5(NAMESPACE_URL, f'{root_id}:{key}'))
                    snapshot.files.append(FileObservation(
                        root_id=root_id, relative_path=relative, media_id=media_id, scope=scope,
                        filesystem_id=str(info.st_dev), inode=info.st_ino,
                        size=info.st_size, mtime_ns=info.st_mtime_ns, ctime_ns=info.st_ctime_ns,
                        hardlinks=info.st_nlink,
                    ))
                    batch.append(snapshot.files[-1])
                    if on_batch and (len(batch) >= 100 or monotonic() - last_publish >= 1):
                        on_batch(batch)
                        batch = []
                        last_publish = monotonic()
                except OSError as error:
                    failure(error)
        if on_batch and batch:
            on_batch(batch)
        return snapshot, errors
