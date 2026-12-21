"""Validated non-secret settings; credentials are resolved separately."""

import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class ConfigError(ValueError):
    """Configuration could not be loaded or validated."""


class SettingsModel(BaseModel):
    """Reject unknown keys and implicit type coercion."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class LLMSettings(SettingsModel):
    base_url: str = "https://api.openai.com/v1"
    model: str = ""
    max_rounds: int = Field(default=8, gt=0)
    max_tool_calls: int = Field(default=16, gt=0)
    deadline_s: int = Field(default=90, gt=0)
    context_tokens: int = Field(default=32_768, gt=0)
    max_tokens_per_run: int = Field(default=100_000, gt=0)
    max_output_tokens: int = Field(default=2048, gt=0)


class NewsSettings(SettingsModel):
    period_hours: int = Field(default=24, gt=0)
    max_items: int = Field(default=7, ge=1)
    repeat_lookback_days: int = Field(default=7, ge=0)
    search_provider: Literal["tavily"] = "tavily"


class VoiceSettings(SettingsModel):
    stt_backend: Literal["faster_whisper"] = "faster_whisper"
    stt_model: str = "base"
    stt_device: str = "cpu"
    stt_compute_type: str = "int8"
    tts_backend: Literal["sapi"] = "sapi"
    auto_speak: bool = True
    language: str = "ru"


class StorageSettings(SettingsModel):
    history_retention_days: int = Field(default=90, gt=0)
    trace_retention_days: int = Field(default=14, gt=0)


class TelemetrySettings(SettingsModel):
    local_logging: Literal[True] = True
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_max_bytes: int = Field(default=10485760, gt=0)
    log_backup_count: int = Field(default=5, ge=1)
    langfuse_enabled: Literal[True] = True
    langfuse_base_url: str = "http://localhost:3000"
    capture_remote_content: bool = False


class AppSettings(SettingsModel):
    llm: LLMSettings = Field(default_factory=LLMSettings)
    news: NewsSettings = Field(default_factory=NewsSettings)
    voice: VoiceSettings = Field(default_factory=VoiceSettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    telemetry: TelemetrySettings = Field(default_factory=TelemetrySettings)


def _merge(target: dict[str, Any], source: Mapping[str, Any]) -> None:
    for key, value in source.items():
        if isinstance(value, Mapping) and isinstance(target.get(key), dict):
            _merge(target[key], value)
        else:
            target[key] = value


def load_settings(
    *,
    user_path: Path | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> AppSettings:
    """Merge defaults, an explicitly supplied TOML file and runtime overrides.

    No environment files, credentials, network calls or filesystem writes occur.
    Missing explicitly supplied files are errors; an unset path uses defaults.
    """
    data = AppSettings().model_dump()
    if user_path is not None:
        try:
            with user_path.open("rb") as stream:
                user_data = tomllib.load(stream)
        except (OSError, ValueError):
            raise ConfigError("Cannot read settings TOML file.") from None
        _merge(data, user_data)
    if overrides is not None:
        _merge(data, overrides)
    try:
        return AppSettings.model_validate(data)
    except ValidationError as exc:
        # Do not expose values, unknown key names or exception chains containing secrets.
        raise ConfigError(f"Invalid settings ({exc.error_count()} validation errors).") from None
