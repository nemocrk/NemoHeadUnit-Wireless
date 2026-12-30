import json
import os
import threading
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
pytest.importorskip("PyQt6")
from PyQt6.QtCore import QEvent, QPointF, Qt
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtWidgets import QApplication

from backend.modules.qt6_gui.ui.boot_diagnostic_modal import BootDiagnosticModalWidget
from backend.modules.qt6_gui.ui.drawers.diagnostics_drawer import DiagnosticsDrawerWidget
from backend.modules.qt6_gui.ui.main_window import MainWindow

pytestmark = pytest.mark.qt


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _sample_payload():
    return {
        "ready": True,
        "should_alert": True,
        "dismissed": False,
        "incident_id": "inc-abc",
        "timeout_sec": 5,
        "report": {
            "status": "unclean_os",
            "summary": "Device lost power unexpectedly.",
            "privileged_helper_used": True,
            "findings": [{
                "rule_id": "sudden_power_loss",
                "severity": "critical",
                "confidence": 0.85,
                "title": "Sudden Power Loss",
                "summary": "No clean shutdown recorded.",
                "suggested_action": "Check PSU and battery.",
                "evidence_refs": [{"source": "journal_prev_tail", "excerpt": "truncated"}],
            }],
            "sources": [{"name": "pstore", "status": "ok", "byte_size": 120, "truncated": False, "note": ""}],
        },
    }


def test_modal_shows_verdict_toggles_details_pauses_and_dismisses(app):
    modal = BootDiagnosticModalWidget()
    dismissed = []
    exported = []
    modal.dismiss_requested.connect(dismissed.append)
    modal.export_requested.connect(lambda: exported.append(True))

    modal.show_report(_sample_payload(), auto_dismiss=True)
    assert not modal.isHidden()
    assert "Sudden Power Loss" in modal.title_label.text()
    assert modal._timer.isActive()

    modal.btn_details.click()
    assert not modal.details_panel.isHidden()
    assert not modal._timer.isActive()  # interaction pauses auto-close

    modal.btn_export.click()
    assert exported == [True]

    modal.btn_close.click()
    assert dismissed == ["inc-abc"]
    assert modal.isHidden()


def test_modal_auto_dismiss_hides_without_emitting_dismiss(app):
    modal = BootDiagnosticModalWidget()
    dismissed = []
    modal.dismiss_requested.connect(dismissed.append)
    payload = _sample_payload()
    payload["timeout_sec"] = 1
    modal.show_report(payload, auto_dismiss=True)
    modal._on_countdown_tick()
    assert modal.isHidden()
    assert dismissed == []


def test_modal_tap_inside_card_pauses_permanently_and_hide_for_incident(app):
    modal = BootDiagnosticModalWidget()
    modal.resize(800, 480)
    modal.show_report(_sample_payload(), auto_dismiss=True)
    app.processEvents()
    assert modal._timer.isActive()

    # Tap inside card pauses countdown permanently for this popup instance
    center = QPointF(modal.card.geometry().center())
    ev = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        center,
        center,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    modal.mousePressEvent(ev)
    assert not modal._timer.isActive()
    assert modal._paused is True
    assert "paused" in modal.countdown_label.text().lower()

    # Non-matching incident does not hide
    modal.hide_for_incident("other-inc")
    assert not modal.isHidden()

    # Matching incident hides
    modal.hide_for_incident("inc-abc")
    assert modal.isHidden()


def test_modal_export_button_pauses_countdown(app):
    modal = BootDiagnosticModalWidget()
    exported = []
    modal.export_requested.connect(lambda: exported.append(True))
    modal.show_report(_sample_payload(), auto_dismiss=True)
    assert modal._timer.isActive()
    modal.btn_export.click()
    assert exported == [True]
    assert not modal._timer.isActive()
    assert modal._paused is True


def test_diagnostics_drawer_boot_health_card_and_signals(app):
    drawer = DiagnosticsDrawerWidget()
    viewed = []
    rescanned = []
    exported = []
    drawer.view_boot_report_requested.connect(lambda: viewed.append(True))
    drawer.boot_rescan_requested.connect(lambda: rescanned.append(True))
    drawer.boot_export_requested.connect(lambda: exported.append(True))

    # Scanning / not ready state
    drawer.update_boot_health({"ready": False})
    assert "#8b949e" in drawer.boot_status_badge.styleSheet()
    assert "●" not in drawer.boot_status_badge.text()

    # Unclean OS unacknowledged alert
    drawer.update_boot_health(_sample_payload())
    assert "#f85149" in drawer.boot_status_badge.styleSheet()
    assert "●" in drawer.boot_status_badge.text()
    assert "lost power" in drawer.boot_summary_label.text().lower()

    # Dismissed removes dot marker
    dismissed_payload = _sample_payload()
    dismissed_payload["dismissed"] = True
    drawer.update_boot_health(dismissed_payload)
    assert "●" not in drawer.boot_status_badge.text()

    # Warning / unclean_app
    warn_payload = _sample_payload()
    warn_payload["report"]["status"] = "unclean_app"
    warn_payload["report"]["findings"][0]["severity"] = "warning"
    drawer.update_boot_health(warn_payload)
    assert "#d29922" in drawer.boot_status_badge.styleSheet()

    # Clean boot
    clean_payload = {
        "ready": True,
        "should_alert": False,
        "dismissed": False,
        "incident_id": "",
        "report": {"status": "clean", "summary": "Last shutdown was clean.", "findings": []},
    }
    drawer.update_boot_health(clean_payload)
    assert "#3fb950" in drawer.boot_status_badge.styleSheet()
    assert "●" not in drawer.boot_status_badge.text()

    drawer.btn_boot_view.click()
    drawer.btn_boot_rescan.click()
    drawer.btn_boot_export.click()
    assert viewed == [True]
    assert rescanned == [True]
    assert exported == [True]


def test_main_window_boot_diag_modal_layering_resize_and_reopen(app):
    win = MainWindow()
    try:
        win.resize(1024, 600)
        win.show()
        app.processEvents()

        # Overlay geometry strictly above the bottom command bar (64 px)
        assert win.boot_diag_modal.geometry().x() == 0
        assert win.boot_diag_modal.geometry().y() == 0
        assert win.boot_diag_modal.geometry().width() == win.width()
        assert win.boot_diag_modal.geometry().height() == win.command_bar.y()
        assert win.arc_menu.geometry().bottom() < win.command_bar.y()

        # Tapping scrim outside card dismisses modal
        win.show_boot_diagnostic(_sample_payload(), auto_dismiss=True)
        scrim_pt = QPointF(4.0, 4.0)
        scrim_ev = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            scrim_pt,
            scrim_pt,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        dismissed_ids = []
        win.boot_diag_modal.dismiss_requested.connect(dismissed_ids.append)
        win.boot_diag_modal.mousePressEvent(scrim_ev)
        assert win.boot_diag_modal.isHidden()
        assert dismissed_ids == ["inc-abc"]

        # Open a drawer first, then show boot diagnostic — modal must sit on top in stacking order
        win._toggle_drawer(win.diagnostics_drawer)
        payload = _sample_payload()
        win.show_boot_diagnostic(payload, auto_dismiss=True)
        assert not win.boot_diag_modal.isHidden()
        children = win.central_widget.children()
        assert children.index(win.boot_diag_modal) > children.index(win.diagnostics_drawer)

        # Dismissed payload does not auto-popup, but still updates drawer card
        dismissed_payload = _sample_payload()
        dismissed_payload["dismissed"] = True
        win.boot_diag_modal.hide()
        win.show_boot_diagnostic(dismissed_payload, auto_dismiss=True)
        assert win.boot_diag_modal.isHidden()
        assert "●" not in win.diagnostics_drawer.boot_status_badge.text()

        # Clicking "View Report" in diagnostics drawer reopens with auto_dismiss=False
        win.diagnostics_drawer.btn_boot_view.click()
        assert not win.boot_diag_modal.isHidden()
        assert not win.boot_diag_modal._timer.isActive()

        # Touch debug overlay defaults OFF, toggles ON/OFF via diagnostics drawer, and clears on OFF
        assert win._touch_debug_enabled is False
        assert win.touch_debug_overlay.isHidden()
        assert win.diagnostics_drawer.btn_touch_debug.isChecked() is False
        win.diagnostics_drawer.btn_touch_debug.click()
        assert win._touch_debug_enabled is True
        assert not win.touch_debug_overlay.isHidden()
        assert win.diagnostics_drawer.btn_touch_debug.text() == "ON"
        win.touch_debug_overlay.add_tap(QPointF(100.0, 200.0).toPoint())
        assert len(win.touch_debug_overlay.taps) == 1
        win.diagnostics_drawer.btn_touch_debug.click()
        assert win._touch_debug_enabled is False
        assert win.touch_debug_overlay.isHidden()
        assert win.diagnostics_drawer.btn_touch_debug.text() == "OFF"
        assert len(win.touch_debug_overlay.taps) == 0
    finally:
        win.close()


def test_qt6_gui_boot_diag_bridge_and_actions(app, tmp_path):
    from backend.modules.qt6_gui.main import GuiEventBridge, Qt6GuiModule

    with patch("shared.base_module.ConfigClient"), patch("shared.base_module.BusClient"):
        mod = Qt6GuiModule()
        mod.log = MagicMock()
        mod.publish = MagicMock()
        mod.main_window = MainWindow()
        try:
            bridge = GuiEventBridge(mod)
            payload = _sample_payload()

            # Bridge slots
            bridge.on_boot_report_ready(payload)
            assert not mod.main_window.boot_diag_modal.isHidden()

            bridge.on_boot_report_dismissed({"incident_id": "inc-abc"})
            assert mod.main_window.boot_diag_modal.isHidden()
            assert mod.main_window._last_boot_payload["dismissed"] is True

            # Export falls back to get_user_config_dir() / "exports" when Downloads fails
            fake_resp = MagicMock()
            fake_resp.read.return_value = b"PK\x03\x04fakezip"
            fake_resp.headers = {"Content-Disposition": 'attachment; filename="boot-diag-inc-abc.zip"'}
            fake_resp.__enter__.return_value = fake_resp
            fake_resp.__exit__.return_value = False

            config_dir = tmp_path / "cfg"
            with patch("backend.modules.qt6_gui.main.urllib.request.urlopen", return_value=fake_resp), \
                 patch("backend.modules.qt6_gui.main.Path.home", return_value=tmp_path / "nohome"), \
                 patch("backend.modules.qt6_gui.main.get_user_config_dir", return_value=config_dir), \
                 patch.object(mod.main_window.toast_widget, "show_toast") as mock_toast:
                # Make Path.home() / "Downloads" unwriteable by creating a regular file there
                (tmp_path / "nohome").mkdir(parents=True, exist_ok=True)
                (tmp_path / "nohome" / "Downloads").write_text("not a dir", encoding="utf-8")
                mod._save_boot_export_zip_worker()

            expected_file = config_dir / "exports" / "boot-diag-inc-abc.zip"
            assert expected_file.exists()
            assert expected_file.read_bytes() == b"PK\x03\x04fakezip"
            assert mock_toast.called
            assert str(expected_file) in mock_toast.call_args[0][0]

            # Export uses Downloads without invoking get_user_config_dir when Downloads is writable
            dl_home = tmp_path / "good_home"
            (dl_home / "Downloads").mkdir(parents=True, exist_ok=True)
            with patch("backend.modules.qt6_gui.main.urllib.request.urlopen", return_value=fake_resp), \
                 patch("backend.modules.qt6_gui.main.Path.home", return_value=dl_home), \
                 patch("backend.modules.qt6_gui.main.get_user_config_dir", side_effect=AssertionError("should not be called")), \
                 patch.object(mod.main_window.toast_widget, "show_toast"):
                saved_dl = mod._save_boot_export_zip_worker()
            assert saved_dl == dl_home / "Downloads" / "boot-diag-inc-abc.zip"
            assert saved_dl.exists()

            # Export falls back to tempfile.gettempdir() when Downloads fails and get_user_config_dir raises OSError
            fallback_tmp = tmp_path / "fallback_tmp"
            fallback_tmp.mkdir(parents=True, exist_ok=True)
            with patch("backend.modules.qt6_gui.main.urllib.request.urlopen", return_value=fake_resp), \
                 patch("backend.modules.qt6_gui.main.Path.home", return_value=tmp_path / "nohome"), \
                 patch("backend.modules.qt6_gui.main.get_user_config_dir", side_effect=OSError("read-only config dir")), \
                 patch("backend.modules.qt6_gui.main.tempfile.gettempdir", return_value=str(fallback_tmp)), \
                 patch.object(mod.main_window.toast_widget, "show_toast"):
                saved = mod._save_boot_export_zip_worker()
            assert saved == fallback_tmp / "boot-diag-inc-abc.zip"
            assert saved.exists()

            # Initial startup fetch emits only when ready is True
            mod.bridge = MagicMock()
            not_ready_resp = MagicMock()
            not_ready_resp.read.return_value = json.dumps({"ready": False}).encode("utf-8")
            not_ready_resp.__enter__.return_value = not_ready_resp
            not_ready_resp.__exit__.return_value = False
            with patch("backend.modules.qt6_gui.main.urllib.request.urlopen", return_value=not_ready_resp):
                mod._fetch_initial_boot_report_worker()
            mod.bridge.boot_report_ready.emit.assert_not_called()

            ready_resp = MagicMock()
            ready_resp.read.return_value = json.dumps(payload).encode("utf-8")
            ready_resp.__enter__.return_value = ready_resp
            ready_resp.__exit__.return_value = False
            with patch("backend.modules.qt6_gui.main.urllib.request.urlopen", return_value=ready_resp):
                mod._fetch_initial_boot_report_worker()
            mod.bridge.boot_report_ready.emit.assert_called_once_with(payload)

            # Off-thread dismiss & rescan send HTTP POST off main thread
            seen_requests = []

            def fake_urlopen(req, timeout=5.0):
                seen_requests.append((req.full_url, req.get_method(), req.data, threading.current_thread() is threading.main_thread()))
                cm = MagicMock()
                cm.__enter__.return_value = MagicMock(read=lambda: b"{}")
                cm.__exit__.return_value = False
                return cm

            with patch("backend.modules.qt6_gui.main.urllib.request.urlopen", side_effect=fake_urlopen):
                t1 = mod._on_boot_dismiss_requested("inc-abc")
                t2 = mod._on_boot_rescan_requested()
                t1.join(timeout=2.0)
                t2.join(timeout=2.0)

            urls = {r[0]: r for r in seen_requests}
            assert "http://127.0.0.1:8000/api/diagnostic/boot/dismiss" in urls
            assert urls["http://127.0.0.1:8000/api/diagnostic/boot/dismiss"][1] == "POST"
            assert json.loads(urls["http://127.0.0.1:8000/api/diagnostic/boot/dismiss"][2].decode("utf-8")) == {"incident_id": "inc-abc"}
            assert urls["http://127.0.0.1:8000/api/diagnostic/boot/dismiss"][3] is False
            assert "http://127.0.0.1:8000/api/diagnostic/boot/rescan" in urls
            assert urls["http://127.0.0.1:8000/api/diagnostic/boot/rescan"][1] == "POST"
            assert urls["http://127.0.0.1:8000/api/diagnostic/boot/rescan"][3] is False
        finally:
            mod.main_window.close()


def test_modal_confidence_none_and_unclean_os_badge_fallback(app):
    modal = BootDiagnosticModalWidget()
    payload = {
        "ready": True,
        "should_alert": True,
        "dismissed": False,
        "incident_id": "inc-fallback",
        "timeout_sec": 5,
        "report": {
            "status": "unclean_os",
            "summary": "Unclean shutdown without alerting finding.",
            "findings": [{"severity": "info", "confidence": None, "title": "Info Only"}],
            "sources": [],
        },
    }
    modal.show_report(payload, auto_dismiss=False)
    assert modal.severity_badge.text() == "CRITICAL"
    assert modal.title_label.text() == "Info Only"
    assert "%" not in modal.title_label.text()
    assert modal.details_panel.minimumHeight() == 80
    assert modal.details_panel.maximumHeight() == 160


def test_qt6_rescan_logs_non_409_http_error_and_guards_toast_runtime_error():
    import urllib.error
    from backend.modules.qt6_gui.main import Qt6GuiModule

    with patch("shared.base_module.ConfigClient"), patch("shared.base_module.BusClient"):
        mod = Qt6GuiModule()
        mod.log = MagicMock()
        mod.main_window = MagicMock()
        mod.main_window.toast_widget.show_toast.side_effect = RuntimeError("widget deleted")
        err = urllib.error.HTTPError(
            "http://127.0.0.1:8000/api/diagnostic/boot/rescan",
            500,
            "Internal Server Error",
            hdrs=None,
            fp=None,
        )
        with patch("backend.modules.qt6_gui.main.urllib.request.urlopen", side_effect=err):
            t = mod._on_boot_rescan_requested()
            t.join(timeout=2.0)
        mod.log.warning.assert_called_once()
        assert "500" in mod.log.warning.call_args[0][0]
