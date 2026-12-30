import ast
import importlib.util
import json
import struct
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(sys.platform == "win32", reason="Linux-only D-Bus service"),
]

SVC_PATH = (
    Path(__file__).resolve().parents[3]
    / "services"
    / "linux"
    / "boot_diag_service"
    / "boot_diag_service.py"
)


def _load_service_module():
    spec = importlib.util.spec_from_file_location("boot_diag_service", SVC_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_service_collect_is_zero_arg_capped_json():
    mod = _load_service_module()
    assert mod.BUS_NAME == "org.nemo.BootDiag"
    assert mod.OBJECT_PATH == "/org/nemo/BootDiag"
    assert mod.INTERFACE == "org.nemo.BootDiag"
    assert mod.POLKIT_ACTION == "org.nemo.bootdiag.collect"
    assert mod.MAX_SOURCE_BYTES == 262_144
    assert mod.MAX_TOTAL_BYTES == 2 * 1024 * 1024

    raw = mod.collect_boot_evidence_json()
    parsed = json.loads(raw)
    assert parsed["platform"] == "linux"
    assert parsed["privileged_helper_used"] is True
    assert len(raw.encode("utf-8")) <= mod.MAX_TOTAL_BYTES


def test_service_is_strictly_self_contained():
    tree = ast.parse(SVC_PATH.read_text(encoding="utf-8"))
    top_level_imports = set()
    all_imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                all_imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            all_imports.add(node.module.split(".")[0])
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level_imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_imports.add(node.module.split(".")[0])

    assert "backend" not in all_imports
    assert "dbus" not in top_level_imports
    assert "gi" not in top_level_imports


def test_run_cmd_bounds_output_handles_encoding_and_timeout():
    mod = _load_service_module()
    real_popen = mod.subprocess.Popen
    popen_kwargs = {}

    def spy_popen(*args, **kwargs):
        popen_kwargs.update(kwargs)
        return real_popen(*args, **kwargs)

    # 1. Invalid UTF-8 bytes replaced cleanly + stdout tail-capped + stderr 16 KB capped + stdin=DEVNULL
    script = (
        "import sys; "
        "sys.stdout.buffer.write(b'HEAD_' + b'A' * 300000 + b'\\xffTAIL_OK'); "
        "sys.stderr.buffer.write(b'ERR_HEAD_' + b'E' * 32768 + b'ERR_TAIL'); "
        "sys.exit(0)"
    )
    with patch.object(mod.subprocess, "Popen", side_effect=spy_popen):
        rc, out, err = mod._run_cmd([sys.executable, "-c", script], timeout=5.0)

    assert rc == 0
    assert popen_kwargs["stdin"] == mod.subprocess.DEVNULL
    assert "TAIL_OK" in out
    assert "HEAD_" not in out
    assert "\ufffd" in out
    assert len(out.encode("utf-8")) <= mod.MAX_SOURCE_BYTES + 128
    assert err.startswith("ERR_HEAD_")
    assert "ERR_TAIL" not in err
    assert len(err.encode("utf-8")) <= 16_384

    # 2. Timeout terminates subprocess cleanly and returns 124
    rc_to, out_to, err_to = mod._run_cmd([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.1)
    assert rc_to == 124
    assert out_to == ""
    assert "timeout" in err_to


def test_read_power_deprioritizes_adp1(tmp_path):
    mod = _load_service_module()
    ps = tmp_path / "power_supply"
    adp1 = ps / "ADP1"
    ac0 = ps / "AC0"
    bat0 = ps / "BAT0"
    adp1.mkdir(parents=True)
    ac0.mkdir(parents=True)
    bat0.mkdir(parents=True)

    (adp1 / "type").write_text("Mains\n", encoding="utf-8")
    (adp1 / "online").write_text("1\n", encoding="utf-8")
    (ac0 / "type").write_text("Mains\n", encoding="utf-8")
    (ac0 / "online").write_text("0\n", encoding="utf-8")
    (bat0 / "type").write_text("Battery\n", encoding="utf-8")
    (bat0 / "present").write_text("1\n", encoding="utf-8")
    (bat0 / "capacity").write_text("72\n", encoding="utf-8")
    (bat0 / "status").write_text("Discharging\n", encoding="utf-8")

    orig_path = mod.Path
    with patch.object(mod, "Path", side_effect=lambda p: ps if str(p) == "/sys/class/power_supply" else orig_path(p)):
        info = mod._read_power()

    assert info["ac_online"] is False
    assert info["has_battery"] is True
    assert info["capacity"] == 72
    assert info["status"] == "Discharging"


def test_bounded_pstore_bert_syslog_and_wtmp_rc_gate(tmp_path):
    mod = _load_service_module()

    boot_id_file = tmp_path / "boot_id"
    boot_id_file.write_text("B" * (mod.MAX_SOURCE_BYTES + 100) + "\n", encoding="utf-8")

    pstore_dir = tmp_path / "pstore"
    pstore_dir.mkdir()
    (pstore_dir / "subdir").mkdir()
    half_plus = (mod.MAX_SOURCE_BYTES // 2) + 1024
    for i in range(3):
        (pstore_dir / f"dmesg-ramoops-{i:02d}").write_bytes(f"{i}".encode("ascii") * half_plus)

    bert_file = tmp_path / "BERT"
    bert_hdr = b"BERT" + struct.pack("<I", 48) + b"\x01" * 28 + struct.pack("<I", 64) + struct.pack("<Q", 0xABCD0000)
    bert_file.write_bytes(bert_hdr + (b"\xAA" * (mod.MAX_BERT_BYTES + 500)))

    syslog_file = tmp_path / "syslog.1"
    syslog_file.write_bytes((b"OLD_LINE\n" * 100) + (b"X" * (mod.MAX_SOURCE_BYTES + 1000)) + b"TAIL_END_MARKER\n")

    missing = tmp_path / "missing"
    orig_path = mod.Path

    def fake_path(arg):
        s = str(arg)
        mapping = {
            "/proc/sys/kernel/random/boot_id": boot_id_file,
            "/var/log/journal": missing,
            "/var/log/kern.log.1": missing,
            "/var/log/syslog.1": syslog_file,
            "/sys/fs/pstore": pstore_dir,
            "/sys/firmware/acpi/tables/BERT": bert_file,
            "/sys/firmware/efi/efivars": missing,
            "/sys/class/power_supply": missing,
            "/sys/class/dmi/id": missing,
        }
        return mapping.get(s, orig_path(arg))

    huge_non_json_boots = "Z" * (mod.MAX_SOURCE_BYTES + 500)

    def fake_run_cmd(cmd, timeout=10.0, **_kwargs):
        if cmd[:2] == ["journalctl", "--list-boots"]:
            return 0, huge_non_json_boots, ""
        if cmd[:2] == ["last", "-x"]:
            # Non-zero exit code with misleading stdout must NOT mark clean shutdown
            return 1, "shutdown system down  6.6\n", "last failed"
        return 1, "", "unavailable"

    with patch.object(mod, "Path", side_effect=fake_path), \
         patch.object(mod, "_run_cmd", side_effect=fake_run_cmd), \
         patch.object(mod.shutil, "which", return_value=None):
        ev = mod.collect_boot_evidence()

    smap = {s["name"]: s for s in ev["sources"]}
    assert ev["os_clean_shutdown"] is None
    assert smap["boot_id"]["truncated"] is True
    assert len(ev["boot_id"].encode("utf-8")) == mod.MAX_SOURCE_BYTES

    assert smap["journal_boots"]["truncated"] is True
    assert len(smap["journal_boots"]["data"].encode("utf-8")) == mod.MAX_SOURCE_BYTES

    assert smap["wtmp_reboots"]["status"] == "unavailable"

    assert smap["pstore"]["truncated"] is True
    assert smap["pstore"]["byte_size"] == mod.MAX_SOURCE_BYTES
    assert "subdir" not in smap["pstore"]["data"]
    assert len(smap["pstore"]["data"]) == 2

    assert smap["acpi_bert"]["truncated"] is True
    assert smap["acpi_bert"]["byte_size"] == mod.MAX_BERT_BYTES
    assert smap["acpi_bert"]["data"]["signature"] == "BERT"
    assert smap["acpi_bert"]["data"]["region_address"] == 0xABCD0000

    assert smap["syslog_fallback"]["truncated"] is True
    assert smap["syslog_fallback"]["byte_size"] == syslog_file.stat().st_size
    assert "TAIL_END_MARKER" in smap["syslog_fallback"]["data"]
    assert "OLD_LINE" not in smap["syslog_fallback"]["data"]


def test_wtmp_and_json_boots_truncation():
    mod = _load_service_module()
    huge_wtmp = ("old line\n" * 40000) + "shutdown system down  6.6\n"
    huge_boots = [{"index": i - 10000, "boot_id": f"{i:032x}"} for i in range(10000)]
    huge_boots_json = json.dumps(huge_boots)
    assert len(huge_boots_json.encode("utf-8")) > mod.MAX_SOURCE_BYTES

    def fake_run_cmd(cmd, timeout=10.0, **_kwargs):
        if cmd[:2] == ["journalctl", "--list-boots"]:
            return 0, huge_boots_json, ""
        if cmd[:2] == ["last", "-x"]:
            return 0, huge_wtmp, ""
        return 1, "", "unavailable"

    with patch.object(mod, "_run_cmd", side_effect=fake_run_cmd), \
         patch.object(mod.shutil, "which", return_value=None):
        ev = mod.collect_boot_evidence()

    smap = {s["name"]: s for s in ev["sources"]}
    assert ev["os_clean_shutdown"] is True
    assert ev["previous_boot_id"] == f"{9998:032x}"
    assert smap["journal_boots"]["truncated"] is True
    assert len(json.dumps(smap["journal_boots"]["data"]).encode("utf-8")) <= mod.MAX_SOURCE_BYTES
    assert smap["wtmp_reboots"]["truncated"] is True
    assert len(smap["wtmp_reboots"]["data"].encode("utf-8")) <= mod.MAX_SOURCE_BYTES


def test_total_payload_cap_enforced():
    mod = _load_service_module()
    fake_bundle = {
        "platform": "linux",
        "boot_id": "b1",
        "previous_boot_id": None,
        "collected_at": "2026-12-30T00:00:00Z",
        "privileged_helper_used": True,
        "os_clean_shutdown": None,
        "dmi_bios": {},
        "power_snapshot": {},
        "sources": [
            {
                "name": f"src_{i}",
                "status": "ok",
                "byte_size": 500_000,
                "truncated": False,
                "note": "",
                "content_type": "text",
                "data": "A" * 500_000,
            }
            for i in range(6)
        ],
    }
    with patch.object(mod, "collect_boot_evidence", return_value=fake_bundle):
        raw = mod.collect_boot_evidence_json()
    assert len(raw.encode("utf-8")) <= mod.MAX_TOTAL_BYTES
    parsed = json.loads(raw)
    assert any(s["truncated"] for s in parsed["sources"])


def test_dbus_service_rejects_missing_or_unauthorized_sender():
    import dbus
    import dbus.service
    from gi.repository import GLib

    mod = _load_service_module()
    captured = {}

    class DummyBase:
        def __init__(self, *args, **kwargs):
            captured["instance"] = self

    fake_polkit = MagicMock()
    fake_polkit.CheckAuthorization.return_value = (False, False, {})
    fake_bus = MagicMock()
    fake_loop = MagicMock()

    def run_and_capture():
        return None

    fake_loop.run.side_effect = run_and_capture

    with patch.object(dbus, "SystemBus", return_value=fake_bus), \
         patch.object(dbus, "Interface", return_value=fake_polkit), \
         patch.object(dbus.service, "BusName", return_value=MagicMock()), \
         patch.object(dbus.service, "Object", DummyBase), \
         patch.object(GLib, "MainLoop", return_value=fake_loop), \
         patch.object(mod.signal, "signal"):
        mod.main()

        svc = captured["instance"]

        # Missing sender must fail closed without invoking Polkit or collecting evidence
        with patch.object(mod, "collect_boot_evidence_json") as mock_collect:
            with pytest.raises(dbus.exceptions.DBusException):
                svc.CollectBootEvidence(sender=None)
            with pytest.raises(dbus.exceptions.DBusException):
                svc.CollectBootEvidence(sender="")
            fake_polkit.CheckAuthorization.assert_not_called()
            mock_collect.assert_not_called()

        # Unauthorized sender must raise AccessDenied
        with patch.object(mod, "collect_boot_evidence_json") as mock_collect:
            with pytest.raises(dbus.exceptions.DBusException):
                svc.CollectBootEvidence(sender=":1.99")
            fake_polkit.CheckAuthorization.assert_called_once()
            mock_collect.assert_not_called()

        # Authorized sender succeeds
        fake_polkit.CheckAuthorization.return_value = (True, False, {})
        with patch.object(mod, "collect_boot_evidence_json", return_value='{"platform":"linux"}') as mock_collect:
            assert svc.CollectBootEvidence(sender=":1.99") == '{"platform":"linux"}'
            mock_collect.assert_called_once()


def test_real_run_cmd_journal_boots_large_json_not_sliced_and_tail_recovery(tmp_path):
    mod = _load_service_module()
    missing = tmp_path / "missing"
    orig_path = mod.Path
    orig_run_cmd = mod._run_cmd

    # Spawn a real python subprocess outputting > 262,208 bytes of JSON boot entries
    py_json_script = (
        "import json; "
        "boots = [{'index': i - 6000, 'boot_id': f'{i:032x}'} for i in range(6000)]; "
        "out = json.dumps(boots); "
        "assert len(out.encode()) > 262208; "
        "print(out)"
    )

    def real_json_for_boots(cmd, timeout=10.0, max_stdout_bytes=mod._STDOUT_BUF_CAP):
        if cmd[:2] == ["journalctl", "--list-boots"]:
            return orig_run_cmd([sys.executable, "-c", py_json_script], timeout=timeout, max_stdout_bytes=max_stdout_bytes)
        return 1, "", "unavailable"

    def fake_path(arg):
        s = str(arg)
        if s in ("/proc/sys/kernel/random/boot_id", "/var/log/journal", "/var/log/kern.log.1",
                 "/var/log/syslog.1", "/sys/fs/pstore", "/sys/firmware/acpi/tables/BERT",
                 "/sys/firmware/efi/efivars", "/sys/class/power_supply", "/sys/class/dmi/id"):
            return missing
        return orig_path(arg)

    with patch.object(mod, "Path", side_effect=fake_path), \
         patch.object(mod, "_run_cmd", side_effect=real_json_for_boots), \
         patch.object(mod.shutil, "which", return_value=None):
        ev = mod.collect_boot_evidence()

    smap = {s["name"]: s for s in ev["sources"]}
    assert ev["previous_boot_id"] == f"{5998:032x}"
    assert smap["journal_boots"]["status"] == "ok"
    assert smap["journal_boots"]["content_type"] == "json"
    assert smap["journal_boots"]["truncated"] is True
    assert isinstance(smap["journal_boots"]["data"], list)
    assert smap["journal_boots"]["data"][-1]["boot_id"] == f"{5999:032x}"
    assert len(json.dumps(smap["journal_boots"]["data"]).encode("utf-8")) <= mod.MAX_SOURCE_BYTES

    # Verify tail recovery when raw JSON exceeds even MAX_TOTAL_BYTES and leading '[' is sliced off
    sliced = json.dumps([{"index": i, "boot_id": f"{i:032x}"} for i in range(20)])[15:]
    recovered = mod._recover_json_objects_tail(sliced)
    assert len(recovered) >= 18
    assert recovered[-2]["boot_id"] == f"{18:032x}"
    assert mod._recover_json_objects_tail("Z" * 1000) == []


def test_wtmp_unclean_behind_old_shutdown_and_syslog_symlink_continue(tmp_path):
    mod = _load_service_module()
    assert mod._infer_wtmp_clean_shutdown(
        "reboot   system boot  6.6  Wed Dec 30 12:00\n"
        "reboot   system boot  6.6  Wed Dec 30 11:00\n"
        "shutdown system down  6.6  Wed Dec 30 10:00\n"
    ) is False

    real_target = tmp_path / "secret.log"
    real_target.write_text("SECRET_TARGET\n", encoding="utf-8")
    kern_link = tmp_path / "kern.log.1"
    kern_link.symlink_to(real_target)
    syslog_file = tmp_path / "syslog.1"
    syslog_file.write_text("SYSLOG_SAFE\n", encoding="utf-8")
    missing = tmp_path / "missing"
    orig_path = mod.Path

    def fake_path(arg):
        s = str(arg)
        mapping = {
            "/proc/sys/kernel/random/boot_id": missing,
            "/var/log/journal": missing,
            "/var/log/kern.log.1": kern_link,
            "/var/log/syslog.1": syslog_file,
            "/sys/fs/pstore": missing,
            "/sys/firmware/acpi/tables/BERT": missing,
            "/sys/firmware/efi/efivars": missing,
            "/sys/class/power_supply": missing,
            "/sys/class/dmi/id": missing,
        }
        return mapping.get(s, orig_path(arg))

    def fake_run_cmd(cmd, timeout=10.0, **_kwargs):
        if cmd[:2] == ["last", "-x"]:
            return 0, "reboot   system boot  6.6\nreboot   system boot  6.6\nshutdown system down  6.6\n", ""
        return 1, "", "unavailable"

    with patch.object(mod, "Path", side_effect=fake_path), \
         patch.object(mod, "_run_cmd", side_effect=fake_run_cmd), \
         patch.object(mod.shutil, "which", return_value=None):
        ev = mod.collect_boot_evidence()

    smap = {s["name"]: s for s in ev["sources"]}
    assert ev["os_clean_shutdown"] is False
    assert smap["syslog_fallback"]["status"] == "ok"
    assert "SYSLOG_SAFE" in smap["syslog_fallback"]["data"]
    assert "SECRET_TARGET" not in smap["syslog_fallback"]["data"]


def test_dbus_exports_object_before_bus_name_and_selector_failure_cleans_proc():
    import dbus
    import dbus.service
    from gi.repository import GLib

    mod = _load_service_module()
    order = []

    class DummyBase:
        def __init__(self, *args, **kwargs):
            order.append("object")

    def fake_bus_name(*args, **kwargs):
        order.append("bus_name")
        return MagicMock()

    with patch.object(dbus, "SystemBus", return_value=MagicMock()), \
         patch.object(dbus.service, "BusName", side_effect=fake_bus_name), \
         patch.object(dbus.service, "Object", DummyBase), \
         patch.object(GLib, "MainLoop", return_value=MagicMock()), \
         patch.object(mod.signal, "signal"):
        mod.main()

    assert order == ["object", "bus_name"]

    with patch.object(mod.selectors, "DefaultSelector", side_effect=OSError("emfile")), \
         patch.object(mod, "_terminate_proc") as mock_term:
        rc, _out, err = mod._run_cmd([sys.executable, "-c", "import time; time.sleep(5)"], timeout=2.0)
    assert rc == 1
    assert "emfile" in err
    mock_term.assert_called_once()
