"""Touch-friendly startup boot & crash diagnostic overlay modal for Qt6 GUI."""

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
)


class BootDiagnosticModalWidget(QFrame):
    """Centered overlay card with scrim, auto-dismiss countdown, pause-on-interaction, details, ZIP export, and X dismiss."""

    dismiss_requested = pyqtSignal(str)
    export_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("boot-diag-scrim")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet("QFrame#boot-diag-scrim { background-color: rgba(1, 4, 9, 0.72); }")

        self._incident_id = ""
        self._remaining_sec = 0
        self._total_sec = 20
        self._paused = False

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._on_countdown_tick)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.card = QFrame(self)
        self.card.setObjectName("boot-diag-card")
        self.card.setMaximumWidth(680)
        self.card.setMinimumWidth(420)
        self.card.setStyleSheet("""
            QFrame#boot-diag-card {
                background-color: #161b22;
                border: 1px solid #30363d;
                border-radius: 14px;
            }
        """)
        card_layout = QVBoxLayout(self.card)
        card_layout.setContentsMargins(20, 18, 20, 16)
        card_layout.setSpacing(12)

        # Header
        header = QHBoxLayout()
        header.setSpacing(10)

        self.severity_badge = QLabel("WARNING", self.card)
        self.severity_badge.setStyleSheet("background-color: #d29922; color: #0d1117; font-weight: 800; font-size: 11px; padding: 4px 8px; border-radius: 6px;")
        header.addWidget(self.severity_badge)

        self.title_label = QLabel("Boot Diagnostic", self.card)
        self.title_label.setStyleSheet("color: #f0f6fc; font-size: 17px; font-weight: 700;")
        self.title_label.setWordWrap(True)
        header.addWidget(self.title_label, 1)

        self.btn_close = QPushButton("×", self.card)
        self.btn_close.setFixedSize(46, 46)
        self.btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_close.setToolTip("Dismiss for this boot")
        self.btn_close.setStyleSheet("""
            QPushButton {
                background-color: rgba(255, 255, 255, 0.08);
                color: #f0f6fc;
                border: 1px solid #30363d;
                border-radius: 23px;
                font-size: 24px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: #da3633; border-color: #f85149; }
        """)
        self.btn_close.clicked.connect(self._on_close_clicked)
        header.addWidget(self.btn_close)
        card_layout.addLayout(header)

        # Summary & findings
        self.summary_label = QLabel("", self.card)
        self.summary_label.setWordWrap(True)
        self.summary_label.setStyleSheet("color: #c9d1d9; font-size: 13px;")
        card_layout.addWidget(self.summary_label)

        self.findings_label = QLabel("", self.card)
        self.findings_label.setWordWrap(True)
        self.findings_label.setStyleSheet("color: #8b949e; font-size: 12px;")
        card_layout.addWidget(self.findings_label)

        # Collapsible raw details
        self.details_panel = QTextEdit(self.card)
        self.details_panel.setReadOnly(True)
        self.details_panel.setMinimumHeight(80)
        self.details_panel.setMaximumHeight(160)
        self.details_panel.setStyleSheet("""
            QTextEdit {
                background-color: #0d1117;
                color: #c9d1d9;
                border: 1px solid #30363d;
                border-radius: 8px;
                font-family: Consolas, Monaco, monospace;
                font-size: 11px;
                padding: 8px;
            }
        """)
        self.details_panel.hide()
        card_layout.addWidget(self.details_panel)

        # Footer buttons
        footer = QHBoxLayout()
        footer.setSpacing(10)

        self.btn_details = QPushButton("View Details", self.card)
        self.btn_details.setMinimumHeight(44)
        self.btn_details.setStyleSheet("QPushButton { background-color: #21262d; color: #f0f6fc; border: 1px solid #30363d; border-radius: 8px; padding: 0 16px; font-weight: 600; }")
        self.btn_details.clicked.connect(self._on_toggle_details)
        footer.addWidget(self.btn_details)

        footer.addStretch(1)

        self.btn_export = QPushButton("Export ZIP", self.card)
        self.btn_export.setMinimumHeight(44)
        self.btn_export.setStyleSheet("QPushButton { background-color: #1f6feb; color: #ffffff; border: none; border-radius: 8px; padding: 0 18px; font-weight: 700; }")
        self.btn_export.clicked.connect(self._on_export_clicked)
        footer.addWidget(self.btn_export)
        card_layout.addLayout(footer)

        # Countdown progress bar
        self.countdown_label = QLabel("", self.card)
        self.countdown_label.setStyleSheet("color: #8b949e; font-size: 11px;")
        card_layout.addWidget(self.countdown_label)

        self.countdown_bar = QProgressBar(self.card)
        self.countdown_bar.setTextVisible(False)
        self.countdown_bar.setFixedHeight(6)
        self.countdown_bar.setStyleSheet("""
            QProgressBar { background-color: #0d1117; border-radius: 3px; border: none; }
            QProgressBar::chunk { background-color: #58a6ff; border-radius: 3px; }
        """)
        card_layout.addWidget(self.countdown_bar)

        outer.addWidget(self.card)
        self.hide()

    def mousePressEvent(self, event):
        if self.card.geometry().contains(event.pos()):
            self.pause_countdown()
        else:
            self._on_close_clicked()
            event.accept()
            return
        super().mousePressEvent(event)

    def pause_countdown(self):
        if self._paused:
            return
        self._paused = True
        self._timer.stop()
        self.countdown_label.setText("Auto-close paused")

    def show_report(self, payload: dict, auto_dismiss: bool = True):
        report = payload.get("report") or {}
        findings = report.get("findings") or []
        alerting = [f for f in findings if f.get("severity") in ("critical", "warning")]
        top = alerting[0] if alerting else (findings[0] if findings else None)

        self._incident_id = str(payload.get("incident_id") or report.get("incident_id") or "")
        severity = (top or {}).get("severity")
        if severity not in ("critical", "warning"):
            status = report.get("status")
            if status == "unclean_os":
                severity = "critical"
            elif status in ("unclean_app", "anomaly"):
                severity = "warning"
            else:
                severity = "info"
        if severity == "critical":
            self.severity_badge.setText("CRITICAL")
            self.severity_badge.setStyleSheet("background-color: #f85149; color: #ffffff; font-weight: 800; font-size: 11px; padding: 4px 8px; border-radius: 6px;")
        elif severity == "warning":
            self.severity_badge.setText("WARNING")
            self.severity_badge.setStyleSheet("background-color: #d29922; color: #0d1117; font-weight: 800; font-size: 11px; padding: 4px 8px; border-radius: 6px;")
        else:
            self.severity_badge.setText("HEALTHY")
            self.severity_badge.setStyleSheet("background-color: #3fb950; color: #0d1117; font-weight: 800; font-size: 11px; padding: 4px 8px; border-radius: 6px;")

        conf_pct = f" ({int(round(float(top['confidence']) * 100))}%)" if top and top.get("confidence") is not None else ""
        self.title_label.setText(f"{top['title']}{conf_pct}" if top else "Boot Health OK")
        self.summary_label.setText(report.get("summary") or "")

        lines = []
        for f in alerting[:3]:
            lines.append(f"• {f.get('title')}: {f.get('suggested_action')}")
        self.findings_label.setText("\n".join(lines))

        detail_lines = [
            f"Status: {report.get('status')} | Privileged Helper: {report.get('privileged_helper_used', False)}",
            "",
            "--- Evidence Excerpts ---",
        ]
        for f in findings:
            detail_lines.append(f"[{str(f.get('severity')).upper()}] {f.get('title')}")
            for ref in f.get("evidence_refs") or []:
                detail_lines.append(f"  {ref.get('source')}: {ref.get('excerpt')}")
        detail_lines.append("")
        detail_lines.append("--- Sources ---")
        for s in report.get("sources") or []:
            note = f" ({s['note']})" if s.get("note") else ""
            trunc = " [TRUNCATED]" if s.get("truncated") else ""
            detail_lines.append(f"  {s.get('name')}: {s.get('status')} {s.get('byte_size', 0)}B{trunc}{note}")
        self.details_panel.setPlainText("\n".join(detail_lines))
        self.details_panel.hide()
        self.btn_details.setText("View Details")

        self._paused = False
        self._total_sec = max(1, int(payload.get("timeout_sec") or 20))
        self._remaining_sec = self._total_sec
        self.countdown_bar.setRange(0, self._total_sec)
        if auto_dismiss:
            self.countdown_bar.setValue(self._remaining_sec)
            self.countdown_label.setText(f"Closing in {self._remaining_sec}s… (tap to pause)")
            self.countdown_bar.show()
            self.countdown_label.show()
            self._timer.start()
        else:
            self._timer.stop()
            self.countdown_bar.hide()
            self.countdown_label.hide()

        self.show()
        self.raise_()

    def hide_for_incident(self, incident_id: str):
        if not incident_id or incident_id == self._incident_id:
            self._timer.stop()
            self.hide()

    def _on_countdown_tick(self):
        self._remaining_sec -= 1
        if self._remaining_sec <= 0:
            self._timer.stop()
            self.hide()
            return
        self.countdown_bar.setValue(self._remaining_sec)
        self.countdown_label.setText(f"Closing in {self._remaining_sec}s… (tap to pause)")

    def _on_toggle_details(self):
        self.pause_countdown()
        showing = self.details_panel.isHidden()
        self.details_panel.setVisible(showing)
        self.btn_details.setText("Hide Details" if showing else "View Details")

    def _on_export_clicked(self):
        self.pause_countdown()
        self.export_requested.emit()

    def _on_close_clicked(self):
        self._timer.stop()
        inc_id = self._incident_id
        self.hide()
        if inc_id:
            self.dismiss_requested.emit(inc_id)
