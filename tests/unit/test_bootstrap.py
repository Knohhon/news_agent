"""Bootstrap must stay offline and report configuration failures."""

import pytest

from news_assistant.bootstrap import main


def test_bootstrap_accepts_valid_settings(capsys):
    assert main(["--model", "test-model"]) == 0
    assert "настройки проверены" in capsys.readouterr().out


def test_bootstrap_rejects_missing_settings(tmp_path, capsys):
    with pytest.raises(SystemExit) as caught:
        main(["--config", str(tmp_path / "missing.toml")])
    assert caught.value.code == 2
    assert "Configuration error" in capsys.readouterr().err


def test_offline_smoke_cli(tmp_path, capsys):
    assert main(["--telemetry-smoke", "offline", "--data-dir", str(tmp_path)]) == 0
    assert "6 observations" in capsys.readouterr().out
    assert (tmp_path / "audit.sqlite3").exists()


def test_live_smoke_missing_setup_does_not_start_audit(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    assert main(["--telemetry-smoke", "langfuse", "--data-dir", str(tmp_path)]) == 2
    assert "not configured" in capsys.readouterr().out
    assert not (tmp_path / "audit.sqlite3").exists()


def test_smoke_requires_explicit_audit_directory():
    with pytest.raises(SystemExit) as error:
        main(["--telemetry-smoke", "offline"])
    assert error.value.code == 2
