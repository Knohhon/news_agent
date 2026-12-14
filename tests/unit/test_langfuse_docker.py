import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def manager(tmp_path, monkeypatch):
    script = Path(__file__).parents[2] / "scripts" / "langfuse.py"
    spec = importlib.util.spec_from_file_location("local_langfuse_manager", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "INFRA", tmp_path / "infra" / "langfuse")
    return module


def test_init_generates_matching_keys_without_overwriting_or_printing(manager, capsys):
    assert manager.main(["init"]) == 0
    path = manager.INFRA / ".env"
    original = path.read_bytes()
    values = manager.environment(path)
    assert values["LANGFUSE_PUBLIC_KEY"].startswith("pk-lf-")
    assert values["LANGFUSE_SECRET_KEY"].startswith("sk-lf-")
    assert len(values["ENCRYPTION_KEY"]) == 64
    assert values["POSTGRES_PASSWORD"] != values["CLICKHOUSE_PASSWORD"]
    assert manager.main(["init"]) == 0
    assert path.read_bytes() == original
    output = capsys.readouterr().out
    assert "Existing credentials kept" in output
    assert values["LANGFUSE_SECRET_KEY"] not in output
    assert values["LANGFUSE_ADMIN_PASSWORD"] not in output


@pytest.mark.parametrize("action", ["up", "down", "status", "smoke"])
def test_actions_use_explicit_local_credentials(manager, monkeypatch, action, capsys):
    manager.main(["init"])
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "unrelated-cloud-key")
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(manager.subprocess, "run", run)
    assert manager.main([action]) == 0
    command, kwargs = calls[0]
    assert kwargs["env"]["LANGFUSE_SECRET_KEY"] != "unrelated-cloud-key"
    assert kwargs["env"]["LANGFUSE_SECRET_KEY"] not in " ".join(command)
    assert kwargs["env"]["LANGFUSE_SECRET_KEY"] not in capsys.readouterr().out
    if action == "smoke":
        assert "--telemetry-smoke" in command
        assert "langfuse" in command
        assert str(manager.ROOT / "configs" / "defaults.toml") in command
    else:
        assert command[:2] == ["docker", "compose"]
        assert str(manager.INFRA / ".env") in command
        assert str(manager.INFRA / "compose.yaml") in command
        if action == "down":
            assert "--volumes" not in command and "-v" not in command


@pytest.mark.parametrize("line", ["BROKEN", "SALT=${HOME}", 'SALT="secret"', "OTHER=value"])
def test_env_reader_rejects_expressions_and_unknown_fields(manager, line):
    path = manager.INFRA / ".env"
    manager.initialize(path)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")
    with pytest.raises(ValueError):
        manager.environment(path)


def test_missing_setup_returns_failure_without_running_docker(manager, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Docker must not run without setup")

    monkeypatch.setattr(manager.subprocess, "run", forbidden)
    assert manager.main(["up"]) == 2
