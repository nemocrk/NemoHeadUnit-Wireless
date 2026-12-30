import pytest

from backend.modules.diagnostic.boot.analyzer import analyze

pytestmark = pytest.mark.unit


def _base_evidence(**overrides):
    ev = {
        "platform": "linux",
        "boot_id": "boot-cur",
        "previous_boot_id": "boot-prev",
        "collected_at": "2026-12-30T16:00:00Z",
        "privileged_helper_used": True,
        "os_clean_shutdown": True,
        "dmi_bios": {"product_name": "HP Omni 10"},
        "power_snapshot": {"has_battery": True, "capacity": 80, "ac_online": True, "status": "Charging"},
        "sources": [],
    }
    ev.update(overrides)
    return ev


def _src(name, data, status="ok", content_type="text"):
    return {
        "name": name,
        "status": status,
        "byte_size": len(str(data)),
        "truncated": False,
        "note": "",
        "content_type": content_type,
        "data": data,
    }


def test_clean_boot_with_benign_baytrail_acpi_noise_does_not_alert():
    ev = _base_evidence(sources=[
        _src("kernel_curr_errors", "\n".join([
            "ACPI BIOS Error (bug): Could not resolve symbol [\\_SB.PCI0.I2C1]",
            "ACPI Exception: AE_NOT_FOUND, While resolving a named reference package element",
            "ACPI Exception: AE_ALREADY_EXISTS, CreateBufferField failure",
        ])),
    ])
    report = analyze(ev, {"session_id": "s1", "clean_exit": True}, [])
    assert report["status"] == "clean"
    assert report["should_alert"] is False
    assert all(f["severity"] == "info" for f in report["findings"])


def test_linux_kernel_panic_and_pstore_alert_critical():
    ev = _base_evidence(os_clean_shutdown=False, sources=[
        _src("journal_prev_errors", "Kernel panic - not syncing: Fatal exception\nCall Trace:"),
        _src("pstore", {"dmesg-ramoops-0": "Oops: 0002 [#1] SMP"}),
    ])
    report = analyze(ev, {"session_id": "s1", "clean_exit": True}, [])
    assert report["status"] == "unclean_os"
    assert report["should_alert"] is True
    assert report["findings"][0]["rule_id"] == "kernel_panic_or_bsod"
    assert report["findings"][0]["severity"] == "critical"


def test_sudden_power_loss_triggers_when_no_panic():
    ev = _base_evidence(
        os_clean_shutdown=False,
        power_snapshot={"has_battery": True, "capacity": 4, "ac_online": False, "status": "Discharging"},
        sources=[_src("journal_prev_tail", "systemd[1]: Started Head Unit")],
    )
    report = analyze(ev, {"session_id": "s1", "clean_exit": True}, [])
    assert report["status"] == "unclean_os"
    ids = [f["rule_id"] for f in report["findings"]]
    assert "sudden_power_loss" in ids
    assert "battery" in report["findings"][0]["summary"].lower()


def test_windows_event_41_bsod_and_whea_uncorrected():
    ev = _base_evidence(
        platform="win32",
        os_clean_shutdown=False,
        sources=[
            _src("win_system_events", [
                {"id": 41, "provider": "Microsoft-Windows-Kernel-Power", "data": {"BugcheckCode": "0x9f"}, "message": "Rebooted without cleanly shutting down"},
                {"id": 1001, "provider": "Microsoft-Windows-WER-SystemErrorReporting", "message": "Bugcheck 0x0000009f"},
                {"id": 18, "provider": "Microsoft-Windows-WHEA-Logger", "message": "A fatal hardware error has occurred"},
            ], content_type="json"),
        ],
    )
    report = analyze(ev, {"session_id": "s1", "clean_exit": True}, [])
    ids = [f["rule_id"] for f in report["findings"]]
    assert "kernel_panic_or_bsod" in ids
    assert "hardware_firmware_error" in ids
    assert "sudden_power_loss" not in ids


def test_windows_isolated_whea_corrected_stays_info():
    ev = _base_evidence(
        platform="win32",
        os_clean_shutdown=True,
        sources=[
            _src("win_system_events", [
                {"id": 19, "provider": "Microsoft-Windows-WHEA-Logger", "message": "A corrected hardware error has occurred"},
            ], content_type="json"),
        ],
    )
    report = analyze(ev, {"session_id": "s1", "clean_exit": True}, [])
    assert report["should_alert"] is False
    assert report["status"] == "clean"


def test_bert_stub_ignored_but_nonempty_bert_alerts():
    stub = _base_evidence(sources=[_src("acpi_bert", {"raw_data_length": 0, "raw_data_offset": 48}, content_type="json")])
    assert analyze(stub, {"session_id": "s1", "clean_exit": True}, [])["should_alert"] is False

    real = _base_evidence(sources=[_src("acpi_bert", {"raw_data_length": 256, "raw_data_offset": 48}, content_type="json")])
    rep = analyze(real, {"session_id": "s1", "clean_exit": True}, [])
    assert rep["should_alert"] is True
    assert rep["status"] == "anomaly"
    assert rep["findings"][0]["rule_id"] == "hardware_firmware_error"


def test_thermal_watchdog_oom_app_crash_and_repeated_boots():
    ev = _base_evidence(sources=[
        _src("journal_prev_errors", "\n".join([
            "thermal_zone0: critical temperature reached (105 C), shutting down",
            "watchdog: watchdog0: watchdog did not stop!",
            "Out of memory: Killed process 1234 (python3)",
        ])),
    ])
    recent = [
        {"boot_id": "b1", "os_clean_shutdown": False, "app_clean_exit": True},
        {"boot_id": "b2", "os_clean_shutdown": True, "app_clean_exit": False},
    ]
    report = analyze(ev, {"session_id": "s9", "clean_exit": False}, recent)
    ids = {f["rule_id"] for f in report["findings"]}
    assert {"thermal_shutdown", "watchdog_reset", "oom_kill", "app_unclean_exit", "repeated_unclean_boots"} <= ids
    assert report["status"] == "unclean_app"


def test_incident_id_is_deterministic_and_standalone_last_session_none_clean():
    ev = _base_evidence(sources=[])
    r1 = analyze(ev, None, [])
    r2 = analyze(ev, None, [])
    assert r1["incident_id"] == r2["incident_id"]
    assert r1["app_clean_exit"] is None
    assert r1["should_alert"] is False


def test_windows_repeated_whea_corrected_warns_and_draining_on_ac_notes_power():
    ev_whea = _base_evidence(
        platform="win32",
        sources=[
            _src("win_system_events", [
                {"id": 19, "provider": "Microsoft-Windows-WHEA-Logger", "message": f"Corrected #{i}"}
                for i in range(5)
            ], content_type="json"),
        ],
    )
    rep_whea = analyze(ev_whea, {"session_id": "s1", "clean_exit": True}, [])
    assert rep_whea["status"] == "anomaly"
    assert rep_whea["should_alert"] is True
    assert rep_whea["findings"][0]["severity"] == "warning"

    ev_ac = _base_evidence(
        os_clean_shutdown=False,
        power_snapshot={"has_battery": True, "capacity": 60, "ac_online": True, "status": "Discharging"},
        sources=[],
    )
    rep_ac = analyze(ev_ac, {"session_id": "s1", "clean_exit": True}, [])
    assert "draining while connected to ac power" in rep_ac["findings"][0]["summary"].lower()


def test_coredump_and_efi_vars_and_non_app_oom():
    ev = _base_evidence(sources=[
        _src("efi_crash_vars", ["dump-type0-1"], content_type="json"),
        _src("coredumps_meta", "Mon 2026-12-30  1234  1000  1000 SIGSEGV present /usr/bin/python3"),
        _src("journal_prev_errors", "Out of memory: Killed process 999 (chrome)"),
    ])
    rep = analyze(ev, {"session_id": "s1", "clean_exit": True}, [])
    by_id = {f["rule_id"]: f for f in rep["findings"]}
    assert by_id["hardware_firmware_error"]["severity"] == "critical"
    assert by_id["app_unclean_exit"]["severity"] == "warning"
    assert by_id["oom_kill"]["severity"] == "warning"


def test_whea_uncorrected_stays_critical_and_6005_cuts_off_prior_boot():
    ev_uncorr = _base_evidence(
        platform="win32",
        os_clean_shutdown=True,
        sources=[
            _src("win_system_events", [
                {"id": 6005, "provider": "EventLog", "message": "Event log service started"},
                {"id": 18, "provider": "Microsoft-Windows-WHEA-Logger", "message": "Uncorrected hardware error occurred"},
                {"id": 6005, "provider": "EventLog", "message": "Previous boot start"},
                {"id": 1001, "provider": "Microsoft-Windows-WER-SystemErrorReporting", "message": "Old BSOD"},
            ], content_type="json"),
        ],
    )
    rep = analyze(ev_uncorr, {"session_id": "s1", "clean_exit": True}, [])
    by_id = {f["rule_id"]: f for f in rep["findings"]}
    assert by_id["hardware_firmware_error"]["severity"] == "critical"
    assert "kernel_panic_or_bsod" not in by_id


def test_sources_none_and_non_numeric_battery_capacity_are_safe():
    ev = _base_evidence(
        os_clean_shutdown=False,
        power_snapshot={"has_battery": True, "capacity": True, "ac_online": False, "status": "Discharging"},
        sources=None,
    )
    rep = analyze(ev, {"session_id": "s1", "clean_exit": True}, [])
    assert rep["status"] == "unclean_os"
    assert rep["sources"] == []
    assert "battery is critically low" not in rep["summary"].lower()


def test_bare_call_trace_is_warning_not_critical_panic():
    ev = _base_evidence(sources=[
        _src("journal_prev_errors", "dic 30 17:20:27 NemoKarr-PC kernel: Call Trace:\n free_irq+0x16b/0x360"),
    ])
    rep = analyze(ev, {"session_id": "s1", "clean_exit": True}, [])
    assert rep["should_alert"] is True
    assert rep["status"] == "anomaly"
    assert rep["findings"][0]["rule_id"] == "kernel_call_trace"
    assert rep["findings"][0]["severity"] == "warning"
    assert "previous boot" in rep["findings"][0]["summary"].lower()


def test_current_boot_nonfatal_oops_says_current_boot_and_is_warning():
    ev = _base_evidence(
        os_clean_shutdown=True,
        sources=[
            _src("kernel_curr_errors", "Oops: 0002 [#1] SMP NOPTI\ncrystalcove_gpio_irq_handler+0x10b/0x150"),
        ],
    )
    rep = analyze(ev, {"session_id": "s1", "clean_exit": True}, [])
    assert rep["should_alert"] is True
    assert rep["status"] == "anomaly"
    assert rep["findings"][0]["rule_id"] == "kernel_oops_nonfatal"
    assert rep["findings"][0]["severity"] == "warning"
    assert "current boot" in rep["findings"][0]["summary"].lower()
    assert "previous boot" not in rep["findings"][0]["summary"].lower()

