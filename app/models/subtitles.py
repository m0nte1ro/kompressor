"""Explicit per-file subtitle selection, never an arbitrary path or command."""
from typing import Annotated
from pydantic import BaseModel, ConfigDict, Field

from app.models.media import MediaScope


class SubtitleCleanupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: MediaScope
    media_id: str = Field(min_length=1, max_length=200)
    revision_id: str = Field(min_length=1, max_length=200)
    keep_indices: list[Annotated[int, Field(ge=0, strict=True)]] = Field(max_length=1000)
    confirm_remove_all: bool = False
    default_index: Annotated[int, Field(ge=0, strict=True)] | None = None
