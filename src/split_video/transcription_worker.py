"""How a hosted worker runs transcription: which model, from where, on what device (SPL-218, docs/hosted/workers.md).

Locally `transcribe.transcribe` picks `small.en` and downloads it into the workspace on first use. A worker is
different: its media store is the object store, models are not in git or in the bucket, and a download at job time is
a surprise (minutes, egress that the threat model closes). So a worker

- defaults to `base.en` (the capacity model's choice: about 3 minutes per hour of audio), by `SPLIT_VIDEO_TRANSCRIPTION_MODEL`;
- reads models from one folder, `SPLIT_VIDEO_WORKER_MODEL_DIR` (else `SPLIT_VIDEO_MODEL_SEED`), mounted or baked into its
  image, never from the per-store scratch folder;
- fails a job whose model is not there with the code `transcription.model_missing` (the message names the model and
  the folder) instead of downloading, unless `SPLIT_VIDEO_TRANSCRIPTION_ALLOW_DOWNLOAD=1`;
- takes `--device cpu|cuda` (`SPLIT_VIDEO_TRANSCRIPTION_DEVICE`), only passed through to faster-whisper.

Settings are process-wide and set once by `split-video worker` (`configure`); tests configure a fake model factory.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from split_video import transcribe

MODEL_ENV = "SPLIT_VIDEO_TRANSCRIPTION_MODEL"
MODEL_DIR_ENV = "SPLIT_VIDEO_WORKER_MODEL_DIR"
ALLOW_DOWNLOAD_ENV = "SPLIT_VIDEO_TRANSCRIPTION_ALLOW_DOWNLOAD"
DEVICE_ENV = "SPLIT_VIDEO_TRANSCRIPTION_DEVICE"
DEFAULT_WORKER_MODEL = "base.en"
DEVICES = ("cpu", "cuda")


class ModelMissingError(RuntimeError):
    """The worker has no copy of the transcription model and may not download one."""

    error_code = "transcription.model_missing"

    def __init__(self, model: str, folder: str | None) -> None:
        where = f"in {folder}" if folder else "(SPLIT_VIDEO_WORKER_MODEL_DIR is not set)"
        super().__init__(f"the transcription model {model!r} is not on this worker {where}")
        self.details = {"model": model, "folder": folder or ""}


@dataclass(frozen=True)
class Settings:
    model: str = DEFAULT_WORKER_MODEL
    models_dir: str | None = None
    allow_download: bool = False
    device: str = "cpu"
    factory: transcribe.ModelFactory | None = None  # tests: a fake model instead of faster-whisper

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        device = env.get(DEVICE_ENV, "").strip() or "cpu"
        if device not in DEVICES:
            raise ValueError(f"{DEVICE_ENV} must be one of {', '.join(DEVICES)}, got {device!r}")
        return cls(
            model=env.get(MODEL_ENV, "").strip() or DEFAULT_WORKER_MODEL,
            models_dir=env.get(MODEL_DIR_ENV, "").strip() or env.get(transcribe.SEED_ENV, "").strip() or None,
            allow_download=env.get(ALLOW_DOWNLOAD_ENV, "").strip() in ("1", "true", "yes"),
            device=device,
        )


_settings: Settings | None = None


def configure(settings: Settings | None) -> None:
    """Set (or with None, reset to the environment's) the settings this process transcribes with."""
    global _settings
    _settings = settings


def current() -> Settings:
    return _settings if _settings is not None else Settings.from_env()


def model_factory(settings: Settings) -> transcribe.ModelFactory:
    """`(name, scratch dir) -> model`: the folder is the worker's own (the scratch one the store offers is ignored)."""
    if settings.factory is not None:
        return settings.factory

    def load(name: str, _scratch: str) -> transcribe.ModelLike:
        transcribe.require_available()
        folder = settings.models_dir
        if folder:
            module = transcribe._import_faster_whisper(folder)
            try:
                return module.WhisperModel(
                    name,
                    local_files_only=True,
                    download_root=folder,
                    device=settings.device,
                    compute_type="int8" if settings.device == "cpu" else "float16",
                )
            except Exception as exc:
                if not settings.allow_download:
                    raise ModelMissingError(name, folder) from exc
        elif not settings.allow_download:
            raise ModelMissingError(name, None)
        return transcribe.load_model(name, folder or _scratch, device=settings.device)

    return load


def transcribe_options() -> dict[str, Any]:
    """The keyword arguments `transcribe.transcribe` takes when a worker runs it."""
    settings = current()
    return {"model_factory": model_factory(settings), "default_model": settings.model}
