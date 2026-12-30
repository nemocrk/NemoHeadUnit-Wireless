import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest
from backend.modules.diagnostic.boot.sentinel import (
    MAX_DISMISSED,
    MAX_RECENT_BOOTS,
    dismiss_incident,
    get_state_path,
    load_state,
    mark_session_clean_exit,
    mark_session_started,
    read_current_boot_id,
    record_boot_summary,
)

pytestmark = pytest.mark.unit


def test_session_start_shifts_active_to_last_and_marks_unclean(tmp_path):
    s1 = mark_session_started(boot_id="boot-1", config_dir=tmp_path)
    assert s1["clean_exit"] is False
    assert s1["boot_id"] == "boot-1"

    # Second start without clean exit -> last_session.clean_exit stays False
    s2 = mark_session_started(boot_id="boot-2", config_dir=tmp_path)
    state = load_state(tmp_path)
    assert state["last_session"]["session_id"] == s1["session_id"]
    assert state["last_session"]["clean_exit"] is False
    assert state["active_session"]["session_id"] == s2["session_id"]


def test_clean_exit_sets_true_except_error_reason(tmp_path):
    s1 = mark_session_started(boot_id="boot-1", config_dir=tmp_path)
    mark_session_clean_exit(s1["session_id"], reason="user_exit", config_dir=tmp_path)
    assert load_state(tmp_path)["active_session"]["clean_exit"] is True

    s2 = mark_session_started(boot_id="boot-2", config_dir=tmp_path)
    mark_session_clean_exit(s2["session_id"], reason="error_boom", config_dir=tmp_path)
    assert load_state(tmp_path)["active_session"]["clean_exit"] is False
    assert load_state(tmp_path)["active_session"]["exit_reason"] == "error_boom"


def test_dismiss_incident_deduplicates_and_caps(tmp_path):
    for i in range(MAX_DISMISSED + 5):
        dismiss_incident(f"inc-{i}", config_dir=tmp_path)
    dismiss_incident(f"inc-{MAX_DISMISSED}", config_dir=tmp_path)
    ids = load_state(tmp_path)["dismissed_incident_ids"]
    assert len(ids) == MAX_DISMISSED
    assert ids[-1] == f"inc-{MAX_DISMISSED}"
    assert "inc-0" not in ids


def test_record_boot_summary_dedups_and_caps(tmp_path):
    for i in range(MAX_RECENT_BOOTS + 3):
        record_boot_summary(f"b-{i}", True, True, "clean", config_dir=tmp_path)
    record_boot_summary("b-5", False, True, "unclean_os", config_dir=tmp_path)
    boots = load_state(tmp_path)["recent_boots"]
    assert len(boots) == MAX_RECENT_BOOTS
    matches = [b for b in boots if b["boot_id"] == "b-5"]
    assert len(matches) == 1
    assert matches[0]["status"] == "unclean_os"


def test_corrupt_state_is_backed_up_and_reset(tmp_path):
    path = get_state_path(tmp_path)
    path.write_text("{not-json", encoding="utf-8")
    state = load_state(tmp_path)
    assert state["schema_version"] == 1
    assert state["active_session"] is None
    assert (tmp_path / "boot_diag_state.json.corrupt").exists()


def test_get_state_path_uses_user_config_dir_when_none(tmp_path):
    with patch("backend.modules.diagnostic.boot.sentinel.get_user_config_dir", return_value=tmp_path):
        assert get_state_path() == tmp_path / "boot_diag_state.json"


def test_clean_exit_ignores_mismatched_session_id(tmp_path):
    s1 = mark_session_started(boot_id="boot-1", config_dir=tmp_path)
    mark_session_clean_exit("wrong-session-id", reason="user_exit", config_dir=tmp_path)
    active = load_state(tmp_path)["active_session"]
    assert active["session_id"] == s1["session_id"]
    assert active["clean_exit"] is False


def test_read_current_boot_id_linux_and_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    with patch.object(Path, "read_text", return_value="abc-123\n"):
        assert read_current_boot_id() == "abc-123"
    with patch.object(Path, "read_text", side_effect=OSError("missing")):
        assert read_current_boot_id() == "unknown"

    monkeypatch.setattr(sys, "platform", "win32")
    ok_res = MagicMock(returncode=0, stdout="2026-12-30T10:00:00.0000000Z\n")
    with patch("backend.modules.diagnostic.boot.sentinel.subprocess.run", return_value=ok_res):
        assert read_current_boot_id() == "2026-12-30T10:00:00.0000000Z"
    with patch("backend.modules.diagnostic.boot.sentinel.subprocess.run", side_effect=OSError("no ps")):
        assert read_current_boot_id() == "unknown"
