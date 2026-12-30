"""
test_command_bar.py — Unit tests for CommandBarWidget, CallStatusPill, and AudioBufferPill.
"""

import os
os.environ["QT_QPA_PLATFORM"] = "offscreen"
import sys
from unittest.mock import MagicMock
import pytest
pytest.importorskip("PyQt6")
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtWidgets import QApplication

from backend.modules.qt6_gui.ui.command_bar import (
    CommandBarWidget,
    InCallControlPill,
    AudioBufferPill,
    SystemBatteryPill,
    read_system_power,
)


pytestmark = [pytest.mark.unit, pytest.mark.qt]


def get_app():
    return QApplication.instance() or QApplication(sys.argv)


def test_audio_buffer_pill_states_and_tooltip():
    app = get_app()
    pill = AudioBufferPill()

    # 1. Idle state
    pill.update_status({})
    assert "Idle" in pill.lbl_status.text()

    # 2. Underrun state
    metrics = {
        1: {
            "channel_id": 1,
            "is_streaming": True,
            "app_buffer": {"buffered_ms": 10, "prebuffer_ms": 150, "is_buffering": True, "underruns": 3},
            "sink_buffer": {"queued_ms": 5},
            "lag_ms": 20,
        }
    }
    pill.update_status(metrics)
    assert "UNDERRUN" in pill.lbl_status.text()

    # 3. Buffering state without underruns
    metrics[1]["app_buffer"]["underruns"] = 0
    pill.update_status(metrics)
    assert "BUF" in pill.lbl_status.text()

    # 4. Healthy sync state
    metrics[1]["app_buffer"]["is_buffering"] = False
    metrics[1]["app_buffer"]["buffered_ms"] = 150
    pill.update_status(metrics, video_metrics={"lag_ms": 30, "fps": 60.0})
    assert "60fps" in pill.lbl_status.text()
    assert "A:+20ms" in pill.lbl_status.text()

    # 5. Significant drift
    pill.update_status(metrics, video_metrics={"lag_ms": 300, "fps": 30.0})
    assert "V:+300ms" in pill.lbl_status.text()

    # 6. Tooltip mousePressEvent toggle
    from PyQt6.QtCore import QPointF
    ev = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress,
        QPointF(10, 10),
        QPointF(10, 10),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    pill.mousePressEvent(ev)
    assert pill._tooltip_visible is True
    pill.mousePressEvent(ev)
    assert pill._tooltip_visible is False


def test_call_status_pill():
    app = get_app()
    pill = InCallControlPill()
    pill.show()

    # 1. Call idle -> hides pill
    pill.update_call_state(is_in_call=False, call_state="IDLE")
    assert pill.isHidden() is True

    # 2. Incoming call ringing
    pill.update_call_state(
        is_in_call=True,
        call_state="RINGING",
        caller_name="Very Long Contact Name That Needs Truncating",
        caller_number="+15551234567",
    )
    assert pill.lbl_timer.text() == "Incoming Call..."
    assert pill.btn_answer.isHidden() is False
    assert pill.btn_mute.isHidden() is True
    assert "…" in pill.lbl_caller.text()

    # 3. Active call with timer
    pill.update_call_state(
        is_in_call=True,
        call_state="ACTIVE",
        caller_name="Alice",
        duration_seconds=125,
    )
    assert pill.lbl_timer.text() == "02:05"
    assert pill.btn_answer.isHidden() is True
    assert pill.btn_mute.isHidden() is False

    # 4. Mute toggle
    action_cb = MagicMock()
    pill.action_triggered.connect(action_cb)
    pill._on_mute_clicked()
    assert pill.is_mic_muted is True
    action_cb.assert_called_once_with("mute")

    pill.set_mic_muted(False)
    assert pill.is_mic_muted is False


def test_command_bar_widget_actions_and_media():
    app = get_app()
    bar = CommandBarWidget()

    # Test signals
    home_mock = MagicMock()
    bar.home_clicked.connect(home_mock)
    bar.btn_home.click()
    home_mock.assert_called_once()

    vol_mock = MagicMock()
    bar.volume_clicked.connect(vol_mock)
    bar.btn_volume.click()
    vol_mock.assert_called_once()

    play_mock = MagicMock()
    bar.playpause_clicked.connect(play_mock)
    bar.btn_playpause.click()
    play_mock.assert_called_once()

    # Test in_call_pill forward
    call_action_mock = MagicMock()
    bar.call_action_triggered.connect(call_action_mock)
    bar.in_call_pill.action_triggered.emit("hangup")
    call_action_mock.assert_called_once_with("hangup")

    # Update playback state and online status
    bar.update_playback_state(True)
    assert bar.btn_playpause.toolTip() == "Pause"

    bar.update_playback_state(False)
    assert bar.btn_playpause.toolTip() == "Play"

    bar.set_online_status(True)
    assert bar.status_dot.objectName() == "status-dot-online"
    bar.set_online_status(False)
    assert bar.status_dot.objectName() == "status-dot-offline"


def test_read_system_power_linux_prefers_ac0_over_stuck_adp1(tmp_path):
    # Simulate HP Omni 10 sysfs: ACPI ADP1 stuck online, hp_omni_battery exposes AC0 + BAT0
    adp1 = tmp_path / "ADP1"
    adp1.mkdir()
    (adp1 / "type").write_text("Mains\n")
    (adp1 / "online").write_text("1\n")

    ac0 = tmp_path / "AC0"
    ac0.mkdir()
    (ac0 / "type").write_text("Mains\n")
    (ac0 / "online").write_text("0\n")

    bat0 = tmp_path / "BAT0"
    bat0.mkdir()
    (bat0 / "type").write_text("Battery\n")
    (bat0 / "present").write_text("1\n")
    (bat0 / "capacity").write_text("98\n")
    (bat0 / "status").write_text("Discharging\n")
    (bat0 / "voltage_now").write_text("4069000\n")
    (bat0 / "current_now").write_text("-1475000\n")
    (bat0 / "temp").write_text("303\n")
    (bat0 / "charge_now").write_text("5697000\n")
    (bat0 / "charge_full").write_text("5828000\n")
    (bat0 / "charge_full_design").write_text("8380000\n")
    (bat0 / "cycle_count").write_text("362\n")
    (bat0 / "model_name").write_text("CD02031\n")

    info = read_system_power(sysfs_root=tmp_path)
    assert info["has_battery"] is True
    assert info["ac_online"] is False
    assert info["source"] == "BAT0 + AC0"
    assert info["capacity"] == 98
    assert info["current_ma"] == -1475
    assert info["voltage_v"] == pytest.approx(4.069)
    assert info["power_w"] == pytest.approx(4.069 * 1.475, rel=1e-3)
    assert info["temp_c"] == pytest.approx(30.3)
    assert info["health_pct"] == 70
    assert info["cycle_count"] == 362


def test_system_battery_pill_psu_states_and_tooltip():
    app = get_app()
    pill = SystemBatteryPill()

    # 1. Healthy charging on AC
    pill.update_status({
        "has_battery": True,
        "ac_online": True,
        "capacity": 99,
        "status": "Charging",
        "voltage_v": 4.162,
        "current_ma": 570,
        "power_w": 2.37,
        "temp_c": 30.9,
        "charge_now_mah": 5828,
        "charge_full_mah": 5828,
        "charge_design_mah": 8380,
        "health_pct": 70,
        "cycle_count": 362,
        "model_name": "CD02031",
        "source": "BAT0 + AC0",
    })
    assert pill.lbl_status.text() == "AC 99% 4.16V"
    assert "#3fb950" in pill.lbl_status.styleSheet()
    assert "OK" in pill.toolTip()

    # 2. Failing/weak PSU: AC online while draining
    pill.update_status({
        "has_battery": True,
        "ac_online": True,
        "capacity": 80,
        "status": "Discharging",
        "voltage_v": 3.92,
        "current_ma": -450,
        "source": "BAT0 + AC0",
    })
    assert pill.lbl_status.text() == "PSU! 80% 3.92V"
    assert "#f85149" in pill.lbl_status.styleSheet()
    assert "WARNING" in pill.toolTip()

    # 3. Graceful fallback with no battery
    pill.update_status({
        "has_battery": False,
        "ac_online": True,
        "status": "No Battery",
        "source": "ADP1",
    })
    assert pill.lbl_status.text() == "AC OK"
    assert "No Battery Detected" in pill.toolTip()

    # 4. Tooltip toggle on click/tap
    from PyQt6.QtCore import QPointF
    ev = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress,
        QPointF(10, 10),
        QPointF(10, 10),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    pill.mousePressEvent(ev)
    assert pill._tooltip_visible is True
    pill.mousePressEvent(ev)
    assert pill._tooltip_visible is False


