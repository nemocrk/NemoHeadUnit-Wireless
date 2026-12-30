import pytest
from pathlib import Path
from backend.shared.paths import get_user_config_dir

pytestmark = pytest.mark.unit


def test_get_user_config_dir_respects_env_override(monkeypatch, tmp_path):
    target = tmp_path / "custom_cfg"
    monkeypatch.setenv("NEMO_CONFIG_DIR", str(target))
    result = get_user_config_dir()
    assert result == target
    assert result.is_dir()


def test_get_user_config_dir_linux_xdg(monkeypatch, tmp_path):
    monkeypatch.delenv("NEMO_CONFIG_DIR", raising=False)
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    result = get_user_config_dir()
    assert result == tmp_path / "NemoHeadUnit-Wireless"
    assert result.is_dir()


def test_get_user_config_dir_windows_appdata(monkeypatch, tmp_path):
    monkeypatch.delenv("NEMO_CONFIG_DIR", raising=False)
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    result = get_user_config_dir()
    assert result == tmp_path / "NemoHeadUnit-Wireless"
    assert result.is_dir()


def test_get_user_config_dir_ignores_empty_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("NEMO_CONFIG_DIR", "   ")
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    result = get_user_config_dir()
    assert result == tmp_path / "NemoHeadUnit-Wireless"
    assert result.is_dir()
