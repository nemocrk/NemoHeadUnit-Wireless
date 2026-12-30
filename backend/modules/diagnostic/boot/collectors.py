"""Cross-platform boot & crash evidence collectors (Linux D-Bus/unprivileged + Windows Event Viewer)."""

import base64
import ctypes
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

MAX_SOURCE_BYTES = 262_144
MAX_BERT_BYTES = 65_536
MAX_PSTORE_FILES = 8
DBUS_BUS_NAME = "org.nemo.BootDiag"
DBUS_OBJECT_PATH = "/org/nemo/BootDiag"
DBUS_INTERFACE = "org.nemo.BootDiag"

_CLEAN_SHUTDOWN_RE = re.compile(
    r"Reached target.*(Shutdown|Power-Off|Reboot)|System is (powering down|rebooting)",
    re.IGNORECASE,
)
_WTMP_REBOOT_RE = re.compile(r"^reboot\s+system boot")
_WTMP_SHUTDOWN_RE = re.compile(r"^shutdown\s+system down")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _truncate_text(text: str, limit: int = MAX_SOURCE_BYTES) -> tuple[str, int, bool]:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return text, len(raw), False
    return raw[-limit:].decode("utf-8", errors="ignore"), len(raw), True


def _source(
    name: str,
    status: str,
    data=None,
    content_type: str = "text",
    note: str = "",
    truncated: bool = False,
    byte_size: int = 0,
) -> dict:
    return {
        "name": name,
        "status": status,
        "byte_size": byte_size,
        "truncated": truncated,
        "note": note,
        "content_type": content_type,
        "data": data,
    }


def _run_cmd(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=flags,
        )
        return res.returncode, res.stdout, res.stderr
    except FileNotFoundError:
        return 127, "", f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except PermissionError as exc:
        return 13, "", str(exc)
    except UnicodeDecodeError as exc:
        return 1, "", str(exc)
    except OSError as exc:
        return 1, "", str(exc)


def parse_acpi_bert_header(raw: bytes) -> dict:
    """Parse the 48-byte ACPI Boot Error Record Table (BERT) header."""
    if len(raw) < 48:
        return {"signature": "", "length": len(raw), "raw_data_length": 0, "region_address": 0}
    sig = raw[:4].decode("ascii", errors="ignore")
    length = struct.unpack_from("<I", raw, 4)[0]
    raw_len = struct.unpack_from("<I", raw, 36)[0]
    # ACPI 6.x BERT layout: 36-byte SDT header + uint32 BootErrorRegionLength (36) + uint64 BootErrorRegionAddress (40).
    region_addr = struct.unpack_from("<Q", raw, 40)[0]
    return {"signature": sig, "length": length, "raw_data_length": raw_len, "region_address": region_addr}


def _infer_wtmp_clean_shutdown(wtmp_text: str) -> Optional[bool]:
    """Scan `last -x` output newest-first for the transition preceding the current boot."""
    if not wtmp_text:
        return None
    seen_current_reboot = False
    for line in wtmp_text.splitlines():
        if _WTMP_REBOOT_RE.match(line):
            if not seen_current_reboot:
                seen_current_reboot = True
                continue
            return False
        if _WTMP_SHUTDOWN_RE.match(line):
            return True
    return None


def infer_linux_clean_shutdown(journal_tail: str, wtmp_text: str, volatile_journal: bool) -> Optional[bool]:
    """Infer whether the previous Linux boot ended cleanly from journal tail or wtmp output."""
    if journal_tail and _CLEAN_SHUTDOWN_RE.search(journal_tail):
        return True
    wtmp_clean = _infer_wtmp_clean_shutdown(wtmp_text)
    if wtmp_clean is not None:
        return wtmp_clean
    if volatile_journal:
        return None
    if journal_tail:
        return False
    return None


def parse_windows_events_xml(xml_text: str) -> list[dict]:
    """Parse XML output from Windows `wevtutil qe /f:xml` into normalized event dicts."""
    if not xml_text.strip():
        return []
    wrapped = xml_text.strip()
    if not wrapped.startswith("<Events"):
        wrapped = f"<Events>{wrapped}</Events>"
    try:
        root = ET.fromstring(wrapped)
    except ET.ParseError:
        return []

    def _local(tag: str) -> str:
        return tag.split("}", 1)[-1]

    events = []
    for ev_el in root:
        if _local(ev_el.tag) != "Event":
            continue
        eid = -1
        provider = ""
        time_str = ""
        data_map: dict[str, str] = {}
        msg_parts: list[str] = []
        for child in ev_el:
            ctag = _local(child.tag)
            if ctag == "System":
                for sc in child:
                    stag = _local(sc.tag)
                    if stag == "EventID" and sc.text:
                        try:
                            eid = int(sc.text.strip())
                        except ValueError:
                            pass
                    elif stag == "Provider":
                        provider = sc.attrib.get("Name", "")
                    elif stag == "TimeCreated":
                        time_str = sc.attrib.get("SystemTime", "")
            elif ctag == "EventData":
                for dc in child:
                    name = dc.attrib.get("Name", "")
                    val = (dc.text or "").strip()
                    if name:
                        data_map[name] = val
                    elif val:
                        msg_parts.append(val)
        events.append({
            "id": eid,
            "provider": provider,
            "time": time_str,
            "data": data_map,
            "message": " ".join(msg_parts) or " ".join(f"{k}={v}" for k, v in data_map.items()),
        })
    return events


def infer_windows_clean_shutdown(events: list[dict]) -> Optional[bool]:
    """Infer whether the previous Windows boot ended cleanly from newest-first System events."""
    if not events:
        return None
    seen_current_boot_start = False
    for ev in events:
        try:
            eid = int(ev.get("id", -1))
        except (TypeError, ValueError):
            continue
        provider = str(ev.get("provider", ""))
        if eid in (41, 6008) or (eid == 1001 and "WER" in provider):
            return False
        if eid in (1074, 6006):
            return True
        if eid == 6005:
            if not seen_current_boot_start:
                seen_current_boot_start = True
                continue
            break
    return None


def _call_linux_dbus_helper() -> Optional[dict]:
    try:
        import dbus
    except ImportError:
        return None
    try:
        if not os.environ.get("DBUS_SYSTEM_BUS_ADDRESS", "").strip():
            os.environ["DBUS_SYSTEM_BUS_ADDRESS"] = "unix:path=/run/dbus/system_bus_socket"
        bus = dbus.SystemBus()
        proxy = dbus.Interface(
            bus.get_object(DBUS_BUS_NAME, DBUS_OBJECT_PATH, introspect=False),
            DBUS_INTERFACE,
        )
        raw_json = proxy.CollectBootEvidence(timeout=5.0)
        parsed = json.loads(str(raw_json))
        if isinstance(parsed, dict):
            parsed["privileged_helper_used"] = True
            return parsed
    except Exception:
        return None
    return None


def _read_text_file(path: Path) -> tuple[str, str]:
    try:
        return "ok", path.read_text(encoding="utf-8", errors="replace").strip()
    except PermissionError:
        return "permission_denied", ""
    except FileNotFoundError:
        return "unavailable", ""
    except OSError as exc:
        return "error", str(exc)


def _read_power_linux() -> dict:
    root = Path("/sys/class/power_supply")
    info = {"has_battery": False, "capacity": None, "status": "No Battery", "ac_online": None}
    if not root.is_dir():
        return info
    mains = []
    bats = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        _, dtype = _read_text_file(entry / "type")
        if dtype == "Mains":
            _, val = _read_text_file(entry / "online")
            mains.append((entry.name, int(val) if val.isdigit() else None))
        elif dtype == "Battery":
            _, pres = _read_text_file(entry / "present")
            if pres in ("", "1"):
                bats.append(entry)
    if mains:
        # Intentionally deprioritize ADP1 (matches command_bar.py): HP Omni 10 ACPI ADP1 stays stuck online when AVBL=0.
        mains.sort(key=lambda item: (item[0] == "ADP1", item[0]))
        if mains[0][1] in (0, 1):
            info["ac_online"] = mains[0][1] == 1
    if bats:
        bat = bats[0]
        info["has_battery"] = True
        _, cap = _read_text_file(bat / "capacity")
        if cap.isdigit():
            info["capacity"] = int(cap)
        _, st = _read_text_file(bat / "status")
        if st:
            info["status"] = st
    return info


def _collect_linux_local() -> dict:
    sources: list[dict] = []
    st, boot_id = _read_text_file(Path("/proc/sys/kernel/random/boot_id"))
    boot_id = boot_id if st == "ok" and boot_id else "unknown"
    sources.append(_source("boot_id", st, boot_id, byte_size=len(boot_id)))

    volatile_journal = not Path("/var/log/journal").exists()
    prev_boot_id = None
    rc, jboots_out, jboots_err = _run_cmd(["journalctl", "--list-boots", "--output=json", "--no-pager"])
    if rc == 0 and jboots_out.strip():
        try:
            boots_list = json.loads(jboots_out)
            if isinstance(boots_list, list):
                if len(boots_list) >= 2 and isinstance(boots_list[-2], dict):
                    prev_boot_id = boots_list[-2].get("boot_id")
                    volatile_journal = False
                compact_sz = len(json.dumps(boots_list).encode("utf-8"))
                jboots_trunc = False
                if compact_sz > MAX_SOURCE_BYTES:
                    jboots_trunc = True
                    kept: list = []
                    budget = MAX_SOURCE_BYTES - 2
                    for entry in reversed(boots_list):
                        item_len = len(json.dumps(entry).encode("utf-8"))
                        sep = 2 if kept else 0
                        if item_len + sep > budget:
                            break
                        kept.append(entry)
                        budget -= item_len + sep
                    kept.reverse()
                    if kept and len(json.dumps(kept).encode("utf-8")) > MAX_SOURCE_BYTES:
                        kept.pop(0)
                    boots_list = kept
                sources.append(
                    _source(
                        "journal_boots",
                        "ok",
                        boots_list,
                        content_type="json",
                        truncated=jboots_trunc,
                        byte_size=compact_sz,
                    )
                )
            else:
                txt, sz, trunc = _truncate_text(jboots_out)
                sources.append(_source("journal_boots", "ok", txt, truncated=trunc, byte_size=sz))
        except json.JSONDecodeError:
            txt, sz, trunc = _truncate_text(jboots_out)
            sources.append(_source("journal_boots", "ok", txt, truncated=trunc, byte_size=sz))
    else:
        note = "Persistent journald not enabled" if volatile_journal else jboots_err.strip()
        sources.append(_source("journal_boots", "unavailable", None, note=note))

    rc, wtmp_out, wtmp_err = _run_cmd(["last", "-x", "-n", "6", "shutdown", "reboot"])
    wtmp_text = ""
    if rc == 0:
        wtmp_text, sz, trunc = _truncate_text(wtmp_out)
        sources.append(_source("wtmp_reboots", "ok", wtmp_text, truncated=trunc, byte_size=sz))
    else:
        sources.append(_source("wtmp_reboots", "unavailable", None, note=wtmp_err.strip()))

    journal_prev_tail = ""
    if not volatile_journal:
        for sname, args in (
            ("journal_prev_errors", ["journalctl", "-b", "-1", "-p", "0..4", "--no-pager", "-n", "1000"]),
            ("journal_prev_tail", ["journalctl", "-b", "-1", "--no-pager", "-n", "200"]),
        ):
            rc, out, err = _run_cmd(args)
            if rc == 0:
                txt, sz, trunc = _truncate_text(out)
                sources.append(_source(sname, "ok", txt, truncated=trunc, byte_size=sz))
                if sname == "journal_prev_tail":
                    journal_prev_tail = txt
            else:
                status = "permission_denied" if "denied" in err.lower() or "permission" in err.lower() else "unavailable"
                sources.append(_source(sname, status, None, note=err.strip()))
    else:
        fallback_err: Optional[dict] = None
        for fallback in (Path("/var/log/kern.log.1"), Path("/var/log/syslog.1")):
            if not fallback.exists():
                continue
            try:
                with open(fallback, "rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    truncated = size > MAX_SOURCE_BYTES
                    fh.seek(max(0, size - MAX_SOURCE_BYTES))
                    raw = fh.read(MAX_SOURCE_BYTES)
                txt = raw.decode("utf-8", errors="replace").strip()
                sources.append(_source("syslog_fallback", "ok", txt, truncated=truncated, note=str(fallback), byte_size=size))
                fallback_err = None
                break
            except PermissionError:
                fallback_err = _source("syslog_fallback", "permission_denied", None, note=str(fallback))
                continue
            except OSError as exc:
                fallback_err = _source("syslog_fallback", "error", None, note=f"{fallback}: {exc}")
                continue
        if fallback_err is not None:
            sources.append(fallback_err)

    rc, kout, kerr = _run_cmd(["journalctl", "-b", "0", "-k", "-p", "0..4", "--no-pager", "-n", "500"])
    if rc != 0:
        rc, kout, kerr = _run_cmd(["dmesg", "--level=emerg,alert,crit,err,warn"])
    if rc == 0:
        txt, sz, trunc = _truncate_text(kout)
        sources.append(_source("kernel_curr_errors", "ok", txt, truncated=trunc, byte_size=sz))
    else:
        status = "permission_denied" if "permitted" in kerr.lower() or "denied" in kerr.lower() else "unavailable"
        sources.append(_source("kernel_curr_errors", status, None, note=kerr.strip()))

    # pstore
    pstore_dir = Path("/sys/fs/pstore")
    if pstore_dir.is_dir():
        try:
            raw_entries = []
            for p in pstore_dir.iterdir():
                try:
                    if p.is_file():
                        raw_entries.append((p.stat().st_mtime, p))
                except OSError:
                    continue
            raw_entries.sort(key=lambda item: item[0], reverse=True)
            entries = [p for _, p in raw_entries[:MAX_PSTORE_FILES]]
            payload: Optional[dict[str, str]] = {}
            total_sz = 0
            pstore_truncated = False
            for entry in entries:
                remaining = MAX_SOURCE_BYTES - total_sz
                if remaining <= 0:
                    pstore_truncated = True
                    break
                try:
                    with open(entry, "rb") as fh:
                        raw = fh.read(remaining + 1)
                except PermissionError:
                    sources.append(_source("pstore", "permission_denied", None, note=f"Cannot read {entry.name}"))
                    payload = None
                    break
                except OSError:
                    continue
                if len(raw) > remaining:
                    raw = raw[:remaining]
                    pstore_truncated = True
                assert payload is not None
                payload[entry.name] = raw.decode("utf-8", errors="replace")
                total_sz += len(raw)
                if pstore_truncated:
                    break
            if payload is not None:
                sources.append(
                    _source(
                        "pstore",
                        "ok",
                        payload,
                        content_type="json",
                        truncated=pstore_truncated,
                        byte_size=total_sz,
                    )
                )
        except PermissionError:
            sources.append(_source("pstore", "permission_denied", None, note="Requires root to list /sys/fs/pstore"))
        except OSError as exc:
            sources.append(_source("pstore", "error", None, note=str(exc)))
    else:
        sources.append(_source("pstore", "unavailable", None, note="/sys/fs/pstore absent"))

    # ACPI BERT
    bert_path = Path("/sys/firmware/acpi/tables/BERT")
    if bert_path.exists():
        try:
            with open(bert_path, "rb") as fh:
                raw = fh.read(MAX_BERT_BYTES + 1)
            bert_truncated = len(raw) > MAX_BERT_BYTES
            if bert_truncated:
                raw = raw[:MAX_BERT_BYTES]
            header = parse_acpi_bert_header(raw)
            header["raw_b64"] = base64.b64encode(raw).decode("ascii")
            sources.append(
                _source(
                    "acpi_bert",
                    "ok",
                    header,
                    content_type="json",
                    truncated=bert_truncated,
                    byte_size=len(raw),
                )
            )
        except PermissionError:
            sources.append(_source("acpi_bert", "permission_denied", None, note="Requires root to read ACPI BERT"))
        except OSError as exc:
            sources.append(_source("acpi_bert", "error", None, note=str(exc)))
    else:
        sources.append(_source("acpi_bert", "unavailable", None, note="BERT table absent"))

    # EFI crash vars
    efi_dir = Path("/sys/firmware/efi/efivars")
    if efi_dir.is_dir():
        try:
            hits = []
            for p in sorted(efi_dir.glob("dump-type*")):
                try:
                    hits.append({"name": p.name, "size": p.stat().st_size})
                except OSError:
                    continue
            sources.append(_source("efi_crash_vars", "ok", hits, content_type="json", byte_size=len(json.dumps(hits))))
        except PermissionError:
            sources.append(_source("efi_crash_vars", "permission_denied", None, note="Cannot read efivars"))
        except OSError as exc:
            sources.append(_source("efi_crash_vars", "error", None, note=str(exc)))
    else:
        sources.append(_source("efi_crash_vars", "unavailable", None, note="efivars absent"))

    # DMI / BIOS
    dmi_bios = {}
    for key in ("sys_vendor", "product_name", "bios_version", "bios_date", "board_name"):
        dst, dval = _read_text_file(Path("/sys/class/dmi/id") / key)
        if dst == "ok" and dval:
            dmi_bios[key] = dval
    sources.append(_source("dmi_bios", "ok" if dmi_bios else "unavailable", dmi_bios, content_type="json", byte_size=len(json.dumps(dmi_bios))))

    # Coredumps metadata only
    if shutil.which("coredumpctl"):
        rc, cout, cerr = _run_cmd(["coredumpctl", "list", "--since", "-24h", "--no-pager"])
        if rc == 0:
            txt, sz, trunc = _truncate_text(cout)
            sources.append(_source("coredumps_meta", "ok", txt, truncated=trunc, byte_size=sz))
        else:
            sources.append(_source("coredumps_meta", "unavailable", None, note=cerr.strip()))
    else:
        cd_dir = Path("/var/lib/systemd/coredump")
        if cd_dir.is_dir():
            try:
                names = [p.name for p in sorted(cd_dir.iterdir())[:20]]
                body = "\n".join(names)
                sources.append(_source("coredumps_meta", "ok", body, byte_size=len(body)))
            except PermissionError:
                sources.append(_source("coredumps_meta", "permission_denied", None, note="Cannot list coredumps"))
        else:
            sources.append(_source("coredumps_meta", "unavailable", None, note="coredumpctl unavailable"))

    pwr = _read_power_linux()
    sources.append(_source("power_supply", "ok", pwr, content_type="json", byte_size=len(json.dumps(pwr))))

    return {
        "platform": "linux",
        "boot_id": boot_id,
        "previous_boot_id": prev_boot_id,
        "collected_at": _now_iso(),
        "privileged_helper_used": False,
        "os_clean_shutdown": infer_linux_clean_shutdown(journal_prev_tail, wtmp_text, volatile_journal),
        "dmi_bios": dmi_bios,
        "power_snapshot": pwr,
        "sources": sources,
    }


def _read_power_windows() -> dict:
    info = {"has_battery": False, "capacity": None, "status": "No Battery", "ac_online": None}
    if sys.platform != "win32":
        return info

    class _SYSTEM_POWER_STATUS(ctypes.Structure):
        _fields_ = [
            ("ACLineStatus", ctypes.c_ubyte),
            ("BatteryFlag", ctypes.c_ubyte),
            ("BatteryLifePercent", ctypes.c_ubyte),
            ("SystemStatusFlag", ctypes.c_ubyte),
            ("BatteryLifeTime", ctypes.c_ulong),
            ("BatteryFullLifeTime", ctypes.c_ulong),
        ]

    sps = _SYSTEM_POWER_STATUS()
    if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(sps)):
        if sps.ACLineStatus in (0, 1):
            info["ac_online"] = sps.ACLineStatus == 1
        if sps.BatteryFlag != 255 and not (sps.BatteryFlag & 128):
            info["has_battery"] = True
        if sps.BatteryLifePercent <= 100:
            info["capacity"] = int(sps.BatteryLifePercent)
        info["status"] = "Charging" if (sps.BatteryFlag & 8) else ("AC" if info["ac_online"] else "Discharging")
    return info


def _collect_windows_local() -> dict:
    sources: list[dict] = []
    boot_id = "unknown"
    dmi_bios: dict = {}

    ps_cmd = (
        "$os=Get-CimInstance Win32_OperatingSystem;"
        "$b=Get-CimInstance Win32_BIOS;"
        "$cs=Get-CimInstance Win32_ComputerSystem;"
        "@{boot_id=$os.LastBootUpTime.ToUniversalTime().ToString('o');"
        "sys_vendor=$cs.Manufacturer;product_name=$cs.Model;"
        "bios_version=$b.SMBIOSBIOSVersion;bios_date=$b.ReleaseDate.ToString('yyyy-MM-dd')}|ConvertTo-Json"
    )
    rc, pout, perr = _run_cmd(["powershell", "-NoProfile", "-Command", ps_cmd])
    if rc == 0 and pout.strip():
        try:
            meta = json.loads(pout)
            boot_id = str(meta.get("boot_id") or "unknown")
            dmi_bios = {k: v for k, v in meta.items() if k != "boot_id" and v}
            sources.append(_source("win_os_bios", "ok", meta, content_type="json", byte_size=len(pout)))
        except json.JSONDecodeError:
            sources.append(_source("win_os_bios", "error", None, note="Invalid JSON from PowerShell"))
    else:
        sources.append(_source("win_os_bios", "unavailable", None, note=perr.strip()))

    sys_query = (
        "*[System[(EventID=41 or EventID=6008 or EventID=1001 or EventID=1074 "
        "or EventID=6005 or EventID=6006 or EventID=18 or EventID=19 or EventID=46 "
        "or EventID=47 or EventID=86 or EventID=125 or EventID=161 or EventID=105 or EventID=524)]]"
    )
    rc, xout, xerr = _run_cmd(["wevtutil", "qe", "System", "/rd:true", "/c:200", "/f:xml", f"/q:{sys_query}"])
    win_sys_events: list[dict] = []
    if rc == 0:
        win_sys_events = parse_windows_events_xml(xout)
        sources.append(_source("win_system_events", "ok", win_sys_events, content_type="json", byte_size=len(xout)))
    else:
        st = "permission_denied" if "access is denied" in xerr.lower() else "unavailable"
        sources.append(_source("win_system_events", st, None, note=xerr.strip()))

    app_query = "*[System[(EventID=1000 or EventID=1001 or EventID=1002)]]"
    rc, aout, aerr = _run_cmd(["wevtutil", "qe", "Application", "/rd:true", "/c:100", "/f:xml", f"/q:{app_query}"])
    if rc == 0:
        parsed_app = parse_windows_events_xml(aout)
        filtered = [e for e in parsed_app if re.search(r"python|nemo", str(e.get("message", "")), re.IGNORECASE)]
        sources.append(_source("win_app_events", "ok", filtered, content_type="json", byte_size=len(aout)))
    else:
        st = "permission_denied" if "access is denied" in aerr.lower() else "unavailable"
        sources.append(_source("win_app_events", st, None, note=aerr.strip()))

    sys_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    dumps = []
    for candidate in (sys_root / "MEMORY.DMP",):
        if candidate.exists():
            try:
                stat = candidate.stat()
                dumps.append({"name": candidate.name, "size": stat.st_size, "mtime": stat.st_mtime})
            except PermissionError:
                dumps.append({"name": candidate.name, "status": "permission_denied"})
    minidump_dir = sys_root / "Minidump"
    if minidump_dir.is_dir():
        try:
            for p in sorted(minidump_dir.glob("*.dmp"))[:10]:
                stat = p.stat()
                dumps.append({"name": p.name, "size": stat.st_size, "mtime": stat.st_mtime})
        except PermissionError:
            sources.append(_source("win_minidumps_meta", "permission_denied", None, note="Cannot list Minidump"))
    if not any(s["name"] == "win_minidumps_meta" for s in sources):
        sources.append(_source("win_minidumps_meta", "ok", dumps, content_type="json", byte_size=len(json.dumps(dumps))))

    pwr = _read_power_windows()
    sources.append(_source("power_supply", "ok", pwr, content_type="json", byte_size=len(json.dumps(pwr))))

    return {
        "platform": "win32",
        "boot_id": boot_id,
        "previous_boot_id": None,
        "collected_at": _now_iso(),
        "privileged_helper_used": False,
        "os_clean_shutdown": infer_windows_clean_shutdown(win_sys_events),
        "dmi_bios": dmi_bios,
        "power_snapshot": pwr,
        "sources": sources,
    }


def collect_evidence(use_privileged_helper: bool = True) -> dict:
    """Collect OS boot, crash, and firmware evidence for the current platform."""
    if sys.platform == "win32":
        return _collect_windows_local()
    if use_privileged_helper:
        helper_result = _call_linux_dbus_helper()
        if helper_result is not None:
            return helper_result
    return _collect_linux_local()
