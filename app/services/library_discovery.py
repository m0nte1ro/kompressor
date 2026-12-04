"""Application scan -> probe -> reconcile use case, with serialized read-only scans."""
from collections.abc import Callable
from pathlib import Path
from threading import Event, Lock, Thread
from copy import deepcopy
from time import monotonic
from uuid import uuid4

from app.models.preferences import LibraryPaths
from app.models.inventory import ScanSnapshot
from app.services.errors import Conflict, InvalidOperation, NotFound
from app.services.ffprobe import TechnicalProbe
from app.services.filesystem_scanner import FilesystemScanner, root_identity
from app.services.fingerprints import unchanged
from app.services.reconciliation import ReconciliationService


def library_scope(key: str) -> str:
    """Inventory scope is movie/show; the library key identifies the UI section."""
    return "movie" if key in {"movie", "cartoons_filmes"} else "show"


def configured_roots(paths: LibraryPaths, database_path: Path) -> dict[str, Path]:
    roots = {key: Path(value).absolute() for key, value in (
        ("movie", paths.movies_path), ("show", paths.shows_path),
        ("cartoons", paths.cartoons_path),
        ("cartoons_filmes", paths.cartoons_filmes_path)) if value}
    resolved = [(key, root.resolve()) for key, root in roots.items()]
    for key, root in resolved:
        if database_path.resolve().is_relative_to(root):
            raise InvalidOperation("Application database must be outside media roots.")
        for other_key, other in resolved:
            if key != other_key and (root.is_relative_to(other) or other.is_relative_to(root)):
                raise InvalidOperation("Library roots must not overlap.")
    return roots


class LibraryDiscoveryService:
    def __init__(self, scanner: FilesystemScanner, probe: TechnicalProbe,
                 reconciliation: ReconciliationService, roots: Callable[[], dict[str, Path]], database_path: Path):
        self.scanner = scanner
        self.probe = probe
        self.reconciliation = reconciliation
        self.roots = roots
        self.database_path = database_path
        self.lock = Lock()
        self.report_lock = Lock()
        self.stop = Event()
        self.thread: Thread | None = None
        self.last_report: dict = {'state': 'idle', 'roots': [], 'generation': 0}

    def status(self) -> dict:
        with self.report_lock:
            return {'backend': 'filesystem', **deepcopy(self.last_report)}

    def _publish(self, **changes):
        with self.report_lock:
            self.last_report = {**self.last_report, **deepcopy(changes),
                                'generation': self.last_report['generation'] + 1}

    def _prepare(self, library: str = "all", show_id: str | None = None):
        if not self.lock.acquire(blocking=False):
            raise Conflict('A library scan is already running.')
        try:
            roots = self.roots()  # Capture saved roots once, at the operation boundary.
            if library != "all":
                if library not in roots:
                    raise InvalidOperation("The selected library root is not configured.")
                roots = {library: roots[library]}
            if not roots:
                raise InvalidOperation('Configure at least one library root before scanning.')
            if show_id is not None:
                if library not in ("show", "cartoons"):
                    raise InvalidOperation("A series scan requires Shows or Cartoons.")
                root_id = root_identity("show", roots[library])
                if not self.reconciliation.repository.files(root_id=root_id, present=True, show_id=show_id):
                    raise NotFound("Series not found in the selected library.")
            self.stop.clear()
            self._publish(state='running', scan_id=str(uuid4()), roots=[], error=None, phase='discovering', discovered_so_far=0, discovering_root=None,
                          library=library, show_id=show_id)
            return roots
        except Exception:
            self.lock.release()
            raise

    def start(self, library: str = "all", show_id: str | None = None) -> dict:
        roots = self._prepare(library, show_id)
        accepted = self.status()
        self.thread = Thread(target=self._background, args=(roots, show_id), name='library-discovery', daemon=True)
        self.thread.start()
        return accepted

    def _background(self, roots, show_id=None):
        try:
            self._run(roots, show_id)
        except Exception:
            # _run records the failure for polling clients. No unobserved thread exception.
            pass

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()

    def scan(self) -> dict:
        """Synchronous service boundary retained for fixtures/CLI; HTTP uses start()."""
        return self._run(self._prepare())

    def _run(self, roots, show_id: str | None = None) -> dict:
        reports = []
        pending = []
        try:
            # Publish each root's stat inventory before slow probing. Reconciliation
            # remains atomic per complete/partial root and never holds a lock over IO.
            for scope, root in roots.items():
                if self.stop.is_set():
                    break
                media_scope = library_scope(scope)
                root_id = root_identity(media_scope, root)
                state = (self.reconciliation.repository.root_state(root_id, show_id=show_id)
                         if show_id is not None else self.reconciliation.repository.root_state(root_id))
                sequence = state.scan_sequences.get(root_identity(media_scope, root), 0)
                discovered = 0
                def publish_new_batch(items):
                    nonlocal sequence, discovered
                    sequence += 1
                    discovered += len(items)
                    self.reconciliation.reconcile(ScanSnapshot(root_id=items[0].root_id, sequence=sequence,
                                                              status='partial', files=items, show_id=show_id))
                    self._publish(roots=reports, discovering_root=str(root), discovered_so_far=discovered)
                snapshot, errors = self.scanner.scan(root, media_scope, state,
                    on_batch=publish_new_batch if not state.files else None, cancelled=self.stop.is_set,
                    show_id=show_id)
                snapshot.sequence = sequence + 1
                result = self.reconciliation.reconcile(snapshot)
                report = {'root': str(root), 'root_id': snapshot.root_id, 'status': snapshot.status,
                          'library': scope, 'show_id': show_id,
                          'discovered': len(snapshot.files), 'probed': 0, 'processed': 0,
                          'errors': errors, 'reconciliation': result.model_dump()}
                reports.append(report)
                records = self.reconciliation.repository.files(root_id=snapshot.root_id, present=True, show_id=show_id)
                by_path = {f.relative_path: f for f in records}
                pending.append((root, snapshot, by_path, report))
                self._publish(roots=reports, discovered_so_far=0)
            self._publish(phase='probing')
            for root, snapshot, by_path, report in pending:
                probe_updates = []
                last_probe_flush = monotonic()

                def flush_probe_updates():
                    nonlocal last_probe_flush
                    if not probe_updates:
                        return
                    attached = 0
                    # Keep ffprobe IO outside SQLite transactions, then persist a
                    # small group together to avoid one durable commit per file.
                    with self.reconciliation.repository.transaction():
                        for file_id, revision_id, observation in probe_updates:
                            attached += self.reconciliation.repository.attach_probe(
                                file_id, revision_id, observation)
                    report['probed'] += attached
                    probe_updates.clear()
                    last_probe_flush = monotonic()

                for item in snapshot.files:
                    if self.stop.is_set():
                        break
                    record = by_path.get(item.relative_path)
                    if record is None or not unchanged(record.observation, item):
                        continue  # Unresolved identity or excluded output artifact.
                    report['processed'] += 1
                    if record.observation.probe is not None:
                        continue
                    try:
                        facts = self.probe.inspect(root / item.relative_path)
                        after = (root / item.relative_path).stat(follow_symlinks=False)
                        if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
                                int(item.filesystem_id or -1), item.inode, item.size, item.mtime_ns):
                            raise InvalidOperation('File changed during probing; retry the scan.')
                        observed = record.observation.model_copy(update={'probe': facts, 'hardlinks': after.st_nlink})
                        probe_updates.append((record.file_id, record.revision_id, observed))
                        if len(probe_updates) >= 5 or monotonic() - last_probe_flush >= 1:
                            flush_probe_updates()
                    except (InvalidOperation, OSError) as error:
                        report['errors'].append(f'{item.relative_path}: {error}')
                    self._publish(roots=reports, discovered_so_far=0)
                flush_probe_updates()
            self._publish(state='cancelled' if self.stop.is_set() else 'completed', phase='idle', roots=reports)
            return self.status()
        except Exception as error:
            self._publish(state='failed', error=str(error), roots=reports)
            raise
        finally:
            self.lock.release()
