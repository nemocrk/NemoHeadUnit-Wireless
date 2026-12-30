#!/usr/bin/env python3
"""
boot_diag_service.py — Read-only D-Bus system service for privileged boot/firmware diagnostics.

Self-contained (stdlib + lazy dbus-python/GLib only; zero imports from writable user dirs).
Exposes org.nemo.BootDiag / /org/nemo/BootDiag / CollectBootEvidence() -> s.
"""

import base64
import json
import logging
import os
import re
import selectors
import shutil
import signal
import stat
import struct
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [boot_diag_service] %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("boot_diag_service")

BUS_NAME = "org.nemo.BootDiag"
OBJECT_PATH = "/org/nemo/BootDiag"
INTERFACE = "org.nemo.BootDiag"
POLKIT_ACTION = "org.nemo.bootdiag.collect"

MAX_SOURCE_BYTES = 262_144
MAX_BERT_BYTES = 65_536
MAX_PSTORE_FILES = 8
MAX_TOTAL_BYTES = 2 * 1024 * 1024
_MAX_STDERR_BYTES = 16_384
_STDOUT_BUF_CAP = MAX_SOURCE_BYTES + 64

_CLEAN_SHUTDOWN_RE = re.compile(
    r"Reached target.*(Shutdown|Power-Off|Reboot)|System is (powering down|rebooting)",
    re.IGNORECASE,
)
_WTMP_REBOOT_RE = re.compile(r"^reboot\s+system boot")
_WTMP_SHUTDOWN_RE = re.compile(r"^shutdown\s+system down")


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


def _read_text(path: Path) -> tuple[str, str]:
    try:
        return "ok", path.read_text(encoding="utf-8", errors="replace").strip()
    except PermissionError:
        return "permission_denied", ""
    except FileNotFoundError:
        return "unavailable", ""
    except OSError as exc:
        return "error", str(exc)


def _terminate_proc(proc: subprocess.Popen) -> None:
    try:
        proc.terminate()
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    except OSError:
        pass


def _run_cmd(
    cmd: list[str],
    timeout: float = 10.0,
    max_stdout_bytes: int = _STDOUT_BUF_CAP,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError:
        return 127, "", f"command not found: {cmd[0]}"
    except PermissionError as exc:
        return 13, "", str(exc)
    except OSError as exc:
        return 1, "", str(exc)

    stdout_cap = max(1, max_stdout_bytes)
    stdout_buf = bytearray()
    stderr_buf = bytearray()
    sel: Optional[selectors.DefaultSelector] = None
    deadline = time.monotonic() + timeout

    try:
        sel = selectors.DefaultSelector()
        assert proc.stdout is not None and proc.stderr is not None
        sel.register(proc.stdout, selectors.EVENT_READ, data="stdout")
        sel.register(proc.stderr, selectors.EVENT_READ, data="stderr")
        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_proc(proc)
                return 124, "", f"timeout after {timeout}s"
            events = sel.select(timeout=remaining)
            if not events:
                _terminate_proc(proc)
                return 124, "", f"timeout after {timeout}s"
            for key, _ in events:
                chunk = os.read(key.fileobj.fileno(), 16_384)
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                if key.data == "stdout":
                    stdout_buf.extend(chunk)
                    if len(stdout_buf) > stdout_cap:
                        del stdout_buf[:-stdout_cap]
                elif len(stderr_buf) < _MAX_STDERR_BYTES:
                    stderr_buf.extend(chunk[: _MAX_STDERR_BYTES - len(stderr_buf)])
        rc = proc.wait(timeout=max(0.1, deadline - time.monotonic()))
        out = stdout_buf.decode("utf-8", errors="replace")
        err = stderr_buf.decode("utf-8", errors="replace")
        return rc, out, err
    except subprocess.TimeoutExpired:
        _terminate_proc(proc)
        return 124, "", f"timeout after {timeout}s"
    except UnicodeDecodeError as exc:
        return 1, "", str(exc)
    except OSError as exc:
        _terminate_proc(proc)
        return 1, "", str(exc)
    finally:
        if sel is not None:
            sel.close()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def _parse_bert(raw: bytes) -> dict:
    if len(raw) < 48:
        return {
            "signature": "",
            "length": len(raw),
            "raw_data_length": 0,
            "region_address": 0,
            "raw_b64": base64.b64encode(raw).decode("ascii"),
        }
    return {
        "signature": raw[:4].decode("ascii", errors="ignore"),
        "length": struct.unpack_from("<I", raw, 4)[0],
        "raw_data_length": struct.unpack_from("<I", raw, 36)[0],
        "region_address": struct.unpack_from("<Q", raw, 40)[0],
        "raw_b64": base64.b64encode(raw).decode("ascii"),
    }


def _read_power() -> dict:
    root = Path("/sys/class/power_supply")
    info = {"has_battery": False, "capacity": None, "status": "No Battery", "ac_online": None}
    if not root.is_dir():
        return info
    mains, bats = [], []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        _, dtype = _read_text(entry / "type")
        if dtype == "Mains":
            _, val = _read_text(entry / "online")
            mains.append((entry.name, int(val) if val.isdigit() else None))
        elif dtype == "Battery":
            _, pres = _read_text(entry / "present")
            if pres in ("", "1"):
                bats.append(entry)
    if mains:
        # Prefer AC0 / non-ADP1 mains (HP Omni 10 ACPI ADP1 stays stuck online when AVBL=0)
        mains.sort(key=lambda item: (item[0] == "ADP1", item[0]))
        if mains[0][1] in (0, 1):
            info["ac_online"] = mains[0][1] == 1
    if bats:
        info["has_battery"] = True
        _, cap = _read_text(bats[0] / "capacity")
        if cap.isdigit():
            info["capacity"] = int(cap)
        _, st = _read_text(bats[0] / "status")
        if st:
            info["status"] = st
    return info


def _recover_json_objects_tail(text: str) -> list[dict]:
    """Recover complete JSON dict objects from the tail of a sliced JSON array."""
    stripped = text.rstrip()
    if not stripped.endswith("]"):
        return []
    pos = 0
    n = len(stripped)
    while pos < n:
        idx = stripped.find("{", pos)
        if idx == -1:
            return []
        try:
            parsed = json.loads("[" + stripped[idx:])
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)]
        except json.JSONDecodeError:
            pass
        pos = idx + 1
    return []


def collect_boot_evidence() -> dict:
    sources: list[dict] = []
    st, boot_id_raw = _read_text(Path("/proc/sys/kernel/random/boot_id"))
    boot_id_raw = boot_id_raw if st == "ok" and boot_id_raw else "unknown"
    boot_id, boot_id_sz, boot_id_trunc = _truncate_text(boot_id_raw)
    sources.append(_source("boot_id", st, boot_id, truncated=boot_id_trunc, byte_size=boot_id_sz))

    volatile_journal = not Path("/var/log/journal").exists()
    prev_boot_id = None
    rc, jboots_out, jboots_err = _run_cmd(
        ["journalctl", "--list-boots", "--output=json", "--no-pager"],
        max_stdout_bytes=MAX_TOTAL_BYTES,
    )
    if rc == 0 and jboots_out.strip():
        recovered_tail = False
        boots_list = None
        try:
            boots_list = json.loads(jboots_out)
        except json.JSONDecodeError:
            recovered = _recover_json_objects_tail(jboots_out)
            if recovered:
                boots_list = recovered
                recovered_tail = True

        if isinstance(boots_list, list):
            if len(boots_list) >= 2 and isinstance(boots_list[-2], dict):
                prev_boot_id = boots_list[-2].get("boot_id")
                volatile_journal = False
            compact_sz = len(json.dumps(boots_list).encode("utf-8"))
            jboots_trunc = recovered_tail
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
    else:
        note = "Persistent journald not enabled" if volatile_journal else jboots_err.strip()
        sources.append(_source("journal_boots", "unavailable", None, note=note))

    rc, wtmp_out, wtmp_err = _run_cmd(["last", "-x", "-n", "6", "shutdown", "reboot"])
    wtmp_text = ""
    if rc == 0:
        wtmp_text, wtmp_sz, wtmp_trunc = _truncate_text(wtmp_out)
        sources.append(_source("wtmp_reboots", "ok", wtmp_text, truncated=wtmp_trunc, byte_size=wtmp_sz))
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
                sources.append(_source(sname, "unavailable", None, note=err.strip()))
    else:
        fallback_err: Optional[dict] = None
        for fb in (Path("/var/log/kern.log.1"), Path("/var/log/syslog.1")):
            fd = -1
            try:
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                fd = os.open(fb, flags)
                st_info = os.fstat(fd)
                if not stat.S_ISREG(st_info.st_mode):
                    fallback_err = _source("syslog_fallback", "error", None, note=f"{fb}: not a regular file")
                    continue
                size = st_info.st_size
                truncated = size > MAX_SOURCE_BYTES
                os.lseek(fd, max(0, size - MAX_SOURCE_BYTES), os.SEEK_SET)
                chunks: list[bytes] = []
                remaining = MAX_SOURCE_BYTES
                while remaining > 0:
                    chunk = os.read(fd, min(65_536, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                txt = b"".join(chunks).decode("utf-8", errors="replace").strip()
                sources.append(
                    _source(
                        "syslog_fallback",
                        "ok",
                        txt,
                        truncated=truncated,
                        note=str(fb),
                        byte_size=size,
                    )
                )
                fallback_err = None
                break
            except FileNotFoundError:
                continue
            except PermissionError:
                fallback_err = _source("syslog_fallback", "permission_denied", None, note=str(fb))
                continue
            except OSError as exc:
                fallback_err = _source("syslog_fallback", "error", None, note=f"{fb}: {exc}")
                continue
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        if fallback_err is not None:
            sources.append(fallback_err)

    rc, kout, kerr = _run_cmd(["journalctl", "-b", "0", "-k", "-p", "0..4", "--no-pager", "-n", "500"])
    if rc != 0:
        rc, kout, kerr = _run_cmd(["dmesg", "--level=emerg,alert,crit,err,warn"])
    if rc == 0:
        txt, sz, trunc = _truncate_text(kout)
        sources.append(_source("kernel_curr_errors", "ok", txt, truncated=trunc, byte_size=sz))
    else:
        sources.append(_source("kernel_curr_errors", "unavailable", None, note=kerr.strip()))

    pstore_dir = Path("/sys/fs/pstore")
    if pstore_dir.is_dir():
        try:
            entries = sorted(
                (p for p in pstore_dir.iterdir() if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:MAX_PSTORE_FILES]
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
        except OSError as exc:
            sources.append(_source("pstore", "error", None, note=str(exc)))
    else:
        sources.append(_source("pstore", "unavailable", None, note="/sys/fs/pstore absent"))

    bert_path = Path("/sys/firmware/acpi/tables/BERT")
    if bert_path.exists():
        try:
            with open(bert_path, "rb") as fh:
                raw = fh.read(MAX_BERT_BYTES + 1)
            bert_truncated = len(raw) > MAX_BERT_BYTES
            if bert_truncated:
                raw = raw[:MAX_BERT_BYTES]
            sources.append(
                _source(
                    "acpi_bert",
                    "ok",
                    _parse_bert(raw),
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

    efi_dir = Path("/sys/firmware/efi/efivars")
    if efi_dir.is_dir():
        try:
            hits = [{"name": p.name, "size": p.stat().st_size} for p in sorted(efi_dir.glob("dump-type*"))]
            sources.append(_source("efi_crash_vars", "ok", hits, content_type="json", byte_size=len(json.dumps(hits))))
        except OSError as exc:
            sources.append(_source("efi_crash_vars", "error", None, note=str(exc)))
    else:
        sources.append(_source("efi_crash_vars", "unavailable", None, note="efivars absent"))

    dmi_bios = {}
    for key in ("sys_vendor", "product_name", "bios_version", "bios_date", "board_name"):
        dst, dval = _read_text(Path("/sys/class/dmi/id") / key)
        if dst == "ok" and dval:
            dmi_bios[key] = dval
    sources.append(_source("dmi_bios", "ok" if dmi_bios else "unavailable", dmi_bios, content_type="json", byte_size=len(json.dumps(dmi_bios))))

    if shutil.which("coredumpctl"):
        rc, cout, cerr = _run_cmd(["coredumpctl", "list", "--since", "-24h", "--no-pager"])
        if rc == 0:
            txt, sz, trunc = _truncate_text(cout)
            sources.append(_source("coredumps_meta", "ok", txt, truncated=trunc, byte_size=sz))
        else:
            sources.append(_source("coredumps_meta", "unavailable", None, note=cerr.strip()))
    else:
        sources.append(_source("coredumps_meta", "unavailable", None, note="coredumpctl unavailable"))

    pwr = _read_power()
    sources.append(_source("power_supply", "ok", pwr, content_type="json", byte_size=len(json.dumps(pwr))))

    clean: Optional[bool]
    wtmp_clean = _infer_wtmp_clean_shutdown(wtmp_text)
    if journal_prev_tail and _CLEAN_SHUTDOWN_RE.search(journal_prev_tail):
        clean = True
    elif wtmp_clean is not None:
        clean = wtmp_clean
    elif volatile_journal:
        clean = None
    elif journal_prev_tail:
        clean = False
    else:
        clean = None

    return {
        "platform": "linux",
        "boot_id": boot_id,
        "previous_boot_id": prev_boot_id,
        "collected_at": _now_iso(),
        "privileged_helper_used": True,
        "os_clean_shutdown": clean,
        "dmi_bios": dmi_bios,
        "power_snapshot": pwr,
        "sources": sources,
    }


def collect_boot_evidence_json() -> str:
    bundle = collect_boot_evidence()
    encoded = json.dumps(bundle)
    while len(encoded.encode("utf-8")) > MAX_TOTAL_BYTES:
        largest = max(
            (s for s in bundle["sources"] if isinstance(s.get("data"), str) and s["data"]),
            key=lambda s: len(s["data"]),
            default=None,
        )
        if largest is not None:
            keep = len(largest["data"]) // 2
            largest["data"] = largest["data"][len(largest["data"]) - keep:] if keep > 0 else ""
            largest["truncated"] = True
            largest["note"] = "Trimmed to enforce 2MB IPC payload limit"
            encoded = json.dumps(bundle)
            continue

        largest_coll = max(
            (s for s in bundle["sources"] if isinstance(s.get("data"), (dict, list)) and s["data"]),
            key=lambda s: len(json.dumps(s["data"])),
            default=None,
        )
        if largest_coll is None:
            break
        if isinstance(largest_coll["data"], list):
            largest_coll["data"] = largest_coll["data"][len(largest_coll["data"]) // 2:] if len(largest_coll["data"]) > 1 else []
        else:
            keys = list(largest_coll["data"].keys())
            for k in keys[len(keys) // 2:]:
                largest_coll["data"].pop(k, None)
        largest_coll["truncated"] = True
        largest_coll["note"] = "Trimmed to enforce 2MB IPC payload limit"
        encoded = json.dumps(bundle)
    return encoded


def main() -> None:
    import dbus
    import dbus.mainloop.glib
    import dbus.service
    from gi.repository import GLib

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()

    def _authorize(sender: str) -> bool:
        try:
            polkit = dbus.Interface(
                bus.get_object("org.freedesktop.PolicyKit1", "/org/freedesktop/PolicyKit1/Authority"),
                "org.freedesktop.PolicyKit1.Authority",
            )
            subject = ("system-bus-name", {"name": sender})
            res = polkit.CheckAuthorization(subject, POLKIT_ACTION, {}, 0, "")
            return bool(res[0])
        except Exception as exc:
            log.warning("Polkit check failed: %s", exc)
            return False

    class BootDiagService(dbus.service.Object):
        @dbus.service.method(INTERFACE, in_signature="", out_signature="s", sender_keyword="sender")
        def CollectBootEvidence(self, sender=None):
            if not sender or not _authorize(sender):
                raise dbus.exceptions.DBusException(
                    "Not authorized for org.nemo.bootdiag.collect",
                    name="org.nemo.BootDiag.Error.AccessDenied",
                )
            return collect_boot_evidence_json()

    BootDiagService(bus, OBJECT_PATH)
    bus_name = dbus.service.BusName(BUS_NAME, bus)
    _ = bus_name
    loop = GLib.MainLoop()

    def _stop(_sig, _frame):
        loop.quit()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log.info("org.nemo.BootDiag active on %s", OBJECT_PATH)
    loop.run()


if __name__ == "__main__":
    main()
