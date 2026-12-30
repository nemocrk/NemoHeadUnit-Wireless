import json
import struct
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from backend.modules.diagnostic.boot.collectors import (
    MAX_BERT_BYTES,
    MAX_PSTORE_FILES,
    MAX_SOURCE_BYTES,
    collect_evidence,
    infer_linux_clean_shutdown,
    infer_windows_clean_shutdown,
    parse_acpi_bert_header,
    parse_windows_events_xml,
)

pytestmark = pytest.mark.unit


def test_parse_acpi_bert_header_distinguishes_stub_vs_populated():
    stub = b"BERT" + struct.pack("<I", 48) + b"\x01" * 28 + struct.pack("<I", 0) + struct.pack("<Q", 0)
    parsed_stub = parse_acpi_bert_header(stub)
    assert parsed_stub["signature"] == "BERT"
    assert parsed_stub["raw_data_length"] == 0

    real = b"BERT" + struct.pack("<I", 48) + b"\x01" * 28 + struct.pack("<I", 128) + struct.pack("<Q", 0x12345678)
    parsed_real = parse_acpi_bert_header(real)
    assert parsed_real["raw_data_length"] == 128
    assert parsed_real["region_address"] == 0x12345678

    short = parse_acpi_bert_header(b"BERT\x00")
    assert short["signature"] == ""
    assert short["raw_data_length"] == 0


def test_infer_linux_clean_shutdown():
    assert infer_linux_clean_shutdown("", "", volatile_journal=True) is None
    assert infer_linux_clean_shutdown("Reached target Power-Off.", "", volatile_journal=False) is True
    assert infer_linux_clean_shutdown("systemd[1]: Starting foo", "", volatile_journal=False) is False
    assert infer_linux_clean_shutdown("", "shutdown system down  6.6", volatile_journal=True) is True
    # Unclean reboot behind an older clean shutdown must return False
    wtmp_unclean = (
        "reboot   system boot  6.6  Wed Dec 30 12:00\n"
        "reboot   system boot  6.6  Wed Dec 30 11:00\n"
        "shutdown system down  6.6  Wed Dec 30 10:00\n"
    )
    assert infer_linux_clean_shutdown("", wtmp_unclean, volatile_journal=True) is False
    wtmp_clean = (
        "reboot   system boot  6.6  Wed Dec 30 12:00\n"
        "shutdown system down  6.6  Wed Dec 30 11:55\n"
        "reboot   system boot  6.6  Wed Dec 30 11:00\n"
    )
    assert infer_linux_clean_shutdown("", wtmp_clean, volatile_journal=True) is True


def test_parse_windows_events_xml_and_clean_inference():
    xml = """<Events>
      <Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">
        <System>
          <Provider Name="Microsoft-Windows-Kernel-Power"/>
          <EventID>41</EventID>
          <TimeCreated SystemTime="2026-12-30T10:00:00Z"/>
        </System>
        <EventData><Data Name="BugcheckCode">159</Data></EventData>
      </Event>
      <Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">
        <System>
          <Provider Name="User32"/>
          <EventID>1074</EventID>
          <TimeCreated SystemTime="2026-12-30T09:00:00Z"/>
        </System>
        <EventData></EventData>
      </Event>
    </Events>"""
    events = parse_windows_events_xml(xml)
    assert len(events) == 2
    assert events[0]["id"] == 41
    assert events[0]["data"]["BugcheckCode"] == "159"
    assert infer_windows_clean_shutdown(events) is False
    assert infer_windows_clean_shutdown([events[1]]) is True
    assert infer_windows_clean_shutdown([]) is None
    assert parse_windows_events_xml("") == []
    assert parse_windows_events_xml("<not-valid-xml") == []


def test_linux_collect_falls_back_when_dbus_helper_unavailable():
    with patch("sys.platform", "linux"), \
         patch("backend.modules.diagnostic.boot.collectors._call_linux_dbus_helper", return_value=None), \
         patch("backend.modules.diagnostic.boot.collectors._collect_linux_local", return_value={"platform": "linux", "privileged_helper_used": False, "sources": []}):
        ev = collect_evidence(use_privileged_helper=True)
        assert ev["privileged_helper_used"] is False


def test_linux_collect_uses_dbus_helper_when_available():
    expected = {"platform": "linux", "privileged_helper_used": True, "sources": []}
    with patch("sys.platform", "linux"), \
         patch("backend.modules.diagnostic.boot.collectors._call_linux_dbus_helper", return_value=expected) as mock_helper, \
         patch("backend.modules.diagnostic.boot.collectors._collect_linux_local") as mock_local:
        ev = collect_evidence(use_privileged_helper=True)
        assert ev is expected
        mock_helper.assert_called_once()
        mock_local.assert_not_called()

    with patch("sys.platform", "linux"), \
         patch("backend.modules.diagnostic.boot.collectors._call_linux_dbus_helper") as mock_helper, \
         patch("backend.modules.diagnostic.boot.collectors._collect_linux_local", return_value={"platform": "linux", "privileged_helper_used": False, "sources": []}):
        ev = collect_evidence(use_privileged_helper=False)
        assert ev["privileged_helper_used"] is False
        mock_helper.assert_not_called()


def test_call_linux_dbus_helper_success_and_error(monkeypatch):
    from backend.modules.diagnostic.boot import collectors

    mock_proxy = MagicMock()
    mock_proxy.CollectBootEvidence.return_value = json.dumps({"platform": "linux", "boot_id": "b1", "sources": []})
    mock_bus = MagicMock()
    mock_bus.get_object.return_value = object()
    mock_dbus = SimpleNamespace(
        SystemBus=MagicMock(return_value=mock_bus),
        Interface=MagicMock(return_value=mock_proxy),
    )

    monkeypatch.delenv("DBUS_SYSTEM_BUS_ADDRESS", raising=False)
    with patch.dict(sys.modules, {"dbus": mock_dbus}):
        res = collectors._call_linux_dbus_helper()
        assert res is not None
        assert res["privileged_helper_used"] is True
        assert res["boot_id"] == "b1"
        mock_proxy.CollectBootEvidence.assert_called_once_with(timeout=5.0)

        mock_proxy.CollectBootEvidence.side_effect = RuntimeError("dbus timeout")
        assert collectors._call_linux_dbus_helper() is None


def test_truncate_text_caps_at_max_source_bytes():
    from backend.modules.diagnostic.boot.collectors import _truncate_text

    small = "hello"
    txt, sz, trunc = _truncate_text(small)
    assert txt == small
    assert sz == 5
    assert trunc is False

    big = "a" * (MAX_SOURCE_BYTES + 500)
    txt2, sz2, trunc2 = _truncate_text(big)
    assert len(txt2.encode("utf-8")) == MAX_SOURCE_BYTES
    assert sz2 == MAX_SOURCE_BYTES + 500
    assert trunc2 is True


def test_collect_windows_local_collects_and_filters(tmp_path, monkeypatch):
    from backend.modules.diagnostic.boot import collectors

    sys_root = tmp_path / "Windows"
    minidump = sys_root / "Minidump"
    minidump.mkdir(parents=True)
    (sys_root / "MEMORY.DMP").write_bytes(b"dump")
    (minidump / "01.dmp").write_bytes(b"mini")
    monkeypatch.setenv("SystemRoot", str(sys_root))

    ps_json = json.dumps({
        "boot_id": "2026-12-30T10:00:00Z",
        "sys_vendor": "HP",
        "product_name": "Omni 10",
        "bios_version": "F.10",
        "bios_date": "2014-01-01",
    })
    sys_xml = """<Events>
      <Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">
        <System><Provider Name="User32"/><EventID>1074</EventID><TimeCreated SystemTime="2026-12-30T09:00:00Z"/></System>
        <EventData></EventData>
      </Event>
    </Events>"""
    app_xml = """<Events>
      <Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">
        <System><Provider Name="Application Error"/><EventID>1000</EventID><TimeCreated SystemTime="2026-12-30T09:30:00Z"/></System>
        <EventData><Data>python.exe</Data></EventData>
      </Event>
      <Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">
        <System><Provider Name="Application Error"/><EventID>1000</EventID><TimeCreated SystemTime="2026-12-30T09:31:00Z"/></System>
        <EventData><Data>other.exe</Data></EventData>
      </Event>
    </Events>"""

    def fake_run(cmd, timeout=10.0):
        if cmd[0] == "powershell":
            return 0, ps_json, ""
        if cmd[0] == "wevtutil" and cmd[2] == "System":
            return 0, sys_xml, ""
        if cmd[0] == "wevtutil" and cmd[2] == "Application":
            return 0, app_xml, ""
        return 1, "", "unexpected"

    with patch("sys.platform", "win32"), \
         patch("backend.modules.diagnostic.boot.collectors._run_cmd", side_effect=fake_run), \
         patch("backend.modules.diagnostic.boot.collectors._read_power_windows", return_value={"has_battery": True, "capacity": 85, "status": "Charging", "ac_online": True}):
        ev = collect_evidence()

    assert ev["platform"] == "win32"
    assert ev["boot_id"] == "2026-12-30T10:00:00Z"
    assert ev["os_clean_shutdown"] is True
    assert ev["dmi_bios"]["product_name"] == "Omni 10"
    smap = {s["name"]: s for s in ev["sources"]}
    assert len(smap["win_app_events"]["data"]) == 1
    assert len(smap["win_minidumps_meta"]["data"]) == 2


def test_collect_linux_local_caps_and_analyzer_compatibility(tmp_path):
    from backend.modules.diagnostic.boot import collectors
    from backend.modules.diagnostic.boot.analyzer import analyze

    # Build a fake sysfs/proc/var tree inside tmp_path
    boot_id_file = tmp_path / "boot_id"
    boot_id_file.write_text("boot-cur-123\n", encoding="utf-8")

    pstore_dir = tmp_path / "pstore"
    pstore_dir.mkdir()
    for i in range(MAX_PSTORE_FILES + 3):
        f = pstore_dir / f"dmesg-ramoops-{i:02d}"
        f.write_bytes(b"Oops: line\n" * 5)

    bert_file = tmp_path / "BERT"
    bert_payload = b"BERT" + struct.pack("<I", 48) + b"\x01" * 28 + struct.pack("<I", 128) + struct.pack("<Q", 0x1000) + (b"\xAA" * (MAX_BERT_BYTES + 100))
    bert_file.write_bytes(bert_payload)

    efi_dir = tmp_path / "efivars"
    efi_dir.mkdir()
    (efi_dir / "dump-type0-1").write_bytes(b"efi")

    dmi_dir = tmp_path / "dmi"
    dmi_dir.mkdir()
    (dmi_dir / "sys_vendor").write_text("Hewlett-Packard\n", encoding="utf-8")
    (dmi_dir / "product_name").write_text("HP Omni 10\n", encoding="utf-8")

    ps_dir = tmp_path / "power_supply"
    ac_dir = ps_dir / "AC"
    bat_dir = ps_dir / "BAT0"
    ac_dir.mkdir(parents=True)
    bat_dir.mkdir(parents=True)
    (ac_dir / "type").write_text("Mains\n", encoding="utf-8")
    (ac_dir / "online").write_text("1\n", encoding="utf-8")
    (bat_dir / "type").write_text("Battery\n", encoding="utf-8")
    (bat_dir / "present").write_text("1\n", encoding="utf-8")
    (bat_dir / "capacity").write_text("72\n", encoding="utf-8")
    (bat_dir / "status").write_text("Charging\n", encoding="utf-8")

    journal_dir = tmp_path / "journal"
    journal_dir.mkdir()

    def map_path(p: Path) -> Path:
        s = p.as_posix()
        mapping = {
            "/proc/sys/kernel/random/boot_id": boot_id_file,
            "/var/log/journal": journal_dir,
            "/sys/fs/pstore": pstore_dir,
            "/sys/firmware/acpi/tables/BERT": bert_file,
            "/sys/firmware/efi/efivars": efi_dir,
            "/sys/class/power_supply": ps_dir,
            "/sys/class/dmi/id": dmi_dir,
            "/var/lib/systemd/coredump": tmp_path / "nocoredump",
        }
        if s in mapping:
            return mapping[s]
        return p

    orig_path = collectors.Path

    def fake_path(arg):
        return map_path(orig_path(arg))

    def fake_run(cmd, timeout=10.0):
        if cmd[:2] == ["journalctl", "--list-boots"]:
            return 0, json.dumps([{"boot_id": "boot-prev-1"}, {"boot_id": "boot-cur-123"}]), ""
        if cmd[0] == "last":
            return 0, "reboot   system boot  6.6\n", ""
        if cmd[:4] == ["journalctl", "-b", "-1", "-p"]:
            return 0, "Kernel panic - not syncing\n", ""
        if cmd[:3] == ["journalctl", "-b", "-1"]:
            return 0, "systemd[1]: Started foo\n", ""
        if cmd[:4] == ["journalctl", "-b", "0", "-k"]:
            return 0, "", ""
        return 1, "", "not available"

    with patch.object(collectors, "Path", side_effect=fake_path), \
         patch.object(collectors, "_run_cmd", side_effect=fake_run), \
         patch("shutil.which", return_value=None):
        ev = collectors._collect_linux_local()

    assert ev["boot_id"] == "boot-cur-123"
    assert ev["previous_boot_id"] == "boot-prev-1"
    assert ev["os_clean_shutdown"] is False
    assert ev["power_snapshot"]["ac_online"] is True
    assert ev["power_snapshot"]["capacity"] == 72

    smap = {s["name"]: s for s in ev["sources"]}
    assert len(smap["pstore"]["data"]) == MAX_PSTORE_FILES
    assert smap["pstore"]["truncated"] is False
    assert smap["acpi_bert"]["byte_size"] == MAX_BERT_BYTES
    assert smap["acpi_bert"]["truncated"] is True
    assert smap["acpi_bert"]["data"]["raw_data_length"] == 128

    report = analyze(ev, {"session_id": "s1", "clean_exit": True}, [])
    assert report["status"] == "unclean_os"
    assert report["should_alert"] is True


def test_run_cmd_encoding_and_unicode_decode_error():
    from backend.modules.diagnostic.boot import collectors

    ok_res = MagicMock(returncode=0, stdout="ok", stderr="")
    with patch("backend.modules.diagnostic.boot.collectors.subprocess.run", return_value=ok_res) as mock_run:
        rc, out, err = collectors._run_cmd(["echo", "hi"])
        assert (rc, out, err) == (0, "ok", "")
        kwargs = mock_run.call_args.kwargs
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["errors"] == "replace"

    with patch(
        "backend.modules.diagnostic.boot.collectors.subprocess.run",
        side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
    ):
        rc, out, err = collectors._run_cmd(["bad-encoding"])
        assert rc == 1
        assert out == ""
        assert "invalid start byte" in err


def test_infer_windows_clean_shutdown_recent_boot_window_and_wer():
    # (a) Old Event 41 behind a newer clean 1074/6006 (newest-first, with current boot 6005 at top) -> True
    events_clean_after_old_crash = [
        {"id": 6005, "provider": "EventLog"},
        {"id": 6006, "provider": "EventLog"},
        {"id": 1074, "provider": "User32"},
        {"id": 6005, "provider": "EventLog"},
        {"id": 41, "provider": "Microsoft-Windows-Kernel-Power"},
    ]
    assert infer_windows_clean_shutdown(events_clean_after_old_crash) is True

    # Old Event 41 behind previous boot's 6005 without 1074/6006 -> stops at previous 6005, returns None
    events_stopped_at_prev_boot = [
        {"id": 6005, "provider": "EventLog"},
        {"id": 6005, "provider": "EventLog"},
        {"id": 41, "provider": "Microsoft-Windows-Kernel-Power"},
    ]
    assert infer_windows_clean_shutdown(events_stopped_at_prev_boot) is None

    # (b) Non-WER Event 1001 ignored, while WER Event 1001 returns False
    events_non_wer_1001 = [
        {"id": 6005, "provider": "EventLog"},
        {"id": 1001, "provider": "Microsoft-Windows-Dhcp-Client"},
        {"id": 1074, "provider": "User32"},
    ]
    assert infer_windows_clean_shutdown(events_non_wer_1001) is True

    events_wer_1001 = [
        {"id": 6005, "provider": "EventLog"},
        {"id": 1001, "provider": "Microsoft-Windows-WER-SystemErrorReporting"},
        {"id": 1074, "provider": "User32"},
    ]
    assert infer_windows_clean_shutdown(events_wer_1001) is False


def test_linux_bounded_pstore_and_syslog_fallback_caps(tmp_path):
    from backend.modules.diagnostic.boot import collectors

    boot_id_file = tmp_path / "boot_id"
    boot_id_file.write_text("boot-cap-1\n", encoding="utf-8")

    # 3 pstore files exceeding combined MAX_SOURCE_BYTES
    pstore_dir = tmp_path / "pstore"
    pstore_dir.mkdir()
    half_plus = (MAX_SOURCE_BYTES // 2) + 1024
    for i in range(3):
        f = pstore_dir / f"dmesg-ramoops-{i:02d}"
        f.write_bytes((f"{i}".encode("ascii")) * half_plus)

    # Large syslog_fallback (> MAX_SOURCE_BYTES) with volatile journal
    syslog_file = tmp_path / "syslog.1"
    prefix = b"OLD_LINE\n" * 100
    tail_marker = b"TAIL_END_MARKER\n"
    syslog_file.write_bytes(prefix + (b"X" * (MAX_SOURCE_BYTES + 1000)) + tail_marker)

    missing = tmp_path / "missing"
    orig_path = collectors.Path

    def fake_path(arg):
        s = orig_path(arg).as_posix()
        mapping = {
            "/proc/sys/kernel/random/boot_id": boot_id_file,
            "/var/log/journal": missing,
            "/var/log/kern.log.1": missing,
            "/var/log/syslog.1": syslog_file,
            "/sys/fs/pstore": pstore_dir,
            "/sys/firmware/acpi/tables/BERT": missing,
            "/sys/firmware/efi/efivars": missing,
            "/sys/class/power_supply": missing,
            "/sys/class/dmi/id": missing,
            "/var/lib/systemd/coredump": missing,
        }
        return mapping.get(s, orig_path(arg))

    with patch.object(collectors, "Path", side_effect=fake_path), \
         patch.object(collectors, "_run_cmd", return_value=(1, "", "unavailable")), \
         patch("shutil.which", return_value=None):
        ev = collectors._collect_linux_local()

    smap = {s["name"]: s for s in ev["sources"]}
    assert smap["pstore"]["truncated"] is True
    assert smap["pstore"]["byte_size"] == MAX_SOURCE_BYTES
    assert len(smap["pstore"]["data"]) == 2

    assert smap["syslog_fallback"]["truncated"] is True
    assert smap["syslog_fallback"]["byte_size"] == syslog_file.stat().st_size
    assert "TAIL_END_MARKER" in smap["syslog_fallback"]["data"]
    assert "OLD_LINE" not in smap["syslog_fallback"]["data"]


def test_linux_wtmp_rc_gate_fallback_continue_oserror_and_boots_cap(tmp_path):
    from backend.modules.diagnostic.boot import collectors

    boot_id_file = tmp_path / "boot_id"
    boot_id_file.write_text("boot-edge-1\n", encoding="utf-8")

    kern_log = tmp_path / "kern.log.1"
    kern_log.write_text("blocked\n", encoding="utf-8")
    syslog_file = tmp_path / "syslog.1"
    syslog_file.write_text("SYSLOG_OK\n", encoding="utf-8")

    pstore_dir = tmp_path / "pstore"
    pstore_dir.mkdir()
    (pstore_dir / "good").write_text("ok-entry", encoding="utf-8")
    (pstore_dir / "vanish").write_text("gone", encoding="utf-8")

    efi_dir = tmp_path / "efivars"
    efi_dir.mkdir()
    (efi_dir / "dump-type0-1").write_bytes(b"efi")

    missing = tmp_path / "missing"
    orig_path = collectors.Path
    orig_open = open

    def fake_path(arg):
        s = orig_path(arg).as_posix()
        mapping = {
            "/proc/sys/kernel/random/boot_id": boot_id_file,
            "/var/log/journal": missing,
            "/var/log/kern.log.1": kern_log,
            "/var/log/syslog.1": syslog_file,
            "/sys/fs/pstore": pstore_dir,
            "/sys/firmware/acpi/tables/BERT": missing,
            "/sys/firmware/efi/efivars": efi_dir,
            "/sys/class/power_supply": missing,
            "/sys/class/dmi/id": missing,
            "/var/lib/systemd/coredump": missing,
        }
        return mapping.get(s, orig_path(arg))

    def fake_open(path, *args, **kwargs):
        p_str = str(path).replace("\\", "/")
        if path == kern_log or p_str == kern_log.as_posix():
            raise PermissionError("denied")
        if p_str.endswith("/vanish"):
            raise OSError("vanished")
        return orig_open(path, *args, **kwargs)

    huge_boots = [{"index": i - 6000, "boot_id": f"{i:032x}"} for i in range(6000)]

    def fake_run(cmd, timeout=10.0):
        if cmd[:2] == ["journalctl", "--list-boots"]:
            return 0, json.dumps(huge_boots), ""
        if cmd[0] == "last":
            # Non-zero exit code must ignore stdout
            return 1, "shutdown system down  6.6\n", "last failed"
        return 1, "", "unavailable"

    with patch.object(collectors, "Path", side_effect=fake_path), \
         patch.object(collectors, "_run_cmd", side_effect=fake_run), \
         patch("builtins.open", side_effect=fake_open), \
         patch("shutil.which", return_value=None):
        ev = collectors._collect_linux_local()

    smap = {s["name"]: s for s in ev["sources"]}
    assert ev["os_clean_shutdown"] is None  # wtmp ignored when rc=1 and journal_prev_tail empty
    assert smap["wtmp_reboots"]["status"] == "unavailable"
    assert smap["pstore"]["status"] == "ok"
    assert "good" in smap["pstore"]["data"]
    assert "vanish" not in smap["pstore"]["data"]
    assert smap["journal_boots"]["truncated"] is True
    assert len(json.dumps(smap["journal_boots"]["data"]).encode("utf-8")) <= MAX_SOURCE_BYTES

    # Also confirm syslog_fallback continuation when volatile_journal stays True
    def fake_run_no_boots(cmd, timeout=10.0):
        if cmd[0] == "last":
            return 1, "shutdown system down  6.6\n", "last failed"
        return 1, "", "unavailable"

    with patch.object(collectors, "Path", side_effect=fake_path), \
         patch.object(collectors, "_run_cmd", side_effect=fake_run_no_boots), \
         patch("builtins.open", side_effect=fake_open), \
         patch("shutil.which", return_value=None):
        ev2 = collectors._collect_linux_local()

    smap2 = {s["name"]: s for s in ev2["sources"]}
    assert ev2["os_clean_shutdown"] is None
    assert smap2["syslog_fallback"]["status"] == "ok"
    assert "SYSLOG_OK" in smap2["syslog_fallback"]["data"]

    # Non-dict second-to-last entry in journal_boots must not raise AttributeError
    def fake_run_bad_boots(cmd, timeout=10.0):
        if cmd[:2] == ["journalctl", "--list-boots"]:
            return 0, json.dumps(["not-a-dict", {"boot_id": "cur"}]), ""
        return 1, "", "unavailable"

    with patch.object(collectors, "Path", side_effect=fake_path), \
         patch.object(collectors, "_run_cmd", side_effect=fake_run_bad_boots), \
         patch("shutil.which", return_value=None):
        ev3 = collectors._collect_linux_local()
    assert ev3["previous_boot_id"] is None

    # Directory-level OSError on pstore and efivars returns status="error"
    with patch.object(collectors, "Path", side_effect=fake_path), \
         patch.object(collectors, "_run_cmd", return_value=(1, "", "unavailable")), \
         patch.object(orig_path, "iterdir", side_effect=OSError("io error")), \
         patch.object(orig_path, "glob", side_effect=OSError("efi io error")), \
         patch("shutil.which", return_value=None):
        ev4 = collectors._collect_linux_local()
    smap4 = {s["name"]: s for s in ev4["sources"]}
    assert smap4["pstore"]["status"] == "error"
    assert smap4["efi_crash_vars"]["status"] == "error"


