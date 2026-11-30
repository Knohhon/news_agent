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
