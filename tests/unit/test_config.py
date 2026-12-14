"""Offline checks of configuration precedence and rejected input."""

import tomllib
from copy import deepcopy
from pathlib import Path

import pytest

from news_assistant.config import AppSettings, ConfigError, load_settings


def test_documented_defaults_match_models():
    defaults = Path(__file__).parents[2] / "configs" / "defaults.toml"
    with defaults.open("rb") as stream:
        assert AppSettings.model_validate(tomllib.load(stream)) == load_settings()


def test_overrides_preserve_other_nested_settings(tmp_path):
    path = tmp_path / "settings.toml"
    path.write_text('[llm]\nmodel = "user-model"\nmax_rounds = 4\n', encoding="utf-8")
    overrides = {"llm": {"model": "runtime-model"}}
    original = deepcopy(overrides)

    settings = load_settings(user_path=path, overrides=overrides)

    assert settings.llm.model == "runtime-model"
    assert settings.llm.max_rounds == 4
    assert settings.llm.max_tool_calls == 16
    assert overrides == original


@pytest.mark.parametrize(
    "overrides",
    [
        {"llm": {"max_rounds": 0}},
        {"llm": {"max_tool_calls": -1}},
        {"llm": {"deadline_s": "90"}},
        {"llm": {"max_rounds": True}},
        {"news": {"max_items": 0}},
        {"storage": {"history_retention_days": -1}},
        {"telemetry": {"local_logging": False}},
        {"telemetry": {"langfuse_enabled": False}},
        {"telemetry": {"log_backup_count": 0}},
        {"voice": {"auto_speak": "false"}},
        {"llm": {"api_key": "do-not-store-secrets"}},
        {"unknown_section": {}},
        {"llm": "invalid-section"},
    ],
)
def test_invalid_settings_are_rejected(overrides):
    with pytest.raises(ConfigError):
        load_settings(overrides=overrides)


def test_validation_error_does_not_include_secret():
    with pytest.raises(ConfigError) as caught:
        load_settings(overrides={"llm": {"api_key": "sensitive-example"}})
    assert "sensitive-example" not in str(caught.value)
    assert "api_key" not in str(caught.value)
    assert caught.value.__suppress_context__


@pytest.mark.parametrize("content", ["[broken", "\xff"])
def test_unreadable_toml_is_reported_without_content(tmp_path, content):
    path = tmp_path / "settings.toml"
    path.write_bytes(content.encode("latin-1"))
    with pytest.raises(ConfigError, match="Cannot read settings"):
        load_settings(user_path=path)


def test_explicit_missing_file_is_an_error(tmp_path):
    with pytest.raises(ConfigError, match="Cannot read settings"):
        load_settings(user_path=tmp_path / "missing.toml")


def test_model_can_remain_unconfigured_and_langfuse_defaults_to_local_docker():
    settings = load_settings()
    assert settings.llm.model == ""
    assert settings.telemetry.langfuse_base_url == "http://localhost:3000"
    assert settings.telemetry.capture_remote_content is False
