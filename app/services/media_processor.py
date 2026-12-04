"""Application facade. Transport, persistence and encoder details stay outside."""
from pathlib import Path

from app.models.media import MediaScope
from app.models.inventory import ReconciliationResult, ScanSnapshot
from app.services.reconciliation import ReconciliationService
from app.models.preferences import LibraryPaths, WorkerSettings
from app.models.preset import PresetSettings
from app.models.queue import EnqueueRequest, Priority
from app.models.subtitles import SubtitleCleanupRequest
from app.models.tags import TAG_NAMES, TagTarget, TagUpdate
from app.services.catalog import CatalogService
from app.services.errors import InvalidOperation
from app.services.presets import PresetService
from app.repositories.preferences import SQLitePreferencesRepository
from app.services.queue import QueueService
from app.services.library_discovery import LibraryDiscoveryService, configured_roots
from app.services.discovery import MediaScanner, ProbeService
from app.services.tags import TagService
from app.services.encoding_runtime import roots_overlap_workspace
from app.services.analysis import AnalysisService
from app.workers.remux import remux_status


class MediaProcessor:
    def __init__(self, catalog: CatalogService, presets: PresetService,
                 queue: QueueService, scanner: MediaScanner | None, probe: ProbeService | None,
                 preferences: SQLitePreferencesRepository | None = None,
                 inventory: ReconciliationService | None = None,
                 discovery: LibraryDiscoveryService | None = None, runtime_settings: dict | None = None,
                 analysis: AnalysisService | None = None):
        self.catalog = catalog
        self.presets = presets
        self.queue = queue
        self.scanner = scanner
        self.probe = probe
        self.preferences = preferences
        self.inventory = inventory
        self.discovery = discovery
        self.analysis = analysis
        self.runtime_settings = runtime_settings or {}

    def get_library(self):
        return self.catalog.library()

    def get_summary(self):
        return self.catalog.summary()

    def _library_root(self, key: str) -> Path | None:
        if self.discovery is None:
            return None
        return self.discovery.roots().get(key)

    def get_movies(self, library_key: str = "movie"):
        rows = self.catalog.previews("movie")
        if self.discovery is None:
            return rows if library_key == "movie" else []
        root = self._library_root(library_key)
        if root is None:
            return []
        return [row for row in rows if Path(row["item"].path).is_relative_to(root)]

    def get_shows(self, library_key: str = "show"):
        cards = self.catalog.shows()
        if self.discovery is None:
            return cards if library_key == "show" else []
        root = self._library_root(library_key)
        if root is None:
            return []
        from app.services.filesystem_scanner import root_identity
        root_id = root_identity("show", root)
        return [card for card in cards if card.get("root_id") == root_id]

    def get_show(self, show_id: str):
        return self.catalog.show_detail(show_id)

    def get_presets(self, scope: MediaScope | None = None):
        return self.presets.get_all(scope)

    def get_media_item(self, media_id: str, scope: MediaScope):
        entry = self.catalog.find(media_id, scope)
        return {"name": entry.name, "item": entry.item}

    def get_library_paths(self) -> LibraryPaths:
        return self.preferences.get_library_paths() if self.preferences else LibraryPaths()

    def update_library_paths(self, paths: LibraryPaths) -> LibraryPaths:
        if self.preferences is None:
            raise InvalidOperation("Preferences storage is unavailable.")
        roots = configured_roots(paths, self.preferences.database.path)
        workspace = self.runtime_settings.get("workspace_root")
        if workspace and roots_overlap_workspace(Path(workspace), roots):
            raise InvalidOperation("Library roots must not overlap the Kompressor output workspace.")
        return self.preferences.save_library_paths(paths)

    def get_runtime_settings(self) -> dict:
        current = dict(self.runtime_settings)
        if self.discovery is not None:
            self.queue.refresh_runtime_availability()
            refreshed = getattr(self.queue.worker, "latest_runtime", None)
            if refreshed is not None:
                current.update(refreshed)
        if self.preferences is not None:
            current["remux_worker"] = remux_status(
                self.preferences.database.path, current.get("mkvmerge_binary", "mkvmerge"),
                filesystem=self.discovery is not None)
        if self.analysis is not None:
            current["vmaf_binary"] = self.analysis.vmaf_ffmpeg
            current["vmaf_available"] = self.analysis.vmaf_available()
        return {**current, "startup": dict(self.runtime_settings), "startup_apply_timing": "restart_required",
                "library_paths": self.get_library_paths().model_dump(),
                "paths_apply_timing": "next_scan; active scan keeps captured roots",
                "paths_precedence": "persisted settings (including empty) > environment/.env > empty defaults",
                "presets_apply_timing": "immediate eligibility; new jobs only; queued snapshots unchanged",
                "encoding_enabled": current.get("available", current.get("encoding_enabled", False)),
                "development_mode": "unused compatibility flag"}

    def create_preset(self, payload: PresetSettings):
        return self.presets.create(payload)

    def update_preset(self, preset_id: str, payload: PresetSettings):
        return self.presets.update(preset_id, payload)

    def duplicate_preset(self, preset_id: str):
        return self.presets.duplicate(preset_id)

    def delete_preset(self, preset_id: str):
        self.presets.delete(preset_id)

    def evaluate_compression(self, media_id: str, scope: MediaScope, preset_id: str,
                             preserve_audio: bool | None = None, preserve_subtitles_and_metadata: bool = True,
                             replace_source: bool = False, video_bitrate: int | None = None):
        preset = self.catalog.preset(preset_id)
        entry = self.catalog.find(media_id, scope)
        result = self.catalog.evaluate(entry, preset, preserve_audio, preserve_subtitles_and_metadata, video_bitrate)
        if self.discovery is not None:
            execution_reasons = self.queue.execution_reasons(
                entry, preset, result,
                requested_preserve_audio=preserve_audio,
                preserve_subtitles_and_metadata=preserve_subtitles_and_metadata,
                replace_source=replace_source,
                video_bitrate=video_bitrate,
            )
            if execution_reasons:
                result = result.model_copy(update={
                    "eligible": False,
                    "reasons": list(dict.fromkeys([*result.reasons, *execution_reasons])),
                })
        return result

    def queue_encode(self, request: EnqueueRequest):
        # QueueService and the configured worker enforce policy and runtime capability.
        return self.queue.enqueue(request)

    def subtitle_preview(self, media_id: str, scope: MediaScope):
        return self.queue.subtitle_preview(media_id, scope)

    def queue_subtitle_cleanup(self, request: SubtitleCleanupRequest):
        return self.queue.enqueue_subtitle_cleanup(request)

    def get_queue(self):
        return self.queue.snapshot()

    def remove_queued_job(self, job_id: str):
        self.queue.remove(job_id)

    def delete_history_job(self, job_id: str):
        self.queue.delete_history(job_id)

    def prioritize_job(self, job_id: str, priority: Priority):
        self.queue.prioritize(job_id, priority)

    def move_job_next(self, job_id: str):
        self.queue.prioritize(job_id)

    def replace_with_kept_output(self, job_id: str) -> dict:
        return self.queue.enqueue_replacement(job_id)

    def _analysis(self) -> AnalysisService:
        if self.analysis is None:
            raise InvalidOperation("Comparisons and benchmarks need real filesystem encoding.")
        return self.analysis

    def compare_output(self, job_id: str, count: int = 6) -> dict:
        return self._analysis().start_compare(job_id, count)

    def benchmark_output(self, job_id: str, seconds: float) -> dict:
        return self._analysis().start_benchmark(job_id, seconds)

    def get_analysis_status(self) -> dict:
        if self.analysis is None:
            return {"state": "unavailable", "vmaf_available": False}
        return {**self.analysis.status(), "vmaf_available": self.analysis.vmaf_available()}

    def stop_job(self, job_id: str):
        self.queue.skip(job_id)

    def get_worker_controls(self) -> dict:
        return self.queue.get_worker_settings()

    def update_worker_controls(self, settings: WorkerSettings) -> dict:
        return self.queue.update_worker_settings(settings)

    def pause_worker(self, backend: str) -> dict:
        return self.queue.set_worker_paused(backend, True)

    def resume_worker(self, backend: str) -> dict:
        return self.queue.set_worker_paused(backend, False)

    def pause_all_workers(self, *, stop_active: bool = False) -> dict:
        return self.queue.pause_all_workers(stop_active=stop_active)

    def resume_all_workers(self) -> dict:
        return self.queue.resume_all_workers()

    def stop_active_worker(self, backend: str) -> bool:
        return self.queue.stop_active_backend(backend)

    def _tagger(self) -> TagService:
        if self.catalog.tagger is None:
            raise InvalidOperation("Tag service is unavailable.")
        return self.catalog.tagger

    def get_tags(self, target: TagTarget):
        return {"available": TAG_NAMES, **self._tagger().describe(target)}

    def update_tags(self, payload: TagUpdate):
        # Tag changes and queue revalidation commit atomically. Any real process
        # cancellation waits until both the queue lock and DB transaction release.
        # Library storage is checked first, never while holding the write lock.
        storage = self.queue.storage_checks()
        with self.queue.lock, self.queue.repository.transaction():
            updated = self._tagger().update(payload)
            self.queue.revalidate(defer_external_stops=True, storage=storage)
        return {"updated": updated}

    def scan_library(self):
        if self.discovery is not None:
            self.discovery.scan()
            return self.catalog.library()
        if self.scanner is None:
            raise InvalidOperation("Scanner is unavailable.")
        return self.scanner.scan()

    def refresh_library(self, library: str = "all", show_id: str | None = None) -> dict:
        if self.discovery is None:
            raise InvalidOperation("Real scanning requires the filesystem backend.")
        return self.discovery.start(library, show_id)

    def get_scan_status(self) -> dict:
        return self.discovery.status() if self.discovery else {"backend": "seed", "state": "disabled", "roots": []}

    def reconcile_library(self, snapshot: ScanSnapshot) -> ReconciliationResult:
        """Apply observations supplied by fixtures; never initiate filesystem IO."""
        if self.inventory is None:
            raise InvalidOperation("Reconciliation service is unavailable.")
        return self.inventory.reconcile(snapshot)
