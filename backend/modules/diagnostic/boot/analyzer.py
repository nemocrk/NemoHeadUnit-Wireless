"""Pure deterministic offline rule engine for boot & crash diagnostics."""

import hashlib
import re
from typing import Optional

_SEV_RANK = {"critical": 3, "warning": 2, "info": 1}

_BENIGN_ACPI_RE = re.compile(
    r"ACPI BIOS Error.*Could not resolve symbol|"
    r"ACPI Exception:\s*AE_NOT_FOUND|"
    r"ACPI Exception:\s*AE_ALREADY_EXISTS|"
    r"ACPI Exception:\s*AE_TIME",
    re.IGNORECASE,
)

_PANIC_RE = re.compile(r"Kernel panic|BUG:", re.IGNORECASE)
_OOPS_RE = re.compile(r"Oops:", re.IGNORECASE)
_CALL_TRACE_RE = re.compile(r"Call Trace:", re.IGNORECASE)
_THERMAL_RE = re.compile(r"critical temperature reached|THERMTRIP|thermal_zone.*shutting down", re.IGNORECASE)
_WATCHDOG_RE = re.compile(r"watchdog:.*did not stop|iTCO_wdt.*reset|watchdog timeout", re.IGNORECASE)
_HW_ERR_RE = re.compile(
    r"mce:\s*\[Hardware Error\]|EDAC.*UE|BERT.*error record|blk_update_request:\s*I/O error|mmc\d+.*timeout",
    re.IGNORECASE,
)
_OOM_RE = re.compile(r"Out of memory:\s*Killed process.*", re.IGNORECASE)
_APP_OOM_RE = re.compile(r"python|nemo|qt6_gui", re.IGNORECASE)


def _source_map(evidence: dict) -> dict[str, dict]:
    return {s.get("name", ""): s for s in (evidence.get("sources") or []) if isinstance(s, dict)}


def _first_lines(text: str, pattern: re.Pattern, limit: int = 3) -> list[str]:
    hits = []
    for line in text.splitlines():
        if pattern.search(line):
            hits.append(line.strip()[:240])
            if len(hits) >= limit:
                break
    return hits


def _collect_text_refs(text_sources: list[tuple[str, str]], pattern: re.Pattern, limit: int = 2) -> list[dict]:
    refs = []
    for sname, body in text_sources:
        for line in _first_lines(body, pattern, limit=limit):
            refs.append({"source": sname, "excerpt": line})
    return refs


def _safe_int(value: object, default: int = -1) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _make_finding(
    rule_id: str,
    category: str,
    severity: str,
    confidence: float,
    title: str,
    summary: str,
    suggested_action: str,
    refs: list[dict],
) -> dict:
    return {
        "rule_id": rule_id,
        "category": category,
        "severity": severity,
        "confidence": round(confidence, 2),
        "title": title,
        "summary": summary,
        "suggested_action": suggested_action,
        "evidence_refs": refs[:5],
    }


def _boot_window_phrase(refs: list[dict]) -> str:
    sources = {str(r.get("source", "")) for r in refs if isinstance(r, dict)}
    has_curr = "kernel_curr_errors" in sources
    has_prev = bool(sources - {"kernel_curr_errors"})
    if has_curr and has_prev:
        return "during both the previous and current boots"
    if has_curr:
        return "during the current boot"
    return "during the previous boot"


def _collect_text_sources(smap: dict[str, dict]) -> list[tuple[str, str]]:
    text_sources: list[tuple[str, str]] = []
    for name in ("journal_prev_errors", "journal_prev_tail", "kernel_curr_errors", "syslog_fallback"):
        src = smap.get(name)
        if src and isinstance(src.get("data"), str) and src["data"]:
            text_sources.append((name, src["data"]))

    pstore = smap.get("pstore")
    if pstore and isinstance(pstore.get("data"), dict):
        pstore_text = "\n".join(f"[{k}] {v}" for k, v in pstore["data"].items() if isinstance(v, str))
        if pstore_text:
            text_sources.append(("pstore", pstore_text))

    return text_sources


def _parse_windows_events(win_events: list) -> tuple[list[dict], list[dict], list[dict], list[dict], bool]:
    panic_refs: list[dict] = []
    whea_fatal: list[dict] = []
    whea_corrected: list[dict] = []
    win_thermal: list[dict] = []
    win_bsod = False

    seen_current_boot_start = False
    for ev in win_events:
        if not isinstance(ev, dict):
            continue
        eid = _safe_int(ev.get("id"), -1)
        if eid == 6005:
            if not seen_current_boot_start:
                seen_current_boot_start = True
                continue
            break
        provider = str(ev.get("provider", ""))
        msg = str(ev.get("message", ""))[:240]
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}

        if eid == 1001 and "WER" in provider:
            win_bsod = True
            panic_refs.append({"source": "win_system_events", "excerpt": f"Event 1001: {msg}"})
        elif eid == 41 and str(data.get("BugcheckCode", "0")).lower() not in ("0", "0x0", ""):
            win_bsod = True
            panic_refs.append({"source": "win_system_events", "excerpt": f"Event 41 BugcheckCode={data.get('BugcheckCode')}"})
        elif "WHEA-Logger" in provider and eid in (18, 19, 46, 47):
            ref = {"source": "win_system_events", "excerpt": f"Event {eid}: {msg}"}
            if eid == 19 or (
                re.search(r"\bcorrected\b", msg, re.IGNORECASE)
                and not re.search(r"\b(?:uncorrected|fatal)\b", msg, re.IGNORECASE)
            ):
                whea_corrected.append(ref)
            else:
                whea_fatal.append(ref)
        elif eid in (86, 125) and ("Thermal" in provider or "thermal" in msg.lower()):
            win_thermal.append({"source": "win_system_events", "excerpt": f"Event {eid}: {msg}"})

    return panic_refs, whea_fatal, whea_corrected, win_thermal, win_bsod


def analyze(evidence: dict, last_session: Optional[dict], recent_boots: list[dict]) -> dict:
    """Analyze collected evidence bundle and previous app session state into a BootReport."""
    smap = _source_map(evidence)
    findings: list[dict] = []

    os_clean = evidence.get("os_clean_shutdown")
    app_clean: Optional[bool] = None
    prev_session_id = "none"
    if isinstance(last_session, dict):
        app_clean = bool(last_session.get("clean_exit", False))
        prev_session_id = str(last_session.get("session_id") or "none")

    text_sources = _collect_text_sources(smap)

    # 1. Benign ACPI firmware noise (info only — never triggers modal alert)
    benign_refs = _collect_text_refs(text_sources, _BENIGN_ACPI_RE)
    if benign_refs:
        findings.append(_make_finding(
            "benign_acpi_bios_noise", "firmware", "info", 0.5,
            "Known Benign ACPI BIOS Messages",
            "Firmware emitted common non-fatal ACPI lookup warnings during boot.",
            "No action needed unless paired with power or hardware errors.",
            benign_refs,
        ))

    # 2. Linux panic / Oops / Call Trace / pstore + 3. Windows Event Viewer events
    panic_refs = _collect_text_refs(text_sources, _PANIC_RE)
    oops_refs = _collect_text_refs(text_sources, _OOPS_RE) if not panic_refs else []
    call_trace_refs = _collect_text_refs(text_sources, _CALL_TRACE_RE) if (not panic_refs and not oops_refs) else []
    win_sys = smap.get("win_system_events", {}).get("data")
    win_events = win_sys if isinstance(win_sys, list) else []
    win_app = smap.get("win_app_events", {}).get("data")
    win_app_events = win_app if isinstance(win_app, list) else []

    win_panic_refs, whea_fatal, whea_corrected, win_thermal, win_bsod = _parse_windows_events(win_events)
    panic_refs.extend(win_panic_refs)

    if panic_refs:
        when = _boot_window_phrase(panic_refs)
        findings.append(_make_finding(
            "kernel_panic_or_bsod", "kernel", "critical", 0.95,
            "Kernel Panic / BSOD Detected",
            f"System experienced a fatal kernel crash or Windows stop error {when}.",
            "Export the ZIP bundle and inspect the panic trace / BugCheck code.",
            panic_refs,
        ))
    elif oops_refs:
        when = _boot_window_phrase(oops_refs)
        findings.append(_make_finding(
            "kernel_oops_nonfatal", "kernel", "warning", 0.85,
            "Kernel Oops (Non-Fatal Thread Crash)",
            f"A kernel thread hit an Oops {when}, but the OS continued running.",
            "Export the ZIP bundle and inspect the faulting kernel module or IRQ handler.",
            oops_refs,
        ))
    elif call_trace_refs:
        when = _boot_window_phrase(call_trace_refs)
        findings.append(_make_finding(
            "kernel_call_trace", "kernel", "warning", 0.7,
            "Kernel Warning / Call Trace",
            f"Kernel logged a non-fatal call trace (e.g., driver warning or module unload) {when}.",
            "Export the ZIP bundle to inspect the offending driver stack trace if instability occurs.",
            call_trace_refs,
        ))

    # 4. Thermal shutdown
    thermal_refs = list(win_thermal) + _collect_text_refs(text_sources, _THERMAL_RE)
    if thermal_refs:
        findings.append(_make_finding(
            "thermal_shutdown", "thermal", "critical", 0.9,
            "Critical Thermal Shutdown",
            "Hardware exceeded critical temperature limits and triggered protection.",
            "Check tablet cooling, enclosure airflow, sunlight exposure, and battery temperature.",
            thermal_refs,
        ))

    # 5. Watchdog reset
    wd_refs = _collect_text_refs(text_sources, _WATCHDOG_RE)
    if wd_refs:
        findings.append(_make_finding(
            "watchdog_reset", "hardware", "critical", 0.85,
            "Hardware Watchdog Reset",
            "System stopped responding and was forcibly reset by the hardware watchdog.",
            "Check for frozen drivers, C-state hangs, or kernel warnings prior to reset.",
            wd_refs,
        ))

    # 6. Hardware / Firmware / BERT / EFI / Storage errors
    hw_refs = list(whea_fatal) + _collect_text_refs(text_sources, _HW_ERR_RE)

    bert = smap.get("acpi_bert", {}).get("data")
    if isinstance(bert, dict) and _safe_int(bert.get("raw_data_length", 0), 0) > 0:
        hw_refs.append({"source": "acpi_bert", "excerpt": f"ACPI BERT contains {bert['raw_data_length']} bytes of boot error data"})

    efi_vars = smap.get("efi_crash_vars", {}).get("data")
    if isinstance(efi_vars, list) and efi_vars:
        hw_refs.append({"source": "efi_crash_vars", "excerpt": f"Found {len(efi_vars)} EFI crash dump variable(s)"})

    if hw_refs:
        findings.append(_make_finding(
            "hardware_firmware_error", "firmware", "critical", 0.9,
            "Hardware / Firmware Error Recorded",
            "Firmware, CPU, memory, or storage reported an uncorrected hardware error.",
            "Export the ZIP report and inspect BERT/WHEA/MCE/storage entries.",
            hw_refs,
        ))
    elif len(whea_corrected) >= 5:
        findings.append(_make_finding(
            "hardware_firmware_error", "firmware", "warning", 0.7,
            "Repeated Corrected Hardware Errors",
            f"WHEA logged {len(whea_corrected)} corrected hardware errors.",
            "Monitor device stability and inspect power delivery or thermals.",
            whea_corrected,
        ))
    elif whea_corrected:
        findings.append(_make_finding(
            "whea_corrected_info", "firmware", "info", 0.4,
            "Isolated Corrected Hardware Error",
            f"WHEA logged {len(whea_corrected)} isolated corrected error(s).",
            "No immediate action required unless count increases.",
            whea_corrected,
        ))

    # 7. OOM killer
    oom_refs = _collect_text_refs(text_sources, _OOM_RE)
    oom_hits_app = any(_APP_OOM_RE.search(ref["excerpt"]) for ref in oom_refs)
    if oom_refs:
        findings.append(_make_finding(
            "oom_kill", "memory", "critical" if oom_hits_app else "warning", 0.85,
            "Out-of-Memory Kill Detected",
            "The Linux OOM killer terminated a process due to exhausted RAM.",
            "Check memory usage of head-unit modules and background services.",
            oom_refs,
        ))

    # 8. Sudden power loss (only when no panic/bsod/thermal/watchdog already explained OS unclean reboot)
    explained_os = bool(panic_refs or win_bsod or thermal_refs or wd_refs)
    if os_clean is False and not explained_os:
        pwr = evidence.get("power_snapshot") if isinstance(evidence.get("power_snapshot"), dict) else {}
        cap = pwr.get("capacity")
        draining_on_ac = pwr.get("ac_online") is True and pwr.get("status") == "Discharging"
        note = ""
        if isinstance(cap, (int, float)) and not isinstance(cap, bool) and cap <= 15:
            note = f" Battery is critically low ({cap}%)."
        elif draining_on_ac:
            note = " Battery appears to be draining while connected to AC power."
        refs = [{"source": "os_shutdown", "excerpt": "Previous boot ended without a recorded clean shutdown."}]
        if note:
            refs.append({"source": "power_supply", "excerpt": note.strip()})
        findings.append(_make_finding(
            "sudden_power_loss", "power", "critical", 0.85,
            "Sudden Power Loss",
            f"Device shut down unexpectedly with no kernel panic or thermal trip.{note}",
            "Check 12V/AC power supply, battery health, and ignition cutoff wiring.",
            refs,
        ))

    # 9. App unclean exit / crash
    app_refs = []
    if app_clean is False:
        app_refs.append({"source": "boot_session", "excerpt": f"Previous app session {prev_session_id} did not exit cleanly."})
    for ev in win_app_events:
        if isinstance(ev, dict):
            app_refs.append({"source": "win_app_events", "excerpt": f"Event {ev.get('id')}: {str(ev.get('message', ''))[:200]}"})
    cd_meta = smap.get("coredumps_meta", {}).get("data")
    if isinstance(cd_meta, str) and _APP_OOM_RE.search(cd_meta):
        first_line = next((ln for ln in cd_meta.splitlines() if ln.strip()), "")
        app_refs.append({"source": "coredumps_meta", "excerpt": first_line[:200]})
    if app_refs:
        findings.append(_make_finding(
            "app_unclean_exit", "app", "warning", 0.85,
            "Application Did Not Exit Cleanly",
            "NemoHeadUnit stopped unexpectedly or crashed during the previous run.",
            "Export the ZIP report and review application logs and coredump metadata.",
            app_refs,
        ))

    # 10. Repeated unclean boots pattern
    recent_tail = list(recent_boots or [])[-5:]
    unclean_count = sum(
        1 for b in recent_tail
        if isinstance(b, dict) and (b.get("os_clean_shutdown") is False or b.get("app_clean_exit") is False)
    )
    if unclean_count >= 2:
        findings.append(_make_finding(
            "repeated_unclean_boots", "pattern", "warning", 0.75,
            "Repeated Unclean Boots",
            f"{unclean_count} of the last {len(recent_tail)} recorded boots/sessions ended uncleanly.",
            "Investigate recurring power supply instability, thermal throttling, or crashing services.",
            [{"source": "recent_boots", "excerpt": f"{unclean_count}/{len(recent_tail)} recent entries unclean"}],
        ))

    findings.sort(key=lambda f: (_SEV_RANK.get(f["severity"], 0), f["confidence"]), reverse=True)
    alerting = [f for f in findings if f["severity"] in ("critical", "warning")]
    should_alert = bool(os_clean is False or app_clean is False or alerting)

    if os_clean is False:
        status = "unclean_os"
    elif app_clean is False:
        status = "unclean_app"
    elif alerting:
        status = "anomaly"
    else:
        status = "clean"

    boot_id = str(evidence.get("boot_id") or "unknown")
    rule_key = ",".join(sorted(f["rule_id"] for f in alerting))
    incident_id = hashlib.sha256(f"{boot_id}|{rule_key}|{prev_session_id}".encode("utf-8")).hexdigest()[:12]

    summary = findings[0]["summary"] if alerting else "Previous boot and application session look healthy."

    return {
        "status": status,
        "should_alert": should_alert,
        "incident_id": incident_id,
        "os_clean_shutdown": os_clean,
        "app_clean_exit": app_clean,
        "summary": summary,
        "findings": findings,
        "sources": [
            {
                "name": s.get("name", ""),
                "status": s.get("status", "unavailable"),
                "byte_size": _safe_int(s.get("byte_size", 0), 0),
                "truncated": bool(s.get("truncated", False)),
                "note": str(s.get("note", "")),
            }
            for s in (evidence.get("sources") or [])
            if isinstance(s, dict)
        ],
        "privileged_helper_used": bool(evidence.get("privileged_helper_used", False)),
        "boot_id": boot_id,
        "previous_boot_id": evidence.get("previous_boot_id"),
        "dmi_bios": evidence.get("dmi_bios") or {},
        "power_snapshot": evidence.get("power_snapshot") or {},
        "collected_at": evidence.get("collected_at") or "",
    }
