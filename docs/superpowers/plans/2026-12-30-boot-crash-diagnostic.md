# Startup Boot & Crash Diagnostic Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a cross-platform startup boot/crash diagnostic modal (Qt6 GUI + Web Kiosk) that detects unclean OS shutdowns, unclean app exits, and actionable hardware/firmware/power anomalies, classifies them offline, and exports a secret-redacted diagnostic `.zip`.

**Architecture:** Extract `get_user_config_dir()` to `backend/shared/paths.py`, track app session start/exit atomically in `backend/main.py` via `sentinel.py`, run non-blocking collection/analysis inside the existing Priority 5 `DiagnosticModule` (`/api/diagnostic/boot/*`), expose a self-contained read-only Linux D-Bus helper (`org.nemo.BootDiag`, mirroring `ap_manager_service/`), and render the auto-dismissing modal + Diagnostics drawer card in both `qt6_gui` and `frontend/`.

**Tech Stack:** Python 3.13+ stdlib (`asyncio`, `ctypes`, `hashlib`, `io`, `json`, `os`, `pathlib`, `re`, `struct`, `subprocess`, `tempfile`, `uuid`, `xml.etree.ElementTree`, `zipfile`), `aiohttp`, `PyQt6`, `dbus-python` + `gi.repository.GLib` (Linux helper), vanilla ES modules HTML/CSS/JS, `pytest`.

**Spec:** [docs/superpowers/specs/2026-12-30-boot-crash-diagnostic-design.md](../specs/2026-12-30-boot-crash-diagnostic-design.md)

## Global Constraints

- Cross-platform invariant (Linux & Windows): always use `pathlib.Path`, `tempfile`, `os.replace`, and `sys.platform == "win32"` guards — zero hardcoded `/tmp`.
- Zero new pip/conda dependencies (reuse existing `aiohttp`, `PyQt6`, `dbus-python` + `gi.repository.GLib`).
- `org.nemo.BootDiag` is strictly read-only, zero caller arguments, fixed path/command allowlist, 256 KB per-source cap, 2 MB total IPC payload cap, Polkit action `org.nemo.bootdiag.collect`.
- `boot_diag_service.py` is self-contained (stdlib + `dbus-python` + `gi.repository.GLib` only; no imports from writable user directories).
- Modal auto-dismisses after `boot_modal_timeout_sec` (default `20`, range `5–120`), pauses permanently on any user interaction/expand/export, hides locally on timeout without calling `/dismiss`, and persists dismissal only on explicit **`×`** button click.
- Works identically in `--mode multiprocessing` and `--mode multithreading`.
- Run single-file pytest commands via `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v <path>` (disables `-n auto` xdist overhead for focused TDD cycles).
- Existing uncommitted changes in `VERSION`, `packaging/build_arch.sh`, `packaging/build_deb.sh`, `packaging/hardware_fixes/fix_omni10.sh`, and `third_party/hp-omni-button-fix` must NOT be reverted or blindly staged.

---

## File Map

| Path | Responsibility |
| :--- | :--- |
| `backend/shared/paths.py` | Pure-stdlib `get_user_config_dir()` |
| `backend/modules/config_manager/main.py` | Reuse `shared.paths.get_user_config_dir()` |
| `backend/modules/diagnostic/boot/__init__.py` | Subpackage exports |
| `backend/modules/diagnostic/boot/sentinel.py` | Atomic `boot_diag_state.json` read/write, session markers, dismissals, boot history |
| `backend/main.py` | Call `mark_session_started()` pre-Wave 0 and `mark_session_clean_exit()` in `_shutdown()` |
| `backend/modules/diagnostic/boot/analyzer.py` | Pure deterministic rule engine + Bay Trail/tablet noise filter |
| `backend/modules/diagnostic/boot/collectors.py` | Linux (`org.nemo.BootDiag` → unprivileged fallback) + Windows (`wevtutil`/PowerShell) collectors |
| `backend/modules/diagnostic/boot/exporter.py` | Secret-redacted `.zip` builder |
| `services/linux/boot_diag_service/*` | Self-contained root D-Bus daemon + `.conf`, `.dbus-service`, `.policy`, `.service`, `install.sh` |
| `backend/modules/diagnostic/main.py` | Config keys, startup scan task, `/api/diagnostic/boot/*` routes, bus + WS events |
| `backend/modules/qt6_gui/ui/boot_diagnostic_modal.py` | Touch-friendly Qt6 overlay modal with countdown/pause/details/export/`×` |
| `backend/modules/qt6_gui/ui/drawers/diagnostics_drawer.py` | "Last Boot / Shutdown Health" card + warning badge |
| `backend/modules/qt6_gui/ui/main_window.py` | Mount, layer, resize, and signal-wire modal |
| `backend/modules/qt6_gui/main.py` | `GuiEventBridge` signals + off-thread HTTP fetch/dismiss/rescan/export |
| `frontend/js/boot_diagnostic.js` | Web Kiosk modal + health card logic |
| `frontend/js/diagnostic.js` | Mount health card + forward WS boot events |
| `frontend/js/ui_controls.js` | Instantiate/init `BootDiagnosticController` and pass to `DiagnosticWidget` |
| `frontend/css/diagnostic.css` | Modal + health card styles |
| `packaging/{build_deb.sh,build_arch.sh,postinst,prerm}`, `README.md` | Package `org.nemo.BootDiag` + update docs |

---

### Task 1: Shared `get_user_config_dir()` helper

**Files:**
- Create: `backend/shared/paths.py`
- Modify: `backend/modules/config_manager/main.py:16-50`
- Test: `tests/unit/shared/test_paths.py`

**Interfaces:**
- Produces: `get_user_config_dir() -> Path` in `backend/shared/paths.py` (importable as `shared.paths.get_user_config_dir` or `backend.shared.paths.get_user_config_dir`).

- [ ] **Step 1: Write the failing test**

Create `tests/unit/shared/test_paths.py`:

```python
from pathlib import Path
from backend.shared.paths import get_user_config_dir


def test_get_user_config_dir_respects_env_override(monkeypatch, tmp_path):
    target = tmp_path / "custom_cfg"
    monkeypatch.setenv("NEMO_CONFIG_DIR", str(target))
    result = get_user_config_dir()
    assert result == target
    assert result.is_dir()


def test_get_user_config_dir_linux_xdg(monkeypatch, tmp_path):
    monkeypatch.delenv("NEMO_CONFIG_DIR", raising=False)
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    result = get_user_config_dir()
    assert result == tmp_path / "NemoHeadUnit-Wireless"
    assert result.is_dir()


def test_get_user_config_dir_windows_appdata(monkeypatch, tmp_path):
    monkeypatch.delenv("NEMO_CONFIG_DIR", raising=False)
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    result = get_user_config_dir()
    assert result == tmp_path / "NemoHeadUnit-Wireless"
    assert result.is_dir()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v tests/unit/shared/test_paths.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'backend.shared.paths'`.

- [ ] **Step 3: Implement `backend/shared/paths.py` and reuse in `config_manager/main.py`**

Create `backend/shared/paths.py`:

```python
"""Cross-platform filesystem path helpers (pure stdlib)."""

import os
import sys
from pathlib import Path


def get_user_config_dir() -> Path:
    """Return cross-platform OS standard user configuration directory, creating it if absent."""
    if "NEMO_CONFIG_DIR" in os.environ:
        path = Path(os.environ["NEMO_CONFIG_DIR"])
    elif sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        path = base / "NemoHeadUnit-Wireless"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        base = Path(xdg) if xdg else Path.home() / ".config"
        path = base / "NemoHeadUnit-Wireless"

    path.mkdir(parents=True, exist_ok=True)
    return path
```

In `backend/modules/config_manager/main.py`, replace the local `def get_user_config_dir()` block (lines 35–48) with:

```python
from shared.paths import get_user_config_dir
```

- [ ] **Step 4: Run tests to verify pass**

Run: `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v tests/unit/shared/test_paths.py tests/unit/modules/test_config_manager.py`
Expected: PASS (if `test_config_manager.py` has a different name, check `ls tests/unit/modules/*config*`).

- [ ] **Step 5: Commit**

```bash
git add backend/shared/paths.py backend/modules/config_manager/main.py tests/unit/shared/test_paths.py
git commit -m "refactor(shared): extract get_user_config_dir to shared/paths.py"
```

---

### Task 2: Atomic Session Sentinel & `backend/main.py` Hooks

**Files:**
- Create: `backend/modules/diagnostic/boot/__init__.py`
- Create: `backend/modules/diagnostic/boot/sentinel.py`
- Modify: `backend/main.py:358-435`
- Test: `tests/unit/modules/test_boot_sentinel.py`

**Interfaces:**
- Produces:
  - `STATE_FILENAME = "boot_diag_state.json"`
  - `MAX_DISMISSED = 20`, `MAX_RECENT_BOOTS = 10`
  - `get_state_path(config_dir: Optional[Path] = None) -> Path`
  - `read_current_boot_id() -> str` (Linux `/proc/sys/kernel/random/boot_id`, Windows PowerShell `LastBootUpTime`, fallback `"unknown"`)
  - `load_state(config_dir: Optional[Path] = None) -> dict` (backs up corrupt JSON to `.corrupt` and returns fresh dict)
  - `mark_session_started(boot_id: Optional[str] = None, config_dir: Optional[Path] = None) -> dict` (returns new `active_session`)
  - `mark_session_clean_exit(session_id: str, reason: str = "shutdown", config_dir: Optional[Path] = None) -> None` (keeps `clean_exit=False` if `reason.startswith("error_")`)
  - `dismiss_incident(incident_id: str, config_dir: Optional[Path] = None) -> list[str]`
  - `record_boot_summary(boot_id: str, os_clean_shutdown: Optional[bool], app_clean_exit: Optional[bool], status: str, config_dir: Optional[Path] = None) -> list[dict]`

- [ ] **Step 1: Write the failing test**

Create `tests/unit/modules/test_boot_sentinel.py`:

```python
import json
import pytest
from backend.modules.diagnostic.boot.sentinel import (
    MAX_DISMISSED,
    MAX_RECENT_BOOTS,
    dismiss_incident,
    get_state_path,
    load_state,
    mark_session_clean_exit,
    mark_session_started,
    record_boot_summary,
)


def test_session_start_shifts_active_to_last_and_marks_unclean(tmp_path):
    s1 = mark_session_started(boot_id="boot-1", config_dir=tmp_path)
    assert s1["clean_exit"] is False
    assert s1["boot_id"] == "boot-1"

    # Second start without clean exit -> last_session.clean_exit stays False
    s2 = mark_session_started(boot_id="boot-2", config_dir=tmp_path)
    state = load_state(tmp_path)
    assert state["last_session"]["session_id"] == s1["session_id"]
    assert state["last_session"]["clean_exit"] is False
    assert state["active_session"]["session_id"] == s2["session_id"]


def test_clean_exit_sets_true_except_error_reason(tmp_path):
    s1 = mark_session_started(boot_id="boot-1", config_dir=tmp_path)
    mark_session_clean_exit(s1["session_id"], reason="user_exit", config_dir=tmp_path)
    assert load_state(tmp_path)["active_session"]["clean_exit"] is True

    s2 = mark_session_started(boot_id="boot-2", config_dir=tmp_path)
    mark_session_clean_exit(s2["session_id"], reason="error_boom", config_dir=tmp_path)
    assert load_state(tmp_path)["active_session"]["clean_exit"] is False
    assert load_state(tmp_path)["active_session"]["exit_reason"] == "error_boom"


def test_dismiss_incident_deduplicates_and_caps(tmp_path):
    for i in range(MAX_DISMISSED + 5):
        dismiss_incident(f"inc-{i}", config_dir=tmp_path)
    dismiss_incident(f"inc-{MAX_DISMISSED}", config_dir=tmp_path)
    ids = load_state(tmp_path)["dismissed_incident_ids"]
    assert len(ids) == MAX_DISMISSED
    assert ids[-1] == f"inc-{MAX_DISMISSED}"
    assert "inc-0" not in ids


def test_record_boot_summary_dedups_and_caps(tmp_path):
    for i in range(MAX_RECENT_BOOTS + 3):
        record_boot_summary(f"b-{i}", True, True, "clean", config_dir=tmp_path)
    record_boot_summary("b-5", False, True, "unclean_os", config_dir=tmp_path)
    boots = load_state(tmp_path)["recent_boots"]
    assert len(boots) == MAX_RECENT_BOOTS
    matches = [b for b in boots if b["boot_id"] == "b-5"]
    assert len(matches) == 1
    assert matches[0]["status"] == "unclean_os"


def test_corrupt_state_is_backed_up_and_reset(tmp_path):
    path = get_state_path(tmp_path)
    path.write_text("{not-json", encoding="utf-8")
    state = load_state(tmp_path)
    assert state["schema_version"] == 1
    assert state["active_session"] is None
    assert (tmp_path / "boot_diag_state.json.corrupt").exists()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v tests/unit/modules/test_boot_sentinel.py`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement `sentinel.py`, `__init__.py`, and `backend/main.py` hooks**

Create `backend/modules/diagnostic/boot/__init__.py`:

```python
"""Startup boot and crash diagnostic subpackage."""
```

Create `backend/modules/diagnostic/boot/sentinel.py`:

```python
"""Atomic persistent session marker, dismissed incidents, and recent boot history."""

import json
import os
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

try:
    from shared.paths import get_user_config_dir
except ImportError:
    from backend.shared.paths import get_user_config_dir

STATE_FILENAME = "boot_diag_state.json"
MAX_DISMISSED = 20
MAX_RECENT_BOOTS = 10


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _empty_state() -> dict:
    return {
        "schema_version": 1,
        "active_session": None,
        "last_session": None,
        "dismissed_incident_ids": [],
        "recent_boots": [],
    }


def get_state_path(config_dir: Optional[Path] = None) -> Path:
    base = Path(config_dir) if config_dir is not None else get_user_config_dir()
    base.mkdir(parents=True, exist_ok=True)
    return base / STATE_FILENAME


def read_current_boot_id() -> str:
    """Return OS boot identifier via stdlib APIs, or 'unknown' on failure."""
    if sys.platform == "win32":
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            res = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime().ToString('o')",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=flags,
            )
            val = res.stdout.strip()
            if res.returncode == 0 and val:
                return val
        except Exception:
            return "unknown"
        return "unknown"

    boot_id_path = Path("/proc/sys/kernel/random/boot_id")
    try:
        val = boot_id_path.read_text(encoding="utf-8").strip()
        return val or "unknown"
    except OSError:
        return "unknown"


def load_state(config_dir: Optional[Path] = None) -> dict:
    path = get_state_path(config_dir)
    if not path.exists():
        return _empty_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("state root must be dict")
        base = _empty_state()
        base.update(raw)
        if not isinstance(base["dismissed_incident_ids"], list):
            base["dismissed_incident_ids"] = []
        if not isinstance(base["recent_boots"], list):
            base["recent_boots"] = []
        return base
    except (OSError, ValueError, json.JSONDecodeError):
        try:
            os.replace(path, path.with_suffix(path.suffix + ".corrupt"))
        except OSError:
            pass
        return _empty_state()


def _save_state(state: dict, config_dir: Optional[Path] = None) -> None:
    path = get_state_path(config_dir)
    fd, tmp_name = tempfile.mkstemp(prefix=".boot_diag_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def mark_session_started(boot_id: Optional[str] = None, config_dir: Optional[Path] = None) -> dict:
    state = load_state(config_dir)
    if isinstance(state.get("active_session"), dict):
        state["last_session"] = state["active_session"]
    session = {
        "session_id": str(uuid.uuid4()),
        "boot_id": boot_id if boot_id is not None else read_current_boot_id(),
        "started_at": _now_iso(),
        "clean_exit": False,
        "exit_reason": None,
    }
    state["active_session"] = session
    _save_state(state, config_dir)
    return session


def mark_session_clean_exit(
    session_id: str,
    reason: str = "shutdown",
    config_dir: Optional[Path] = None,
) -> None:
    state = load_state(config_dir)
    active = state.get("active_session")
    if isinstance(active, dict) and active.get("session_id") == session_id:
        active["clean_exit"] = not str(reason).startswith("error_")
        active["exit_reason"] = str(reason)
        active["exited_at"] = _now_iso()
        _save_state(state, config_dir)


def dismiss_incident(incident_id: str, config_dir: Optional[Path] = None) -> list[str]:
    state = load_state(config_dir)
    ids = [x for x in state["dismissed_incident_ids"] if x != incident_id]
    ids.append(incident_id)
    state["dismissed_incident_ids"] = ids[-MAX_DISMISSED:]
    _save_state(state, config_dir)
    return state["dismissed_incident_ids"]


def record_boot_summary(
    boot_id: str,
    os_clean_shutdown: Optional[bool],
    app_clean_exit: Optional[bool],
    status: str,
    config_dir: Optional[Path] = None,
) -> list[dict]:
    state = load_state(config_dir)
    boots = [b for b in state["recent_boots"] if b.get("boot_id") != boot_id]
    boots.append({
        "boot_id": boot_id,
        "recorded_at": _now_iso(),
        "os_clean_shutdown": os_clean_shutdown,
        "app_clean_exit": app_clean_exit,
        "status": status,
    })
    state["recent_boots"] = boots[-MAX_RECENT_BOOTS:]
    _save_state(state, config_dir)
    return state["recent_boots"]
```

In `backend/main.py` inside `run()`, right after `shutdown_reason = "shutdown"`:

```python
    session_id: str | None = None
    try:
        from modules.diagnostic.boot.sentinel import mark_session_started, mark_session_clean_exit
        session_id = mark_session_started().get("session_id")
    except Exception as exc:
        log.debug(f"Boot sentinel start notice: {exc}")
```

And inside `_shutdown(reason: str = "shutdown")` right after `shutdown_requested = True`:

```python
        if session_id:
            try:
                mark_session_clean_exit(session_id, reason)
            except Exception as exc:
                log.debug(f"Boot sentinel exit notice: {exc}")
```

- [ ] **Step 4: Run tests to verify pass**

Run: `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v tests/unit/modules/test_boot_sentinel.py`
Expected: PASS (5/5).

- [ ] **Step 5: Commit**

```bash
git add backend/modules/diagnostic/boot/__init__.py backend/modules/diagnostic/boot/sentinel.py backend/main.py tests/unit/modules/test_boot_sentinel.py
git commit -m "feat(diagnostic): add atomic boot session sentinel and orchestrator hooks"
```

---

### Task 3: Offline Rule Engine & Noise Filter (`analyzer.py`)

**Files:**
- Create: `backend/modules/diagnostic/boot/analyzer.py`
- Test: `tests/unit/modules/test_boot_analyzer.py`

**Interfaces:**
- Produces:
  - `analyze(evidence: dict, last_session: Optional[dict], recent_boots: list[dict]) -> dict`
  - Returns `BootReport` dict with keys: `status`, `should_alert`, `incident_id`, `os_clean_shutdown`, `app_clean_exit`, `summary`, `findings`, `sources`, `privileged_helper_used`, `boot_id`, `previous_boot_id`, `dmi_bios`, `power_snapshot`, `collected_at`.
  - Each finding has: `rule_id`, `category`, `severity` (`"critical"|"warning"|"info"`), `confidence` (`float`), `title`, `summary`, `suggested_action`, `evidence_refs` (`list[{"source": str, "excerpt": str}]`).

- [ ] **Step 1: Write the failing tests**

Create `tests/unit/modules/test_boot_analyzer.py`:

```python
from backend.modules.diagnostic.boot.analyzer import analyze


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
    return {"name": name, "status": status, "byte_size": len(str(data)), "truncated": False, "note": "", "content_type": content_type, "data": data}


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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v tests/unit/modules/test_boot_analyzer.py`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement `backend/modules/diagnostic/boot/analyzer.py`**

```python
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

_PANIC_RE = re.compile(r"Kernel panic|Oops:|BUG:|Call Trace:", re.IGNORECASE)
_THERMAL_RE = re.compile(r"critical temperature reached|THERMTRIP|thermal_zone.*shutting down", re.IGNORECASE)
_WATCHDOG_RE = re.compile(r"watchdog:.*did not stop|iTCO_wdt.*reset|watchdog timeout", re.IGNORECASE)
_HW_ERR_RE = re.compile(
    r"mce:\s*\[Hardware Error\]|EDAC.*UE|BERT.*error record|blk_update_request:\s*I/O error|mmc\d+.*timeout",
    re.IGNORECASE,
)
_OOM_RE = re.compile(r"Out of memory:\s*Killed process.*", re.IGNORECASE)
_APP_OOM_RE = re.compile(r"python|nemo|qt6_gui", re.IGNORECASE)


def _source_map(evidence: dict) -> dict[str, dict]:
    return {s.get("name", ""): s for s in evidence.get("sources", []) if isinstance(s, dict)}


def _first_lines(text: str, pattern: re.Pattern, limit: int = 3) -> list[str]:
    hits = []
    for line in text.splitlines():
        if pattern.search(line):
            hits.append(line.strip()[:240])
            if len(hits) >= limit:
                break
    return hits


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

    text_sources: list[tuple[str, str]] = []
    for name in ("journal_prev_errors", "journal_prev_tail", "kernel_curr_errors", "syslog_fallback"):
        src = smap.get(name)
        if src and isinstance(src.get("data"), str) and src["data"]:
            text_sources.append((name, src["data"]))

    pstore = smap.get("pstore")
    pstore_text = ""
    if pstore and isinstance(pstore.get("data"), dict):
        pstore_text = "\n".join(f"[{k}] {v}" for k, v in pstore["data"].items() if isinstance(v, str))
        if pstore_text:
            text_sources.append(("pstore", pstore_text))

    # 1. Benign ACPI firmware noise (info only — never triggers modal alert)
    benign_refs = []
    for sname, body in text_sources:
        for line in _first_lines(body, _BENIGN_ACPI_RE, limit=2):
            benign_refs.append({"source": sname, "excerpt": line})
    if benign_refs:
        findings.append(_make_finding(
            "benign_acpi_bios_noise", "firmware", "info", 0.5,
            "Known Benign ACPI BIOS Messages",
            "Firmware emitted common non-fatal ACPI lookup warnings during boot.",
            "No action needed unless paired with power or hardware errors.",
            benign_refs,
        ))

    # 2. Linux panic / Oops / pstore
    panic_refs = []
    for sname, body in text_sources:
        for line in _first_lines(body, _PANIC_RE, limit=2):
            panic_refs.append({"source": sname, "excerpt": line})

    # 3. Windows Event Viewer events
    win_sys = smap.get("win_system_events", {}).get("data")
    win_events = win_sys if isinstance(win_sys, list) else []
    win_app = smap.get("win_app_events", {}).get("data")
    win_app_events = win_app if isinstance(win_app, list) else []

    whea_fatal = []
    whea_corrected = []
    win_thermal = []
    win_bsod = False
    for ev in win_events:
        eid = int(ev.get("id", -1))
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
            if eid == 19 or "corrected" in msg.lower():
                whea_corrected.append({"source": "win_system_events", "excerpt": f"Event {eid}: {msg}"})
            else:
                whea_fatal.append({"source": "win_system_events", "excerpt": f"Event {eid}: {msg}"})
        elif eid in (86, 125) and "Thermal" in provider or (eid in (86, 125) and "thermal" in msg.lower()):
            win_thermal.append({"source": "win_system_events", "excerpt": f"Event {eid}: {msg}"})

    if panic_refs:
        findings.append(_make_finding(
            "kernel_panic_or_bsod", "kernel", "critical", 0.95,
            "Kernel Panic / BSOD Detected",
            "System experienced a fatal kernel crash or Windows stop error during the previous boot.",
            "Export the ZIP bundle and inspect the panic trace / BugCheck code.",
            panic_refs,
        ))

    # 4. Thermal shutdown
    thermal_refs = list(win_thermal)
    for sname, body in text_sources:
        for line in _first_lines(body, _THERMAL_RE, limit=2):
            thermal_refs.append({"source": sname, "excerpt": line})
    if thermal_refs:
        findings.append(_make_finding(
            "thermal_shutdown", "thermal", "critical", 0.9,
            "Critical Thermal Shutdown",
            "Hardware exceeded critical temperature limits and triggered protection.",
            "Check tablet cooling, enclosure airflow, sunlight exposure, and battery temperature.",
            thermal_refs,
        ))

    # 5. Watchdog reset
    wd_refs = []
    for sname, body in text_sources:
        for line in _first_lines(body, _WATCHDOG_RE, limit=2):
            wd_refs.append({"source": sname, "excerpt": line})
    if wd_refs:
        findings.append(_make_finding(
            "watchdog_reset", "hardware", "critical", 0.85,
            "Hardware Watchdog Reset",
            "System stopped responding and was forcibly reset by the hardware watchdog.",
            "Check for frozen drivers, C-state hangs, or kernel warnings prior to reset.",
            wd_refs,
        ))

    # 6. Hardware / Firmware / BERT / EFI / Storage errors
    hw_refs = list(whea_fatal)
    for sname, body in text_sources:
        for line in _first_lines(body, _HW_ERR_RE, limit=2):
            hw_refs.append({"source": sname, "excerpt": line})

    bert = smap.get("acpi_bert", {}).get("data")
    if isinstance(bert, dict) and int(bert.get("raw_data_length", 0) or 0) > 0:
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
    oom_refs = []
    oom_hits_app = False
    for sname, body in text_sources:
        for line in _first_lines(body, _OOM_RE, limit=2):
            oom_refs.append({"source": sname, "excerpt": line})
            if _APP_OOM_RE.search(line):
                oom_hits_app = True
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
        if cap is not None and cap <= 15:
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
        app_refs.append({"source": "win_app_events", "excerpt": f"Event {ev.get('id')}: {str(ev.get('message', ''))[:200]}"})
    cd_meta = smap.get("coredumps_meta", {}).get("data")
    if isinstance(cd_meta, str) and re.search(r"python|nemo|qt6_gui", cd_meta, re.IGNORECASE):
        app_refs.append({"source": "coredumps_meta", "excerpt": cd_meta.splitlines()[0][:200]})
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
        if b.get("os_clean_shutdown") is False or b.get("app_clean_exit") is False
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
                "byte_size": int(s.get("byte_size", 0) or 0),
                "truncated": bool(s.get("truncated", False)),
                "note": str(s.get("note", "")),
            }
            for s in evidence.get("sources", [])
            if isinstance(s, dict)
        ],
        "privileged_helper_used": bool(evidence.get("privileged_helper_used", False)),
        "boot_id": boot_id,
        "previous_boot_id": evidence.get("previous_boot_id"),
        "dmi_bios": evidence.get("dmi_bios") or {},
        "power_snapshot": evidence.get("power_snapshot") or {},
        "collected_at": evidence.get("collected_at") or "",
    }
```

- [ ] **Step 4: Run tests to verify pass**

Run: `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v tests/unit/modules/test_boot_analyzer.py`
Expected: PASS (8/8).

- [ ] **Step 5: Commit**

```bash
git add backend/modules/diagnostic/boot/analyzer.py tests/unit/modules/test_boot_analyzer.py
git commit -m "feat(diagnostic): add offline boot crash rule engine with noise filter"
```

---

### Task 4: Cross-Platform Evidence Collectors (`collectors.py`)

**Files:**
- Create: `backend/modules/diagnostic/boot/collectors.py`
- Test: `tests/unit/modules/test_boot_collectors.py`

**Interfaces:**
- Produces:
  - `MAX_SOURCE_BYTES = 262_144` (256 KB)
  - `parse_acpi_bert_header(raw: bytes) -> dict`
  - `infer_linux_clean_shutdown(journal_tail: str, wtmp_text: str, volatile_journal: bool) -> Optional[bool]`
  - `parse_windows_events_xml(xml_text: str) -> list[dict]`
  - `infer_windows_clean_shutdown(events: list[dict]) -> Optional[bool]`
  - `collect_evidence(use_privileged_helper: bool = True) -> dict`

- [ ] **Step 1: Write the failing tests**

Create `tests/unit/modules/test_boot_collectors.py`:

```python
import struct
from unittest.mock import patch
from backend.modules.diagnostic.boot.collectors import (
    collect_evidence,
    infer_linux_clean_shutdown,
    infer_windows_clean_shutdown,
    parse_acpi_bert_header,
    parse_windows_events_xml,
)


def test_parse_acpi_bert_header_distinguishes_stub_vs_populated():
    stub = b"BERT" + struct.pack("<I", 48) + b"\x01" * 28 + struct.pack("<I", 0) + struct.pack("<Q", 0)
    parsed_stub = parse_acpi_bert_header(stub)
    assert parsed_stub["signature"] == "BERT"
    assert parsed_stub["raw_data_length"] == 0

    real = b"BERT" + struct.pack("<I", 48) + b"\x01" * 28 + struct.pack("<I", 128) + struct.pack("<Q", 0x12345678)
    parsed_real = parse_acpi_bert_header(real)
    assert parsed_real["raw_data_length"] == 128
    assert parsed_real["region_address"] == 0x12345678


def test_infer_linux_clean_shutdown():
    assert infer_linux_clean_shutdown("", "", volatile_journal=True) is None
    assert infer_linux_clean_shutdown("Reached target Power-Off.", "", volatile_journal=False) is True
    assert infer_linux_clean_shutdown("systemd[1]: Starting foo", "", volatile_journal=False) is False
    assert infer_linux_clean_shutdown("", "shutdown system down  6.6", volatile_journal=True) is True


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


def test_linux_collect_falls_back_when_dbus_helper_unavailable():
    with patch("sys.platform", "linux"), \
         patch("backend.modules.diagnostic.boot.collectors._call_linux_dbus_helper", return_value=None), \
         patch("backend.modules.diagnostic.boot.collectors._collect_linux_local", return_value={"platform": "linux", "privileged_helper_used": False, "sources": []}):
        ev = collect_evidence(use_privileged_helper=True)
        assert ev["privileged_helper_used"] is False
```

- [ ] **Step 2: Run test to verify it fails**

Run: `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v tests/unit/modules/test_boot_collectors.py`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement `backend/modules/diagnostic/boot/collectors.py`**

```python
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

_CLEAN_SHUTDOWN_RE = re.compile(r"Reached target.*(Shutdown|Power-Off|Reboot)|System is (powering down|rebooting)", re.IGNORECASE)
_WTMP_SHUTDOWN_RE = re.compile(r"^shutdown\s+system down", re.MULTILINE)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _truncate_text(text: str, limit: int = MAX_SOURCE_BYTES) -> tuple[str, int, bool]:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return text, len(raw), False
    return raw[-limit:].decode("utf-8", errors="ignore"), len(raw), True


def _source(name: str, status: str, data=None, content_type: str = "text", note: str = "", truncated: bool = False, byte_size: int = 0) -> dict:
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
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, creationflags=flags)
        return res.returncode, res.stdout, res.stderr
    except FileNotFoundError:
        return 127, "", f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except PermissionError as exc:
        return 13, "", str(exc)
    except OSError as exc:
        return 1, "", str(exc)


def parse_acpi_bert_header(raw: bytes) -> dict:
    """Parse the 48-byte ACPI Boot Error Record Table (BERT) header."""
    if len(raw) < 48:
        return {"signature": "", "length": len(raw), "raw_data_length": 0, "raw_data_offset": 0}
    sig = raw[:4].decode("ascii", errors="ignore")
    length = struct.unpack_from("<I", raw, 4)[0]
    raw_len = struct.unpack_from("<I", raw, 36)[0]
    # ACPI 6.x BERT layout: 36-byte SDT header + uint32 BootErrorRegionLength (36) + uint64 BootErrorRegionAddress (40).
    region_addr = struct.unpack_from("<Q", raw, 40)[0] if len(raw) >= 48 else 0
    return {"signature": sig, "length": length, "raw_data_length": raw_len, "region_address": region_addr}


def infer_linux_clean_shutdown(journal_tail: str, wtmp_text: str, volatile_journal: bool) -> Optional[bool]:
    if journal_tail and _CLEAN_SHUTDOWN_RE.search(journal_tail):
        return True
    if wtmp_text and _WTMP_SHUTDOWN_RE.search(wtmp_text):
        return True
    if volatile_journal:
        return None
    if journal_tail:
        return False
    return None


def parse_windows_events_xml(xml_text: str) -> list[dict]:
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
    if not events:
        return None
    for ev in events:
        eid = int(ev.get("id", -1))
        if eid in (41, 6008, 1001):
            return False
    for ev in events:
        if int(ev.get("id", -1)) in (1074, 6006):
            return True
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
            if len(boots_list) >= 2:
                prev_boot_id = boots_list[-2].get("boot_id")
                volatile_journal = False
            sources.append(_source("journal_boots", "ok", boots_list, content_type="json", byte_size=len(jboots_out)))
        except json.JSONDecodeError:
            sources.append(_source("journal_boots", "ok", jboots_out, byte_size=len(jboots_out)))
    else:
        note = "Persistent journald not enabled" if volatile_journal else jboots_err.strip()
        sources.append(_source("journal_boots", "unavailable", None, note=note))

    rc, wtmp_out, wtmp_err = _run_cmd(["last", "-x", "-n", "6", "shutdown", "reboot"])
    if rc == 0:
        sources.append(_source("wtmp_reboots", "ok", wtmp_out, byte_size=len(wtmp_out)))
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
        for fallback in (Path("/var/log/kern.log.1"), Path("/var/log/syslog.1")):
            if fallback.exists():
                fst, ftxt = _read_text_file(fallback)
                if fst == "ok":
                    txt, sz, trunc = _truncate_text(ftxt)
                    sources.append(_source("syslog_fallback", "ok", txt, truncated=trunc, note=str(fallback), byte_size=sz))
                    break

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
            entries = sorted(pstore_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:MAX_PSTORE_FILES]
            payload = {}
            total_sz = 0
            for entry in entries:
                try:
                    raw = entry.read_bytes()[:MAX_SOURCE_BYTES]
                    payload[entry.name] = raw.decode("utf-8", errors="replace")
                    total_sz += len(raw)
                except PermissionError:
                    sources.append(_source("pstore", "permission_denied", None, note=f"Cannot read {entry.name}"))
                    payload = None
                    break
            if payload is not None:
                sources.append(_source("pstore", "ok", payload, content_type="json", byte_size=total_sz))
        except PermissionError:
            sources.append(_source("pstore", "permission_denied", None, note="Requires root to list /sys/fs/pstore"))
    else:
        sources.append(_source("pstore", "unavailable", None, note="/sys/fs/pstore absent"))

    # ACPI BERT
    bert_path = Path("/sys/firmware/acpi/tables/BERT")
    if bert_path.exists():
        try:
            raw = bert_path.read_bytes()[:MAX_BERT_BYTES]
            header = parse_acpi_bert_header(raw)
            header["raw_b64"] = base64.b64encode(raw).decode("ascii")
            sources.append(_source("acpi_bert", "ok", header, content_type="json", byte_size=len(raw)))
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
            hits = [
                {"name": p.name, "size": p.stat().st_size}
                for p in sorted(efi_dir.glob("dump-type*"))
            ]
            sources.append(_source("efi_crash_vars", "ok", hits, content_type="json", byte_size=len(json.dumps(hits))))
        except PermissionError:
            sources.append(_source("efi_crash_vars", "permission_denied", None, note="Cannot read efivars"))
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
                sources.append(_source("coredumps_meta", "ok", "\n".join(names), byte_size=len("\n".join(names))))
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
        "os_clean_shutdown": infer_linux_clean_shutdown(journal_prev_tail, wtmp_out, volatile_journal),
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
```

- [ ] **Step 4: Run tests to verify pass**

Run: `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v tests/unit/modules/test_boot_collectors.py`
Expected: PASS (4/4).

- [ ] **Step 5: Commit**

```bash
git add backend/modules/diagnostic/boot/collectors.py tests/unit/modules/test_boot_collectors.py
git commit -m "feat(diagnostic): add Linux and Windows boot/firmware evidence collectors"
```

---

### Task 5: Secret-Redacting ZIP Exporter (`exporter.py`)

**Files:**
- Create: `backend/modules/diagnostic/boot/exporter.py`
- Test: `tests/unit/modules/test_boot_exporter.py`

**Interfaces:**
- Produces:
  - `redact_secrets(text: str) -> str`
  - `build_export_filename(report: dict) -> str`
  - `build_diagnostic_zip(report: dict, evidence: dict, state_snapshot: Optional[dict] = None) -> bytes`

- [ ] **Step 1: Write the failing test**

Create `tests/unit/modules/test_boot_exporter.py`:

```python
import io
import json
import zipfile
from backend.modules.diagnostic.boot.exporter import (
    build_diagnostic_zip,
    build_export_filename,
    redact_secrets,
)


def test_redact_secrets_scrubs_psk_passwords_and_bearer_tokens():
    sample = "wpa_passphrase=supersecret\npsk=123456\npassword=\"hunter2\"\nAuthorization: Bearer abc.def.ghi"
    cleaned = redact_secrets(sample)
    assert "supersecret" not in cleaned
    assert "123456" not in cleaned
    assert "hunter2" not in cleaned
    assert "abc.def.ghi" not in cleaned
    assert "[REDACTED]" in cleaned


def test_build_diagnostic_zip_contains_expected_entries_and_redacts():
    report = {
        "status": "unclean_os",
        "boot_id": "abcdef1234567890",
        "summary": "Sudden power loss",
        "findings": [{"rule_id": "sudden_power_loss", "severity": "critical", "confidence": 0.85, "title": "Sudden Power Loss", "summary": "Lost power", "suggested_action": "Check PSU"}],
        "sources": [{"name": "journal_prev_errors", "status": "ok", "byte_size": 30, "truncated": False, "note": ""}],
        "dmi_bios": {"product_name": "HP Omni 10"},
        "power_snapshot": {"capacity": 5},
    }
    evidence = {
        "sources": [
            {"name": "journal_prev_errors", "status": "ok", "content_type": "text", "data": "psk=mysecretkey\nKernel panic"},
            {"name": "pstore", "status": "ok", "content_type": "json", "data": {"dmesg-ramoops-0": "oops trace"}},
            {"name": "acpi_bert", "status": "ok", "content_type": "json", "data": {"signature": "BERT", "raw_data_length": 0, "raw_b64": "QkVSVA=="}},
        ]
    }
    blob = build_diagnostic_zip(report, evidence, {"active_session": {"session_id": "s1"}})
    assert build_export_filename(report).startswith("nemo-boot-diag-abcdef12-")
    with zipfile.ZipFile(io.BytesIO(blob), "r") as zf:
        names = set(zf.namelist())
        assert "summary.txt" in names
        assert "report.json" in names
        assert "sources/journal_prev_errors.txt" in names
        assert "sources/pstore/dmesg-ramoops-0" in names
        assert "sources/acpi_BERT.bin" in names
        assert "sources/acpi_bert_header.json" in names
        assert "sources/boot_session.json" in names
        assert "mysecretkey" not in zf.read("sources/journal_prev_errors.txt").decode("utf-8")
        assert json.loads(zf.read("report.json"))["status"] == "unclean_os"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v tests/unit/modules/test_boot_exporter.py`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement `backend/modules/diagnostic/boot/exporter.py`**

```python
"""Build secret-redacted diagnostic ZIP archives in memory."""

import base64
import io
import json
import re
import zipfile
from datetime import datetime, timezone
from typing import Optional

_SECRET_PATTERNS = (
    (re.compile(r"(?i)(wpa_passphrase|passphrase|psk|password)\s*=\s*(?:\"[^\"]*\"|'[^']*'|\S+)"), r"\1=[REDACTED]"),
    (re.compile(r"(?i)(Authorization:\s*Bearer\s+)[A-Za-z0-9._\-]+"), r"\1[REDACTED]"),
)


def redact_secrets(text: str) -> str:
    out = text
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def build_export_filename(report: dict) -> str:
    boot_short = re.sub(r"[^a-zA-Z0-9_-]", "", str(report.get("boot_id") or "unknown"))[:8] or "unknown"
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"nemo-boot-diag-{boot_short}-{ts}.zip"


def _format_summary(report: dict) -> str:
    lines = [
        "NemoHeadUnit-Wireless — Boot & Crash Diagnostic Report",
        "=" * 56,
        f"Status       : {report.get('status', 'unknown')}",
        f"Should Alert : {report.get('should_alert', False)}",
        f"Incident ID  : {report.get('incident_id', '')}",
        f"Boot ID      : {report.get('boot_id', '')}",
        f"Collected At : {report.get('collected_at', '')}",
        f"Helper Used  : {report.get('privileged_helper_used', False)}",
        f"Summary      : {report.get('summary', '')}",
        "",
        "DMI / BIOS:",
    ]
    for k, v in (report.get("dmi_bios") or {}).items():
        lines.append(f"  {k}: {v}")
    lines.append("")
    lines.append("Power Snapshot:")
    for k, v in (report.get("power_snapshot") or {}).items():
        lines.append(f"  {k}: {v}")
    lines.append("")
    lines.append("Findings:")
    for f in report.get("findings") or []:
        lines.append(f"  [{str(f.get('severity', '')).upper()}] {f.get('title')} (confidence={f.get('confidence')})")
        lines.append(f"    {f.get('summary')}")
        lines.append(f"    Action: {f.get('suggested_action')}")
    lines.append("")
    lines.append("Source Collection Status:")
    for s in report.get("sources") or []:
        trunc = " [TRUNCATED]" if s.get("truncated") else ""
        note = f" — {s['note']}" if s.get("note") else ""
        lines.append(f"  {s.get('name')}: {s.get('status')} ({s.get('byte_size', 0)}B){trunc}{note}")
    return "\n".join(lines) + "\n"


def build_diagnostic_zip(report: dict, evidence: dict, state_snapshot: Optional[dict] = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("summary.txt", redact_secrets(_format_summary(report)))
        zf.writestr("report.json", redact_secrets(json.dumps(report, indent=2)))

        if state_snapshot is not None:
            zf.writestr("sources/boot_session.json", redact_secrets(json.dumps(state_snapshot, indent=2)))

        for src in evidence.get("sources", []) if isinstance(evidence, dict) else []:
            name = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(src.get("name") or "source"))
            data = src.get("data")
            if data is None:
                continue
            if name == "pstore" and isinstance(data, dict):
                for fname, body in data.items():
                    safe_fname = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(fname))
                    zf.writestr(f"sources/pstore/{safe_fname}", redact_secrets(str(body)))
            elif name == "acpi_bert" and isinstance(data, dict):
                header = {k: v for k, v in data.items() if k != "raw_b64"}
                zf.writestr("sources/acpi_bert_header.json", json.dumps(header, indent=2))
                raw_b64 = data.get("raw_b64")
                if isinstance(raw_b64, str) and raw_b64:
                    try:
                        zf.writestr("sources/acpi_BERT.bin", base64.b64decode(raw_b64))
                    except Exception:
                        pass
            elif src.get("content_type") == "json" or isinstance(data, (dict, list)):
                zf.writestr(f"sources/{name}.json", redact_secrets(json.dumps(data, indent=2)))
            else:
                zf.writestr(f"sources/{name}.txt", redact_secrets(str(data)))
    return buf.getvalue()
```

- [ ] **Step 4: Run tests to verify pass**

Run: `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v tests/unit/modules/test_boot_exporter.py`
Expected: PASS (2/2).

- [ ] **Step 5: Commit**

```bash
git add backend/modules/diagnostic/boot/exporter.py tests/unit/modules/test_boot_exporter.py
git commit -m "feat(diagnostic): add secret-redacted diagnostic ZIP exporter"
```

---

### Task 6: Privileged Read-Only Linux D-Bus Helper (`org.nemo.BootDiag`)

**Files:**
- Create: `services/linux/boot_diag_service/boot_diag_service.py`
- Create: `services/linux/boot_diag_service/org.nemo.BootDiag.conf`
- Create: `services/linux/boot_diag_service/org.nemo.BootDiag.dbus-service`
- Create: `services/linux/boot_diag_service/org.nemo.BootDiag.policy`
- Create: `services/linux/boot_diag_service/org.nemo.BootDiag.service`
- Create: `services/linux/boot_diag_service/install.sh`
- Test: `tests/unit/modules/test_boot_diag_service.py`

**Interfaces:**
- Exposes D-Bus `org.nemo.BootDiag` at `/org/nemo/BootDiag`, interface `org.nemo.BootDiag`:
  - `CollectBootEvidence() -> s` (JSON string, zero arguments, strictly read-only, 256 KB per source, 2 MB total payload cap).
- Polkit action: `org.nemo.bootdiag.collect`.

- [ ] **Step 1: Write the failing test**

Create `tests/unit/modules/test_boot_diag_service.py`:

```python
import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch
import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Linux-only D-Bus service")

SVC_PATH = Path(__file__).resolve().parents[3] / "services" / "linux" / "boot_diag_service" / "boot_diag_service.py"


def _load_service_module():
    spec = importlib.util.spec_from_file_location("boot_diag_service", SVC_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_service_collect_is_zero_arg_capped_json():
    mod = _load_service_module()
    assert mod.BUS_NAME == "org.nemo.BootDiag"
    assert mod.OBJECT_PATH == "/org/nemo/BootDiag"
    assert mod.MAX_SOURCE_BYTES == 262_144
    assert mod.MAX_TOTAL_BYTES == 2 * 1024 * 1024
    raw = mod.collect_boot_evidence_json()
    parsed = json.loads(raw)
    assert parsed["platform"] == "linux"
    assert len(raw.encode("utf-8")) <= mod.MAX_TOTAL_BYTES
```

- [ ] **Step 2: Run test to verify it fails**

Run: `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v tests/unit/modules/test_boot_diag_service.py`
Expected: FAIL with `FileNotFoundError` / missing module.

- [ ] **Step 3: Create `services/linux/boot_diag_service/` files**

Create `services/linux/boot_diag_service/boot_diag_service.py` (self-contained, stdlib + optional `dbus-python`/`GLib` only imported when starting daemon so unit tests run cleanly without system D-Bus):

```python
#!/usr/bin/env python3
"""
boot_diag_service.py — Read-only D-Bus system service for privileged boot/firmware diagnostics.

Self-contained (stdlib + dbus-python + GLib only; zero imports from writable user dirs).
Exposes org.nemo.BootDiag / /org/nemo/BootDiag / CollectBootEvidence() -> s.
"""

import base64
import json
import logging
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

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

_CLEAN_SHUTDOWN_RE = re.compile(r"Reached target.*(Shutdown|Power-Off|Reboot)|System is (powering down|rebooting)", re.IGNORECASE)
_WTMP_SHUTDOWN_RE = re.compile(r"^shutdown\s+system down", re.MULTILINE)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _truncate_text(text: str, limit: int = MAX_SOURCE_BYTES) -> tuple[str, int, bool]:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return text, len(raw), False
    return raw[-limit:].decode("utf-8", errors="ignore"), len(raw), True


def _source(name: str, status: str, data=None, content_type: str = "text", note: str = "", truncated: bool = False, byte_size: int = 0) -> dict:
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


def _run_cmd(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return res.returncode, res.stdout, res.stderr
    except FileNotFoundError:
        return 127, "", f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except OSError as exc:
        return 1, "", str(exc)


def _parse_bert(raw: bytes) -> dict:
    if len(raw) < 48:
        return {"signature": "", "length": len(raw), "raw_data_length": 0, "raw_data_offset": 0}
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


def collect_boot_evidence() -> dict:
    sources: list[dict] = []
    st, boot_id = _read_text(Path("/proc/sys/kernel/random/boot_id"))
    boot_id = boot_id if st == "ok" and boot_id else "unknown"
    sources.append(_source("boot_id", st, boot_id, byte_size=len(boot_id)))

    volatile_journal = not Path("/var/log/journal").exists()
    prev_boot_id = None
    rc, jboots_out, jboots_err = _run_cmd(["journalctl", "--list-boots", "--output=json", "--no-pager"])
    if rc == 0 and jboots_out.strip():
        try:
            boots_list = json.loads(jboots_out)
            if len(boots_list) >= 2:
                prev_boot_id = boots_list[-2].get("boot_id")
                volatile_journal = False
            sources.append(_source("journal_boots", "ok", boots_list, content_type="json", byte_size=len(jboots_out)))
        except json.JSONDecodeError:
            sources.append(_source("journal_boots", "ok", jboots_out, byte_size=len(jboots_out)))
    else:
        note = "Persistent journald not enabled" if volatile_journal else jboots_err.strip()
        sources.append(_source("journal_boots", "unavailable", None, note=note))

    rc, wtmp_out, wtmp_err = _run_cmd(["last", "-x", "-n", "6", "shutdown", "reboot"])
    sources.append(_source("wtmp_reboots", "ok", wtmp_out, byte_size=len(wtmp_out)) if rc == 0 else _source("wtmp_reboots", "unavailable", None, note=wtmp_err.strip()))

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
        for fb in (Path("/var/log/kern.log.1"), Path("/var/log/syslog.1")):
            if fb.exists():
                fst, ftxt = _read_text(fb)
                if fst == "ok":
                    txt, sz, trunc = _truncate_text(ftxt)
                    sources.append(_source("syslog_fallback", "ok", txt, truncated=trunc, note=str(fb), byte_size=sz))
                    break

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
            payload, total_sz = {}, 0
            for entry in sorted(pstore_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:MAX_PSTORE_FILES]:
                raw = entry.read_bytes()[:MAX_SOURCE_BYTES]
                payload[entry.name] = raw.decode("utf-8", errors="replace")
                total_sz += len(raw)
            sources.append(_source("pstore", "ok", payload, content_type="json", byte_size=total_sz))
        except OSError as exc:
            sources.append(_source("pstore", "error", None, note=str(exc)))
    else:
        sources.append(_source("pstore", "unavailable", None, note="/sys/fs/pstore absent"))

    bert_path = Path("/sys/firmware/acpi/tables/BERT")
    if bert_path.exists():
        try:
            raw = bert_path.read_bytes()[:MAX_BERT_BYTES]
            sources.append(_source("acpi_bert", "ok", _parse_bert(raw), content_type="json", byte_size=len(raw)))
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

    clean: bool | None
    if journal_prev_tail and _CLEAN_SHUTDOWN_RE.search(journal_prev_tail):
        clean = True
    elif wtmp_out and _WTMP_SHUTDOWN_RE.search(wtmp_out):
        clean = True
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
        largest = max((s for s in bundle["sources"] if isinstance(s.get("data"), str)), key=lambda s: len(s["data"]), default=None)
        if not largest:
            break
        largest["data"] = largest["data"][len(largest["data"]) // 2:]
        largest["truncated"] = True
        largest["note"] = "Trimmed to enforce 2MB IPC payload limit"
        encoded = json.dumps(bundle)
    return encoded


def main() -> None:
    import dbus
    import dbus.mainloop.glib
    import dbus.service
    from gi.repository import GLib

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    bus_name = dbus.service.BusName(BUS_NAME, bus)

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
            if sender and not _authorize(sender):
                raise dbus.exceptions.DBusException(
                    "Not authorized for org.nemo.bootdiag.collect",
                    name="org.nemo.BootDiag.Error.AccessDenied",
                )
            return collect_boot_evidence_json()

    BootDiagService(bus, OBJECT_PATH)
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
```

Create `services/linux/boot_diag_service/org.nemo.BootDiag.conf`:

```xml
<!DOCTYPE busconfig PUBLIC
  "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
  "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <policy user="root">
    <allow own="org.nemo.BootDiag"/>
    <allow send_destination="org.nemo.BootDiag"/>
    <allow receive_sender="org.nemo.BootDiag"/>
    <allow send_destination="org.freedesktop.PolicyKit1"
           send_interface="org.freedesktop.PolicyKit1.Authority"
           send_member="CheckAuthorization"/>
    <allow receive_sender="org.freedesktop.PolicyKit1"/>
  </policy>
  <policy context="default">
    <allow send_destination="org.nemo.BootDiag"/>
    <allow receive_sender="org.nemo.BootDiag"/>
  </policy>
</busconfig>
```

Create `services/linux/boot_diag_service/org.nemo.BootDiag.dbus-service`:

```ini
[D-BUS Service]
Name=org.nemo.BootDiag
Exec=/opt/nemo-headunit/env/bin/python /opt/nemo-headunit/services/linux/boot_diag_service/boot_diag_service.py
User=root
SystemdService=org.nemo.BootDiag.service
```

Create `services/linux/boot_diag_service/org.nemo.BootDiag.policy`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<policyconfig>
  <vendor>NemoHeadUnit</vendor>
  <action id="org.nemo.bootdiag.collect">
    <description>Collect read-only boot and firmware diagnostic evidence</description>
    <message>Authentication is required to read boot and firmware logs.</message>
    <defaults>
      <allow_any>yes</allow_any>
      <allow_inactive>yes</allow_inactive>
      <allow_active>yes</allow_active>
    </defaults>
  </action>
</policyconfig>
```

Create `services/linux/boot_diag_service/org.nemo.BootDiag.service`:

```ini
[Unit]
Description=NemoHeadUnit Read-Only Boot & Firmware Diagnostic Service
After=dbus.service polkit.service
Requires=dbus.service

[Service]
Type=dbus
BusName=org.nemo.BootDiag
User=root
Group=root
ExecStart=/opt/nemo-headunit/env/bin/python /opt/nemo-headunit/services/linux/boot_diag_service/boot_diag_service.py
Restart=on-failure
RestartSec=3
TimeoutStopSec=10
StandardOutput=journal
StandardError=journal
SyslogIdentifier=boot-diag-service
Environment=PYTHONUNBUFFERED=1
Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
Environment=DBUS_SYSTEM_BUS_ADDRESS=unix:path=/run/dbus/system_bus_socket

[Install]
WantedBy=multi-user.target
```

Create `services/linux/boot_diag_service/install.sh` (executable):

```bash
#!/bin/bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${1:-/opt/nemo-headunit/env/bin/python}"

chmod 700 "${SCRIPT_DIR}/boot_diag_service.py"
cp "${SCRIPT_DIR}/org.nemo.BootDiag.conf" /etc/dbus-1/system.d/org.nemo.BootDiag.conf
cp "${SCRIPT_DIR}/org.nemo.BootDiag.dbus-service" /usr/share/dbus-1/system-services/org.nemo.BootDiag.service
cp "${SCRIPT_DIR}/org.nemo.BootDiag.policy" /usr/share/polkit-1/actions/org.nemo.BootDiag.policy
sed "s|/opt/nemo-headunit/env/bin/python /opt/nemo-headunit/services/linux/boot_diag_service/boot_diag_service.py|${PYTHON_BIN} ${SCRIPT_DIR}/boot_diag_service.py|" \
    "${SCRIPT_DIR}/org.nemo.BootDiag.service" > /etc/systemd/system/org.nemo.BootDiag.service

systemctl daemon-reload
systemctl reload dbus || true
systemctl restart polkit || true
systemctl enable --now org.nemo.BootDiag.service
```

- [ ] **Step 4: Run test to verify pass**

Run: `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v tests/unit/modules/test_boot_diag_service.py`
Expected: PASS (1/1).

- [ ] **Step 5: Commit**

```bash
chmod +x services/linux/boot_diag_service/install.sh
git add services/linux/boot_diag_service/ tests/unit/modules/test_boot_diag_service.py
git commit -m "feat(linux): add read-only org.nemo.BootDiag D-Bus service"
```

---

### Task 7: Extend `DiagnosticModule` with Boot Diagnostic API & Startup Scan

**Files:**
- Modify: `backend/modules/diagnostic/main.py`
- Modify: `tests/test_diagnostic_module.py`

**Interfaces:**
- Config keys added: `boot_diag_enabled` (`bool`, `True`), `boot_modal_timeout_sec` (`int`, `20`, `5–120`), `boot_diag_use_privileged_helper` (`bool`, `True`).
- REST endpoints added (under `/api/diagnostic`):
  - `GET /boot/report` → `{ready, should_alert, dismissed, incident_id, timeout_sec, report}`
  - `POST /boot/dismiss` → body `{"incident_id": "..."}` → `{status: "ok", dismissed: true, incident_id}`
  - `POST /boot/rescan` → `202` `{status: "started"}` or `409` `{status: "busy"}`
  - `GET /boot/export.zip` → `application/zip` attachment (`409` if scan not finished)
- Bus topics: `diagnostic.boot_report_ready`, `diagnostic.boot_report_dismissed`.
- WebSocket messages on `/api/diagnostic/ws`: `initial_status.boot_report`, `boot_report_ready`, `boot_report_dismissed`.

- [ ] **Step 1: Write failing tests in `tests/test_diagnostic_module.py`**

Append to `tests/test_diagnostic_module.py`:

```python
    async def test_boot_report_dismiss_and_export_routes(self):
        import io, json, tempfile, zipfile
        from aiohttp.test_utils import make_mocked_request
        from unittest.mock import MagicMock

        with tempfile.TemporaryDirectory() as tmp, \
             patch("shared.base_module.BusClient"), \
             patch("backend.modules.diagnostic.boot.sentinel.get_user_config_dir", return_value=__import__("pathlib").Path(tmp)):
            module = DiagnosticModule()
            module.publish = MagicMock()
            fake_ev = {
                "platform": "linux",
                "boot_id": "boot-abc123",
                "previous_boot_id": "boot-prev",
                "collected_at": "2026-12-30T16:00:00Z",
                "privileged_helper_used": False,
                "os_clean_shutdown": False,
                "dmi_bios": {},
                "power_snapshot": {},
                "sources": [],
            }
            with patch("backend.modules.diagnostic.main.collect_evidence", return_value=fake_ev):
                await module._execute_boot_scan()

            resp = await module._handle_get_boot_report(make_mocked_request("GET", "/boot/report"))
            body = json.loads(resp.body)
            assert body["ready"] is True
            assert body["should_alert"] is True
            assert body["dismissed"] is False
            inc = body["incident_id"]

            dreq = make_mocked_request("POST", "/boot/dismiss")
            dreq.json = AsyncMock(return_value={"incident_id": inc})
            dresp = await module._handle_post_boot_dismiss(dreq)
            assert dresp.status == 200
            module.publish.assert_any_call("diagnostic.boot_report_dismissed", {"incident_id": inc})

            resp2 = await module._handle_get_boot_report(make_mocked_request("GET", "/boot/report"))
            assert json.loads(resp2.body)["dismissed"] is True

            zresp = await module._handle_get_boot_export_zip(make_mocked_request("GET", "/boot/export.zip"))
            assert zresp.status == 200
            assert zresp.content_type == "application/zip"
            with zipfile.ZipFile(io.BytesIO(zresp.body)) as zf:
                assert "summary.txt" in zf.namelist()
                assert "report.json" in zf.namelist()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v tests/test_diagnostic_module.py`
Expected: FAIL with `AttributeError: 'DiagnosticModule' object has no attribute '_execute_boot_scan'`.

- [ ] **Step 3: Update `backend/modules/diagnostic/main.py`**

Add imports near line 20:

```python
from modules.diagnostic.boot.analyzer import analyze
from modules.diagnostic.boot.collectors import collect_evidence
from modules.diagnostic.boot.exporter import build_diagnostic_zip, build_export_filename
from modules.diagnostic.boot.sentinel import dismiss_incident, load_state, record_boot_summary
```

In `DiagnosticModule.__init__`:

```python
        self._boot_report: Optional[dict] = None
        self._boot_evidence: Optional[dict] = None
        self._boot_scan_task: Optional[asyncio.Task] = None
```

Extend `get_default_config()` and `get_schema()`:

```python
            "boot_diag_enabled": True,
            "boot_modal_timeout_sec": 20,
            "boot_diag_use_privileged_helper": True,
```

```python
            "boot_diag_enabled": field_bool(default=True),
            "boot_modal_timeout_sec": field_int(default=20, min=5, max=120),
            "boot_diag_use_privileged_helper": field_bool(default=True),
```

In `setup()`, register routes and kick off non-blocking startup scan:

```python
        self.add_http_route("GET", "/boot/report", self._handle_get_boot_report)
        self.add_http_route("POST", "/boot/dismiss", self._handle_post_boot_dismiss)
        self.add_http_route("POST", "/boot/rescan", self._handle_post_boot_rescan)
        self.add_http_route("GET", "/boot/export.zip", self._handle_get_boot_export_zip)

        if self.config.get("boot_diag_enabled", True):
            self._boot_scan_task = asyncio.create_task(self._execute_boot_scan())
```

In `teardown()`, cancel `self._boot_scan_task` if running.

Add methods to `DiagnosticModule`:

```python
    def _build_boot_report_payload(self) -> dict:
        timeout_sec = int(self.config.get("boot_modal_timeout_sec", 20))
        if self._boot_report is None:
            return {"ready": False, "timeout_sec": timeout_sec}
        state = load_state()
        inc_id = self._boot_report.get("incident_id", "")
        dismissed = inc_id in state.get("dismissed_incident_ids", [])
        return {
            "ready": True,
            "should_alert": bool(self._boot_report.get("should_alert", False)),
            "dismissed": dismissed,
            "incident_id": inc_id,
            "timeout_sec": timeout_sec,
            "report": self._boot_report,
        }

    async def _execute_boot_scan(self) -> None:
        try:
            use_helper = bool(self.config.get("boot_diag_use_privileged_helper", True))
            evidence = await asyncio.to_thread(collect_evidence, use_helper)
            state = load_state()
            last_session = state.get("last_session")
            report = analyze(evidence, last_session, state.get("recent_boots", []))

            history_key = (
                evidence.get("previous_boot_id")
                or (last_session.get("boot_id") if isinstance(last_session, dict) else None)
                or report["boot_id"]
            )
            record_boot_summary(
                str(history_key),
                report["os_clean_shutdown"],
                report["app_clean_exit"],
                report["status"],
            )

            self._boot_evidence = evidence
            self._boot_report = report
            payload = self._build_boot_report_payload()
            self.publish("diagnostic.boot_report_ready", payload)
            await self._broadcast_ws({"type": "boot_report_ready", **payload})
            self.log.info(
                f"Boot diagnostic scan complete: status={report['status']} should_alert={report['should_alert']} helper={report['privileged_helper_used']}"
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.log.error(f"Boot diagnostic scan failed: {exc}", exc_info=True)

    async def _handle_get_boot_report(self, request: web.Request) -> web.Response:
        return web.json_response(self._build_boot_report_payload())

    async def _handle_post_boot_dismiss(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"status": "error", "message": "Invalid JSON"}, status=400)
        incident_id = str(body.get("incident_id") or "").strip()
        if not incident_id:
            return web.json_response({"status": "error", "message": "Missing incident_id"}, status=400)
        dismiss_incident(incident_id)
        event = {"incident_id": incident_id}
        self.publish("diagnostic.boot_report_dismissed", event)
        await self._broadcast_ws({"type": "boot_report_dismissed", **event})
        return web.json_response({"status": "ok", "dismissed": True, "incident_id": incident_id})

    async def _handle_post_boot_rescan(self, request: web.Request) -> web.Response:
        if self._boot_scan_task and not self._boot_scan_task.done():
            return web.json_response({"status": "busy"}, status=409)
        self._boot_scan_task = asyncio.create_task(self._execute_boot_scan())
        return web.json_response({"status": "started"}, status=202)

    async def _handle_get_boot_export_zip(self, request: web.Request) -> web.Response:
        if self._boot_report is None or self._boot_evidence is None:
            return web.json_response({"status": "error", "message": "Boot diagnostic scan not ready"}, status=409)
        state = load_state()
        zip_bytes = await asyncio.to_thread(build_diagnostic_zip, self._boot_report, self._boot_evidence, state)
        filename = build_export_filename(self._boot_report)
        return web.Response(
            body=zip_bytes,
            content_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
```

In `_handle_ws`, include `"boot_report": self._build_boot_report_payload()` inside the `initial_status` JSON message.

- [ ] **Step 4: Run tests to verify pass**

Run: `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v tests/test_diagnostic_module.py`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/modules/diagnostic/main.py tests/test_diagnostic_module.py
git commit -m "feat(diagnostic): expose boot diagnostic REST routes, bus events, and WS sync"
```

---

### Task 8: Qt6 Startup Modal, Diagnostics Drawer Card & Bridge Wiring

**Files:**
- Create: `backend/modules/qt6_gui/ui/boot_diagnostic_modal.py`
- Modify: `backend/modules/qt6_gui/ui/drawers/diagnostics_drawer.py`
- Modify: `backend/modules/qt6_gui/ui/main_window.py`
- Modify: `backend/modules/qt6_gui/main.py`
- Test: `tests/unit/modules/test_boot_diagnostic_modal.py`

**Interfaces:**
- `BootDiagnosticModalWidget(parent=None)`:
  - Signals: `dismiss_requested(str)`, `export_requested()`
  - Methods: `show_report(payload: dict, auto_dismiss: bool = True)`, `pause_countdown()`, `hide_for_incident(incident_id: str)`
- `DiagnosticsDrawerWidget`:
  - Signal: `view_boot_report_requested()`
  - Method: `update_boot_health(payload: dict)`

- [ ] **Step 1: Write the failing Qt6 offscreen test**

Create `tests/unit/modules/test_boot_diagnostic_modal.py`:

```python
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtWidgets import QApplication
from backend.modules.qt6_gui.ui.boot_diagnostic_modal import BootDiagnosticModalWidget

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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v tests/unit/modules/test_boot_diagnostic_modal.py`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement `boot_diagnostic_modal.py` and wire `diagnostics_drawer.py`, `main_window.py`, `qt6_gui/main.py`**

Create `backend/modules/qt6_gui/ui/boot_diagnostic_modal.py`:

```python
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
        self.details_panel.setMinimumHeight(140)
        self.details_panel.setMaximumHeight(220)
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
        severity = (top or {}).get("severity", "info")
        if severity == "critical":
            self.severity_badge.setText("CRITICAL")
            self.severity_badge.setStyleSheet("background-color: #f85149; color: #ffffff; font-weight: 800; font-size: 11px; padding: 4px 8px; border-radius: 6px;")
        elif severity == "warning":
            self.severity_badge.setText("WARNING")
            self.severity_badge.setStyleSheet("background-color: #d29922; color: #0d1117; font-weight: 800; font-size: 11px; padding: 4px 8px; border-radius: 6px;")
        else:
            self.severity_badge.setText("HEALTHY")
            self.severity_badge.setStyleSheet("background-color: #3fb950; color: #0d1117; font-weight: 800; font-size: 11px; padding: 4px 8px; border-radius: 6px;")

        conf_pct = f" ({int(round(float(top['confidence']) * 100))}%)" if top and "confidence" in top else ""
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
```

In `backend/modules/qt6_gui/ui/drawers/diagnostics_drawer.py`:
- Add signals `view_boot_report_requested = pyqtSignal()`, `boot_rescan_requested = pyqtSignal()`, `boot_export_requested = pyqtSignal()`.
- Insert a compact **"🩺 Last Boot / Shutdown Health"** `QFrame` right above `audio_group` with `self.boot_status_badge`, `self.boot_summary_label`, `self.btn_boot_view` ("View Report"), `self.btn_boot_rescan` ("Rescan"), `self.btn_boot_export` ("Export ZIP").
- Add `update_boot_health(self, payload: dict)` updating badge color (`#3fb950` clean, `#d29922` warning/unclean_app, `#f85149` critical/unclean_os, `#8b949e` scanning), unacknowledged `●` marker when `should_alert and not dismissed`, and summary text.

In `backend/modules/qt6_gui/ui/main_window.py`:
- Import `BootDiagnosticModalWidget` and instantiate `self.boot_diag_modal = BootDiagnosticModalWidget(self.central_widget)`.
- Add `self.boot_diag_modal.setGeometry(0, 0, w, h)` in `resizeEvent()`.
- Connect `self.diagnostics_drawer.view_boot_report_requested` to reopen `self.boot_diag_modal.show_report(self._last_boot_payload, auto_dismiss=False)`.
- Add `show_boot_diagnostic(self, payload: dict, auto_dismiss: bool = True)` that stores `self._last_boot_payload`, updates `self.diagnostics_drawer.update_boot_health(payload)`, and raises `self.boot_diag_modal` if `auto_dismiss` is False or `(payload.get("should_alert") and not payload.get("dismissed"))`.

In `backend/modules/qt6_gui/main.py`:
- Add `boot_report_ready = pyqtSignal(dict)` and `boot_report_dismissed = pyqtSignal(dict)` (plus `@pyqtSlot(dict)` handlers) on `GuiEventBridge`.
- Wire them with `Qt.ConnectionType.QueuedConnection` and subscribe to `"diagnostic.boot_report_ready"` and `"diagnostic.boot_report_dismissed"`.
- Connect `boot_diag_modal.dismiss_requested` → off-thread `POST http://127.0.0.1:8000/api/diagnostic/boot/dismiss`.
- Connect `boot_diag_modal.export_requested` and `diagnostics_drawer.boot_export_requested` → off-thread `GET /api/diagnostic/boot/export.zip`, writing to `Path.home() / "Downloads"` (fallback `get_user_config_dir() / "exports"`, then `Path(tempfile.gettempdir())`), emitting toast with saved path.
- Connect `diagnostics_drawer.boot_rescan_requested` → off-thread `POST /api/diagnostic/boot/rescan`.
- Spawn one daemon thread in `setup()` (after window creation) that fetches `GET http://127.0.0.1:8000/api/diagnostic/boot/report` and emits `self.bridge.boot_report_ready` if `ready` is `True`.

- [ ] **Step 4: Run tests to verify pass**

Run: `micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v tests/unit/modules/test_boot_diagnostic_modal.py tests/unit/modules/test_main_window_and_viewport.py`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/modules/qt6_gui/ui/boot_diagnostic_modal.py backend/modules/qt6_gui/ui/drawers/diagnostics_drawer.py backend/modules/qt6_gui/ui/main_window.py backend/modules/qt6_gui/main.py tests/unit/modules/test_boot_diagnostic_modal.py
git commit -m "feat(qt6): add startup boot diagnostic modal and drawer health card"
```

---

### Task 9: Web Kiosk Startup Modal & Diagnostics Drawer Card

**Files:**
- Create: `frontend/js/boot_diagnostic.js`
- Modify: `frontend/js/diagnostic.js`
- Modify: `frontend/js/ui_controls.js:1-60`
- Modify: `frontend/index.html`
- Modify: `frontend/css/diagnostic.css`

**Interfaces:**
- `BootDiagnosticController` (`frontend/js/boot_diagnostic.js`):
  - `init()` — fetches `/api/diagnostic/boot/report`, opens WS listener (via `handleEvent(data)` called from `diagnostic.js` or its own lightweight WS sync).
  - `handleEvent(data)` — handles `initial_status` (if `data.boot_report`), `boot_report_ready`, `boot_report_dismissed`.
  - `showModal(payload, autoDismiss = true)`, `renderDrawerCard(containerEl)`.

- [ ] **Step 1: Create `frontend/js/boot_diagnostic.js`**

```javascript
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

        this.bindEvents();
    }

    bindEvents() {
        this.card?.addEventListener('pointerdown', () => this.pauseCountdown());
        this.detailsBtn?.addEventListener('click', () => {
            this.pauseCountdown();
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
            if (this.payload && this.payload.incident_id === data.incident_id) {
                this.payload.dismissed = true;
                this.updateDrawerCard();
            }
        }
    }

    applyPayload(payload, allowAutoShow) {
        this.payload = payload;
        this.updateDrawerCard();
        if (allowAutoShow && payload.should_alert && !payload.dismissed) {
            this.showModal(payload, true);
        }
    }

    showModal(payload, autoDismiss = true) {
        if (!this.modal || !payload?.report) return;
        const report = payload.report;
        const findings = report.findings || [];
        const alerting = findings.filter(f => f.severity === 'critical' || f.severity === 'warning');
        const top = alerting[0] || findings[0] || null;
        this.incidentId = payload.incident_id || report.incident_id || '';

        const sev = top?.severity || 'info';
        if (this.badgeEl) {
            this.badgeEl.textContent = sev === 'critical' ? 'CRITICAL' : (sev === 'warning' ? 'WARNING' : 'HEALTHY');
            this.badgeEl.className = `boot-diag-badge sev-${sev}`;
        }
        const conf = top?.confidence !== undefined ? ` (${Math.round(top.confidence * 100)}%)` : '';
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
        this.totalSec = Math.max(1, Number(payload.timeout_sec || 20));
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
            await fetch('/api/diagnostic/boot/rescan', { method: 'POST' });
        } catch (_err) {}
    }

    exportZip() {
        const a = document.createElement('a');
        a.href = '/api/diagnostic/boot/export.zip';
        a.download = '';
        document.body.appendChild(a);
        a.click();
        a.remove();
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
```

- [ ] **Step 2: Update `frontend/css/diagnostic.css`, `frontend/index.html`, and `frontend/js/diagnostic.js`**

- Append modal & badge CSS rules to `frontend/css/diagnostic.css` (`.boot-diag-scrim`, `.boot-diag-card`, `.boot-diag-badge`, `.sev-critical` `#f85149`, `.sev-warning` `#d29922`, `.sev-ok` `#3fb950`, `.sev-info` `#8b949e`, `.boot-diag-close` 46×46 px, `.boot-diag-details` monospace dark box, `.boot-diag-progress`).
- Add `<div id="boot-diag-modal" class="boot-diag-scrim hidden">...</div>` inside `frontend/index.html`.
- In `frontend/js/ui_controls.js`: import `BootDiagnosticController`, instantiate `this.bootDiag = new BootDiagnosticController()`, call `this.bootDiag.init()` immediately (so startup modal shows without waiting for the drawer to open), and pass it into `new DiagnosticWidget('diagnostics-drawer-content', this.bootDiag)` (also opening `connectWS()` or forwarding `boot_report_ready` / `boot_report_dismissed` from a dedicated lightweight WS connection inside `BootDiagnosticController` when the drawer isn't open).
- In `frontend/js/diagnostic.js`: accept `bootDiag` in constructor, insert the **"🩺 Last Boot / Shutdown Health"** card at the top of `initDOM()` (`#boot-health-badge`, `#boot-health-summary`, `#btn-boot-view`, `#btn-boot-rescan`, `#btn-boot-export`), wire buttons (`showModal(this.bootDiag.payload, false)`, `rescan()`, `exportZip()`), and forward `initial_status`, `boot_report_ready`, and `boot_report_dismissed` WS messages to `this.bootDiag?.handleEvent(data)`.

- [ ] **Step 3: Verify JS syntax and HTML structure**

Run: `node --check frontend/js/boot_diagnostic.js && node --check frontend/js/diagnostic.js`
Expected: Exit code `0` with no syntax errors.

- [ ] **Step 4: Commit**

```bash
git add frontend/js/boot_diagnostic.js frontend/js/diagnostic.js frontend/js/ui_controls.js frontend/index.html frontend/css/diagnostic.css
git commit -m "feat(frontend): add web kiosk boot diagnostic modal and drawer health card"
```

---

### Task 10: Packaging, Docs & Full Verification

**Files:**
- Modify: `packaging/build_deb.sh` (add `boot_diag_service` lines carefully without touching pre-existing edits)
- Modify: `packaging/build_arch.sh` (add `boot_diag_service` lines carefully without touching pre-existing edits)
- Modify: `packaging/postinst`
- Modify: `packaging/prerm`
- Modify: `README.md`

- [ ] **Step 1: Add `org.nemo.BootDiag` staging to `build_deb.sh`, `build_arch.sh`, `postinst`, `prerm`**

- In `build_deb.sh` & `build_arch.sh`, copy `services/linux/boot_diag_service/org.nemo.BootDiag.{service,conf,dbus-service,policy}` alongside `APManager` (installing `.dbus-service` as `org.nemo.BootDiag.service` in `/usr/share/dbus-1/system-services/` and `.policy` as `org.nemo.BootDiag.policy` in `/usr/share/polkit-1/actions/`).
- In `postinst`: `chmod 700 "${APP_DIR}/services/linux/boot_diag_service/boot_diag_service.py"`, `systemctl enable org.nemo.BootDiag.service`, `systemctl restart org.nemo.BootDiag.service || log "WARNING: ..."`.
- In `prerm`: stop/disable `org.nemo.BootDiag.service` on remove and stop on upgrade.
- In `README.md`: document the Startup Boot & Crash Diagnostic feature, `/api/diagnostic/boot/*` routes, and `org.nemo.BootDiag` helper.

- [ ] **Step 2: Run full unit test suite for all touched modules & update graphify**

Run:
```bash
micromamba run -n NemoHeadUnit-Wireless pytest -o addopts="" --strict-markers -v \
  tests/unit/shared/test_paths.py \
  tests/unit/modules/test_boot_sentinel.py \
  tests/unit/modules/test_boot_analyzer.py \
  tests/unit/modules/test_boot_collectors.py \
  tests/unit/modules/test_boot_exporter.py \
  tests/unit/modules/test_boot_diag_service.py \
  tests/unit/modules/test_boot_diagnostic_modal.py \
  tests/test_diagnostic_module.py && graphify update .
```
Expected: All PASS.

- [ ] **Step 3: Mandatory Smoke Test & Live Verification (per `AGENTS.md`)**

1. Start backend (`micromamba run -n NemoHeadUnit-Wireless python backend/main.py`) and inspect startup logs: verify all priority waves boot cleanly with zero warnings/timeouts and confirm `Boot diagnostic scan complete: ...`.
2. Open `http://127.0.0.1:8000/` in browser, verify `GET /api/diagnostic/boot/report`, drawer card, modal countdown/pause/`×`/details, and `GET /api/diagnostic/boot/export.zip`.
3. Inspect backend runtime logs during/after interaction and present findings to user before committing Task 10.

- [ ] **Step 4: Commit (after user confirmation)**

```bash
git add packaging/postinst packaging/prerm README.md
# Stage only boot_diag_service hunks in build_deb.sh / build_arch.sh via git add -p
git commit -m "chore(packaging,docs): install org.nemo.BootDiag service and document boot diagnostics"
```
