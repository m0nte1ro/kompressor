from app.models.preferences import LibraryPaths
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.dependencies import Processor
from app.models.queue import SUBTITLES_AND_METADATA, ChosenVideoBitrate
from app.models.subtitles import SubtitleCleanupRequest


router = APIRouter()


class EligibilityRequest(BaseModel):
    media_id: str
    scope: Literal["movie", "show"]
    preset_id: str
    preserve_audio: bool | None = None
    preserve_subtitles_and_metadata: bool = Field(default=True, validation_alias=SUBTITLES_AND_METADATA)
    replace_source: bool = False
    video_bitrate: ChosenVideoBitrate | None = None


@router.get("/healthz")
def healthz(processor: Processor, request: Request):
    return {"status": "ok", "app": request.app.title, "media_backend": processor.get_scan_status()["backend"]}


@router.get("/api/library")
def get_library(processor: Processor):
    return processor.get_library()


@router.get("/api/summary")
def get_summary(processor: Processor):
    return processor.get_summary()


@router.get("/api/presets")
def get_presets(processor: Processor, scope: Literal["movie", "show"] | None = None):
    return processor.get_presets(scope)


@router.get("/api/media/{scope}/{media_id}")
def get_media_item(processor: Processor, scope: Literal["movie", "show"], media_id: str):
    return processor.get_media_item(media_id, scope)


@router.get("/api/settings")
def get_settings(processor: Processor):
    return processor.get_library_paths()


@router.put("/api/settings")
def update_settings(processor: Processor, payload: LibraryPaths):
    return processor.update_library_paths(payload)


@router.post("/api/eligibility")
def evaluate_eligibility(processor: Processor, payload: EligibilityRequest):
    return processor.evaluate_compression(**payload.model_dump())


class LibraryScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    library: Literal["all", "movie", "show", "cartoons", "cartoons_filmes"] = "all"
    show_id: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def series_scope(self):
        if self.show_id is not None and self.library not in ("show", "cartoons"):
            raise ValueError("A series scan requires Shows or Cartoons.")
        return self


@router.post("/api/library/scan", status_code=202)
def scan_library(processor: Processor, payload: LibraryScanRequest | None = None):
    # Existing clients and CLI integrations without a request body still scan all.
    target = payload or LibraryScanRequest()
    return processor.refresh_library(target.library, target.show_id)


@router.get("/api/library/scan")
def scan_status(processor: Processor):
    return processor.get_scan_status()


@router.get("/api/settings/runtime")
def runtime_settings(processor: Processor):
    return processor.get_runtime_settings()


@router.get("/api/media/{scope}/{media_id}/subtitles")
def subtitles(processor: Processor, scope: Literal["movie", "show"], media_id: str):
    return processor.subtitle_preview(media_id, scope)


@router.post("/api/subtitle-cleanup", status_code=201)
def subtitle_cleanup(processor: Processor, payload: SubtitleCleanupRequest):
    return processor.queue_subtitle_cleanup(payload)
