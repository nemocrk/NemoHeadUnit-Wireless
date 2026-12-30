/**
 * boot_diagnostic.js — Startup Boot & Crash Diagnostic Modal + Drawer Card.
 */

export class BootDiagnosticController {
    constructor() {
        this.modal = document.getElementById('boot-diag-modal');
        this.card = document.getElementById('boot-diag-card');
        this.badgeEl = document.getElementById('boot-diag-badge');
        this.titleEl = document.getElementById('boot-diag-title');
        this.summaryEl = document.getElementById('boot-diag-summary');
        this.findingsEl = document.getElementById('boot-diag-findings');
        this.detailsEl = document.getElementById('boot-diag-details');
        this.detailsBtn = document.getElementById('boot-diag-btn-details');
        this.exportBtn = document.getElementById('boot-diag-btn-export');
        this.closeBtn = document.getElementById('boot-diag-btn-close');
        this.timerLabel = document.getElementById('boot-diag-timer-label');
        this.timerBar = document.getElementById('boot-diag-timer-bar');

        this.payload = null;
        this.incidentId = '';
        this.timerId = null;
        this.remaining = 0;
        this.totalSec = 20;
        this.paused = false;
        this.ws = null;
        this.wsReconnectTimer = null;
        this._lastAutoShowKey = null;

        this.bindEvents();
    }

    bindEvents() {
        this.card?.addEventListener('pointerdown', () => this.pauseCountdown());
        this.detailsBtn?.addEventListener('click', () => {
            this.pauseCountdown();
            if (!this.detailsEl) return;
            const hidden = this.detailsEl.classList.toggle('hidden');
            this.detailsBtn.textContent = hidden ? 'View Details' : 'Hide Details';
        });
        this.exportBtn?.addEventListener('click', () => {
            this.pauseCountdown();
            this.exportZip();
        });
        this.closeBtn?.addEventListener('click', () => this.dismiss());
    }

    async init() {
        this.connectWS();
        try {
            const res = await fetch('/api/diagnostic/boot/report');
            if (res.ok) {
                const payload = await res.json();
                if (payload?.ready) {
                    this.applyPayload(payload, true);
                }
            }
        } catch (_err) {
            // Backend may still be booting; WS push will deliver readiness.
        }
    }

    connectWS() {
        if (this.ws || typeof WebSocket === 'undefined') return;
        try {
            const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
            const url = `${protocol}//${window.location.host}/api/diagnostic/ws`;
            this.ws = new WebSocket(url);

            this.ws.onmessage = (event) => {
                try {
                    const data = JSON.parse(event.data);
                    this.handleEvent(data);
                } catch (_err) {
                    // Ignore malformed frames.
                }
            };

            this.ws.onclose = () => {
                this.ws = null;
                if (!this.wsReconnectTimer) {
                    this.wsReconnectTimer = setTimeout(() => {
                        this.wsReconnectTimer = null;
                        this.connectWS();
                    }, 5000);
                }
            };

            this.ws.onerror = () => {
                // onclose handles cleanup and reconnect scheduling.
            };
        } catch (_err) {
            this.ws = null;
        }
    }

    handleEvent(data) {
        if (!data || typeof data !== 'object') return;
        if (data.type === 'initial_status' && data.boot_report?.ready) {
            this.applyPayload(data.boot_report, true);
        } else if (data.type === 'boot_report_ready') {
            this.applyPayload(data, true);
        } else if (data.type === 'boot_report_dismissed') {
            if (!data.incident_id || data.incident_id === this.incidentId) {
                this.hideModal();
            }
            if (this.payload) {
                const currentInc = this.payload.incident_id || this.payload.report?.incident_id || '';
                if (!data.incident_id || data.incident_id === currentInc) {
                    this.payload.dismissed = true;
                    this.updateDrawerCard();
                }
            }
        }
    }

    applyPayload(payload, allowAutoShow) {
        this.payload = payload;
        this.updateDrawerCard();
        if (allowAutoShow && payload.should_alert && !payload.dismissed) {
            const incId = payload.incident_id || payload.report?.incident_id || '';
            const collectedAt = payload.report?.collected_at || '';
            const key = `${incId}|${collectedAt}`;
            if (key !== this._lastAutoShowKey) {
                this._lastAutoShowKey = key;
                this.showModal(payload, true);
            }
        }
    }

    showModal(payload, autoDismiss = true) {
        if (!this.modal || !payload?.report) return;
        const report = payload.report;
        const findings = report.findings || [];
        const alerting = findings.filter(f => f.severity === 'critical' || f.severity === 'warning');
        const top = alerting[0] || findings[0] || null;
        this.incidentId = payload.incident_id || report.incident_id || '';

        let sev = top?.severity;
        if (sev !== 'critical' && sev !== 'warning') {
            sev = report.status === 'unclean_os'
                ? 'critical'
                : (report.status === 'unclean_app' || report.status === 'anomaly' ? 'warning' : 'ok');
        }
        if (this.badgeEl) {
            this.badgeEl.textContent = sev === 'critical' ? 'CRITICAL' : (sev === 'warning' ? 'WARNING' : 'HEALTHY');
            this.badgeEl.className = `boot-diag-badge sev-${sev}`;
        }
        const conf = typeof top?.confidence === 'number' ? ` (${Math.round(top.confidence * 100)}%)` : '';
        if (this.titleEl) this.titleEl.textContent = top ? `${top.title}${conf}` : 'Boot Health OK';
        if (this.summaryEl) this.summaryEl.textContent = report.summary || '';
        if (this.findingsEl) {
            this.findingsEl.replaceChildren();
            alerting.slice(0, 3).forEach(f => {
                const li = document.createElement('div');
                li.textContent = `• ${f.title}: ${f.suggested_action}`;
                this.findingsEl.appendChild(li);
            });
        }
        if (this.detailsEl) {
            const lines = [`Status: ${report.status} | Privileged Helper: ${Boolean(report.privileged_helper_used)}`, ''];
            findings.forEach(f => {
                lines.push(`[${String(f.severity || '').toUpperCase()}] ${f.title}`);
                (f.evidence_refs || []).forEach(r => lines.push(`  ${r.source}: ${r.excerpt}`));
            });
            lines.push('', '--- Sources ---');
            (report.sources || []).forEach(s => {
                const note = s.note ? ` (${s.note})` : '';
                const trunc = s.truncated ? ' [TRUNCATED]' : '';
                lines.push(`  ${s.name}: ${s.status} ${s.byte_size || 0}B${trunc}${note}`);
            });
            this.detailsEl.textContent = lines.join('\n');
            this.detailsEl.classList.add('hidden');
        }
        if (this.detailsBtn) this.detailsBtn.textContent = 'View Details';

        this.stopTimer();
        this.paused = false;
        const parsed = Number(payload.timeout_sec);
        this.totalSec = Math.max(1, Number.isFinite(parsed) && parsed > 0 ? parsed : 20);
        this.remaining = this.totalSec;
        if (autoDismiss) {
            this.timerLabel?.classList.remove('hidden');
            this.timerBar?.parentElement?.classList.remove('hidden');
            this.updateCountdownUI();
            this.timerId = setInterval(() => this.tick(), 1000);
        } else {
            this.timerLabel?.classList.add('hidden');
            this.timerBar?.parentElement?.classList.add('hidden');
        }
        this.modal.classList.remove('hidden');
    }

    updateCountdownUI() {
        if (this.timerLabel) this.timerLabel.textContent = `Closing in ${this.remaining}s… (tap to pause)`;
        if (this.timerBar) this.timerBar.style.width = `${Math.max(0, (this.remaining / this.totalSec) * 100)}%`;
    }

    tick() {
        this.remaining -= 1;
        if (this.remaining <= 0) {
            this.hideModal();
            return;
        }
        this.updateCountdownUI();
    }

    pauseCountdown() {
        if (this.paused) return;
        this.paused = true;
        this.stopTimer();
        if (this.timerLabel) this.timerLabel.textContent = 'Auto-close paused';
    }

    stopTimer() {
        if (this.timerId) {
            clearInterval(this.timerId);
            this.timerId = null;
        }
    }

    hideModal() {
        this.stopTimer();
        this.modal?.classList.add('hidden');
    }

    async dismiss() {
        const incId = this.incidentId;
        this.hideModal();
        if (!incId) return;
        try {
            await fetch('/api/diagnostic/boot/dismiss', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ incident_id: incId }),
            });
            if (this.payload) {
                this.payload.dismissed = true;
                this.updateDrawerCard();
            }
        } catch (_err) {
            // Keep UI dismissed locally.
        }
    }

    async rescan() {
        try {
            const res = await fetch('/api/diagnostic/boot/rescan', { method: 'POST' });
            if (res.ok) {
                return { ok: true, status: res.status };
            }
            if (res.status === 409) {
                return { ok: false, busy: true, status: 409 };
            }
            return { ok: false, status: res.status, error: `HTTP ${res.status}` };
        } catch (err) {
            return { ok: false, error: err?.message || 'Network error' };
        }
    }

    exportZip() {
        if (!this.payload?.ready) {
            return false;
        }
        const a = document.createElement('a');
        a.href = '/api/diagnostic/boot/export.zip';
        a.download = '';
        document.body.appendChild(a);
        a.click();
        a.remove();
        return true;
    }

    renderDrawerCard(_containerEl) {
        this.updateDrawerCard();
    }

    updateDrawerCard() {
        const badge = document.getElementById('boot-health-badge');
        const summary = document.getElementById('boot-health-summary');
        if (!badge || !summary) return;
        if (!this.payload?.ready || !this.payload?.report) {
            badge.textContent = 'Scanning…';
            badge.className = 'boot-diag-badge sev-info';
            summary.textContent = 'Checking previous boot logs…';
            return;
        }
        const status = this.payload.report.status;
        const dot = (this.payload.should_alert && !this.payload.dismissed) ? ' ●' : '';
        badge.textContent = `${status.toUpperCase()}${dot}`;
        badge.className = `boot-diag-badge sev-${status === 'unclean_os' ? 'critical' : (status === 'clean' ? 'ok' : 'warning')}`;
        summary.textContent = this.payload.report.summary || '';
    }
}
