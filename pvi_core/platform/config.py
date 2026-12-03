import os
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

WORKSPACE = Path(__file__).resolve().parents[2]


def default_data_dir() -> Path:
    legacy = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PVI"
    if WORKSPACE.parent.name == "versions" and (WORKSPACE / ".pvi-release").is_file():
        installed = WORKSPACE.parent.parent / "library-data"
        if not (installed / "config/local.toml").is_file() and (legacy / "db/pvi.sqlite3").is_file():
            return legacy
        return installed
    return legacy


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class APIConfig(StrictModel):
    host: Literal["127.0.0.1"] = "127.0.0.1"
    port: int = Field(default=8765, ge=1024, le=65535)
    origins: list[str] = ["http://127.0.0.1:5173"]


class Modules(StrictModel):
    evaluation_annotation: bool = True
    evaluation_compute: bool = True
    evaluation_sealed_execution: bool = False
    vision_tagger: bool = False
    collections: bool = False
    vision: bool = False
    taxonomy: bool = False
    preferences: bool = False
    provenance: bool = False


class EncoderConfig(StrictModel):
    preset: str = "unselected"
    device: Literal["cpu", "cuda"] = "cpu"
    weights_path: str = ""
    experimental: bool = False
    batch_size: int = Field(default=4, ge=1, le=32)
    cpu_threads: int = Field(default=4, ge=1, le=32)


class JobsConfig(StrictModel):
    overlap_people_with_tags: bool = False
    heartbeat_seconds: int = Field(default=10, ge=1)
    lease_seconds: int = Field(default=60, ge=5)
    max_attempts: int = Field(default=4, ge=1, le=10)
    interactive_aging_seconds: int = Field(default=120, ge=0, le=3600)


class ImagesConfig(StrictModel):
    max_bytes: int = Field(default=192 * 1024 * 1024, ge=1)
    max_pixels: int = Field(default=40_000_000, ge=1)
    thumbnail_size: int = Field(default=512, ge=64, le=2048)


class ImageStageBudgets(StrictModel):
    """Disk-streamed source ceilings, independent from inline and decoded-pixel limits."""

    ingest_source_bytes: int = Field(default=2 * 1024**3, ge=1)
    preview_source_bytes: int = Field(default=2 * 1024**3, ge=1)
    tag_source_bytes: int = Field(default=2 * 1024**3, ge=1)
    people_source_bytes: int = Field(default=2 * 1024**3, ge=1)


class DisplayCacheConfig(StrictModel):
    max_bytes: int = Field(default=1024**3, ge=1)


class ModelInputsConfig(StrictModel):
    # Opt-in for retry/reprocessing hot sets; complete prediction reuse remains first.
    enabled: bool = False
    max_bytes: int = Field(default=1024**3, ge=1)
    max_entries: int = Field(default=256, ge=1, le=512)
    ttl_seconds: int = Field(default=7 * 24 * 60 * 60, ge=1)


class GpuBudgetConfig(StrictModel):
    uuid: str = Field(pattern=r"^GPU-[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}$")
    hard_used_mib: int = Field(default=12 * 1024, gt=0)
    load_reserve_mib: int = Field(gt=0)
    inference_reserve_mib: int = Field(gt=0)


class ModelProcessesConfig(StrictModel):
    enabled: bool = False
    wd_ort_root: str = ""
    wd_cuda_bin: str = ""
    wd_cudnn_bin: str = ""
    gpu_budget: GpuBudgetConfig | None = None

    @model_validator(mode="after")
    def paths(self):
        if not self.enabled:
            if self.gpu_budget is not None:
                raise ValueError("gpu_budget requires isolated model processes")
            return self
        if os.name != "nt":
            raise ValueError("isolated GPU model processes currently require Windows")
        for field in ("wd_ort_root", "wd_cuda_bin", "wd_cudnn_bin"):
            path = Path(os.path.expandvars(getattr(self, field))).expanduser()
            if not path.is_absolute() or not path.is_dir():
                raise ValueError(f"{field} must be an existing absolute directory")
            setattr(self, field, str(path.resolve()))
        return self


class DigiKamConfig(StrictModel):
    thumbnail_database: str = ""
    pgf_decoder: str = ""

    @model_validator(mode="after")
    def absolute_paths(self):
        if bool(self.thumbnail_database) != bool(self.pgf_decoder):
            raise ValueError("digiKam thumbnail reuse requires both thumbnail_database and pgf_decoder")
        for field in ("thumbnail_database", "pgf_decoder"):
            value = getattr(self, field)
            if not value:
                continue
            path = Path(os.path.expandvars(value)).expanduser()
            if not path.is_absolute():
                raise ValueError("digiKam cache and decoder paths must be absolute")
            setattr(self, field, str(path))
        return self



class Settings(StrictModel):
    digikam: DigiKamConfig = Field(default_factory=DigiKamConfig)
    model_device_policy: Literal["FIXED", "AUTO", "GPU_ONLY", "CPU_ONLY"] = "FIXED"
    wd_allow_mixed_cuda: bool = False
    model_processes: ModelProcessesConfig = Field(default_factory=ModelProcessesConfig)
    model_inputs: ModelInputsConfig = Field(default_factory=ModelInputsConfig)
    display_cache: DisplayCacheConfig = Field(default_factory=DisplayCacheConfig)
    config_version: Literal[1] = 1
    data_dir: Path = Field(default_factory=default_data_dir)
    api: APIConfig = Field(default_factory=APIConfig)
    modules: Modules = Field(default_factory=Modules)
    encoder: EncoderConfig = Field(default_factory=EncoderConfig)
    jobs: JobsConfig = Field(default_factory=JobsConfig)
    images: ImagesConfig = Field(default_factory=ImagesConfig)
    image_stages: ImageStageBudgets = Field(default_factory=ImageStageBudgets)

    @model_validator(mode="after")
    def validate_settings(self):
        raw = Path(os.path.expandvars(str(self.data_dir))).expanduser()
        if not raw.is_absolute():
            raise ValueError("data_dir must be absolute")
        self.data_dir = raw.resolve()
        if self.data_dir.is_relative_to(WORKSPACE) or WORKSPACE.is_relative_to(self.data_dir):
            raise ValueError("data_dir must be outside the repository")
        if self.jobs.lease_seconds <= self.jobs.heartbeat_seconds * 2:
            raise ValueError("lease must exceed two heartbeat intervals")
        if self.modules.vision_tagger and not self.modules.taxonomy:
            raise ValueError("vision_tagger requires taxonomy; enable both explicitly")
        if self.modules.preferences or self.modules.provenance:
            raise ValueError(
                "Optional modules are not implemented in this foundation release; keep them false"
            )
        if self.modules.vision:
            if not self.encoder.experimental or not self.encoder.weights_path:
                raise ValueError("Vision requires explicit experimental=true and a local weights_path")
            self.encoder.weights_path = str(Path(os.path.expandvars(self.encoder.weights_path)).resolve())
        from urllib.parse import urlparse

        for origin in self.api.origins:
            p = urlparse(origin)
            if p.scheme != "http" or p.hostname not in {"127.0.0.1", "localhost"} or p.path:
                raise ValueError("Only explicit loopback HTTP origins are supported")
        return self


def load_settings(path: Path | None = None) -> Settings:
    if path is None and os.environ.get("PVI_CONFIG"):
        path = Path(os.path.expandvars(os.environ["PVI_CONFIG"])).expanduser()
    if path is None:
        default = Settings().data_dir / "config" / "local.toml"
        path = default if default.exists() else None
    if path is None:
        return Settings()
    with path.open("rb") as stream:
        return Settings.model_validate(tomllib.load(stream))
