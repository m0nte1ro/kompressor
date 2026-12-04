from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pydantic import AliasChoices, Field, field_validator

from pydantic_settings import (
    BaseSettings,
    SettingsConfigDict,
)


PROJECT_ROOT = (
    Path(__file__)
    .resolve()
    .parent
    .parent
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="KOMPRESSOR_",
        env_file=".env",
        extra="ignore",
    )

    app_name: str = "Kompressor"

    development_mode: bool = Field(default=True, deprecated="Unused compatibility flag; select media_backend instead.")

    media_backend: Literal["seed", "filesystem"] = "seed"
    movies_root: Path | None = None
    shows_root: Path | None = None
    cartoons_root: Path | None = Path("/media/cartoons")
    cartoons_filmes_root: Path | None = Path("/media/cartoons-filmes")
    ffprobe_binary: str = Field(default="ffprobe", min_length=1)
    ffprobe_timeout: float = Field(default=30, gt=0, le=600)
    ffmpeg_binary: str = Field(default="ffmpeg", min_length=1)
    vmaf_ffmpeg_binary: str | None = Field(default=None, min_length=1)
    mkvmerge_binary: str = Field(default="mkvmerge", min_length=1)
    workspace_root: Path = Path("/mnt/kompressor")
    # Render node of the Intel GPU used for VA-API encoding. KOMPRESSOR_QSV_DEVICE is
    # the name used before the rename and is still read when the new one is unset.
    gpu_device: Path = Field(default=Path("/dev/dri/renderD128"), validation_alias=AliasChoices(
        "gpu_device", "KOMPRESSOR_GPU_DEVICE", "KOMPRESSOR_QSV_DEVICE"))
    timezone: str = "UTC"


    @field_validator("workspace_root", "gpu_device")
    @classmethod
    def absolute_paths(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("Workspace root and GPU device must be absolute paths.")
        return value

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as error:
            raise ValueError("Timezone must be a valid IANA timezone.") from error
        return value


    database_path: Path = PROJECT_ROOT / "data" / "kompressor.sqlite3"

    seed_media_path: Path = (
        PROJECT_ROOT
        / "fixtures"
        / "media.json"
    )

    seed_presets_path: Path = (
        PROJECT_ROOT
        / "fixtures"
        / "presets.json"
    )


settings = Settings()
