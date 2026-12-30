# Startup Boot & Crash Diagnostic Design

**Date:** 2026-12-30
**Status:** Draft (pending user review)
**Approach:** Extend `diagnostic` module + dedicated read-only Linux D-Bus helper (`org.nemo.BootDiag`)

## 1. Goals & Requirements

Provide a cross-platform (Linux & Windows) startup diagnostic feature tailored for tablet/automotive deployments (e.g. HP Omni 10 Bay Trail, Linux kiosk, Windows):

- **UI targets:** Both native Qt6 GUI (`backend/modules/qt6_gui/`) and Web Kiosk (`frontend/`), backed by the same `diagnostic` REST/WebSocket/bus API.
- **Alert triggers:** Display a startup modal when any of the following occurred:
  1. **OS unclean shutdown** (power loss, kernel panic, BSOD, watchdog reset, thermal trip, forced power-off).
  2. **App unclean exit** (previous run never exited cleanly — crash, SIGKILL, OOM kill, unhandled orchestrator error).
  3. **Actionable hardware/firmware/power anomalies** even after a normal OS shutdown (MCE/EDAC/WHEA errors, non-empty ACPI BERT / `pstore` crash records, critical thermal trips, storage I/O faults, battery critical droop), strictly filtered against benign tablet BIOS noise.
- **Analysis & evidence:** Deterministic, offline rule-based classifier producing ranked findings with confidence, plain-English explanation, and suggested check — plus grouped raw evidence exportable as a sanitized `.zip` archive.
- **Privilege model:** Dedicated read-only privileged Linux helper (`services/linux/boot_diag_service/`, `org.nemo.BootDiag`) mirroring `services/linux/ap_manager_service/` (D-Bus + Polkit + systemd), with silent fallback to unprivileged reads when absent. Windows uses stdlib `subprocess` (`wevtutil` / PowerShell) with graceful degradation for admin-only providers.
- **Modal UX:** Touch-friendly overlay with severity badge, verdict, expandable raw details, **Export ZIP**, explicit **`×`** dismiss button, and auto-dismiss countdown (default 20 s) that pauses on any user interaction.
- **Zero new external dependencies:** Stdlib (`asyncio`, `hashlib`, `io`, `json`, `os`, `pathlib`, `re`, `subprocess`, `tempfile`, `zipfile`) plus existing `aiohttp`, `PyQt6`, and `dbus-python` + `gi.repository.GLib` (Linux helper, matching `services/linux/ap_manager_service/`).

### Non-Goals

- No cloud/LLM inference inside the diagnostic pipeline.
- No copying of multi-gigabyte OS crash dumps (`MEMORY.DMP`, systemd coredump blobs) into the `.zip` archive — metadata only.
- No privileged Windows service in this phase (non-admin Windows degrades gracefully and marks restricted sources as `permission_denied`).
- No modifications to `org.nemo.APManager`'s WiFi-only D-Bus surface.

---

## 2. Architecture & Components

```text
backend/shared/
└── paths.py                         # Single source of truth for get_user_config_dir()

backend/main.py                      # Marks session start (Wave 0) and clean exit in _shutdown()

backend/modules/config_manager/
└── main.py                          # Reuses shared.paths.get_user_config_dir()

backend/modules/diagnostic/
├── main.py                          # Adds /api/diagnostic/boot/* routes, config keys, startup scan task
└── boot/
    ├── __init__.py
    ├── sentinel.py                  # Atomic boot_diag_state.json reader/writer (session, dismissals, history)
    ├── collectors.py                # Linux (org.nemo.BootDiag → unprivileged fallback) & Windows collectors
    ├── analyzer.py                  # Pure deterministic rule engine + Bay Trail/tablet noise filter
    └── exporter.py                  # Secret-redacted .zip archive builder

services/linux/boot_diag_service/
├── boot_diag_service.py             # Read-only root D-Bus daemon (org.nemo.BootDiag)
├── org.nemo.BootDiag.conf           # /etc/dbus-1/system.d/ bus policy
├── org.nemo.BootDiag.dbus-service   # /usr/share/dbus-1/system-services/org.nemo.BootDiag.service
├── org.nemo.BootDiag.policy         # /usr/share/polkit-1/actions/org.nemo.BootDiag.policy
├── org.nemo.BootDiag.service        # /etc/systemd/system/org.nemo.BootDiag.service
└── install.sh                       # Standalone installer mirroring ap_manager_service/install.sh

backend/modules/qt6_gui/
├── main.py                          # GuiEventBridge signals + off-thread HTTP fetch/dismiss/export
└── ui/
    ├── boot_diagnostic_modal.py     # BootDiagnosticModalWidget (top-level overlay in MainWindow)
    ├── main_window.py               # Mounts/resizes modal and routes dismiss/export/drawer actions
    └── drawers/diagnostics_drawer.py# "Last Boot / Shutdown Health" card + warning badge

frontend/
├── index.html                       # Boot diagnostic modal markup
├── css/diagnostic.css               # Modal & drawer health card styles (matches existing dark theme)
└── js/
    ├── boot_diagnostic.js           # Poll/WS sync, countdown/pause/dismiss/export logic
    └── diagnostic.js                # Mounts "Last Boot / Shutdown Health" card in drawer
```

### Shared Config Directory Helper (`backend/shared/paths.py`)

Extract `get_user_config_dir()` from `backend/modules/config_manager/main.py` into a pure-stdlib `backend/shared/paths.py` (`NEMO_CONFIG_DIR`, `%APPDATA%\NemoHeadUnit-Wireless` on Windows, `$XDG_CONFIG_HOME` or `~/.config/NemoHeadUnit-Wireless` on Linux). Both `config_manager` and `diagnostic/boot/sentinel.py` import it directly.

---

## 3. Data Flow & Lifecycle

1. **Orchestrator start (`backend/main.py`):** Before launching Wave 0 modules, calls `sentinel.mark_session_started(boot_id)` which shifts prior `active_session` → `last_session` and writes the new `active_session` (`session_id`, `boot_id`, `started_at`, `clean_exit: false`, `exit_reason: null`).
2. **Diagnostic module startup (`DiagnosticModule.setup()`):** If `boot_diag_enabled` is `True`, schedules `_run_boot_diagnostic()` as a background task so priority wave startup never blocks on slow log commands. Heavy I/O runs inside `asyncio.to_thread()`.
3. **Collection (`collectors.py`):** Reads `last_session` from `boot_diag_state.json` (never races with `active_session`), then executes the platform collector (`linux` or `win32`). Returns an `EvidenceBundle` containing:
   - `platform`, `boot_id`, `previous_boot_id`, `collected_at`, `privileged_helper_used`, `dmi_bios`, `power_snapshot`
   - `os_clean_shutdown`: `True | False | None` (`None` when logs are volatile or unavailable)
   - `sources`: list of `{name, status, byte_size, truncated, note, content_type, data}` where `status` is one of `ok | unavailable | permission_denied | error | skipped`
4. **Analysis (`analyzer.py`):** Pure function `analyze(evidence: dict, last_session: Optional[dict], recent_boots: list[dict]) -> BootReport`. Produces ranked findings, `status`, `should_alert`, and deterministic `incident_id`. After analysis, `DiagnosticModule` records/updates the evaluated previous-boot summary in `recent_boots` (keyed by `previous_boot_id` or `last_session.boot_id` when available, else `boot_id`, capped at 10).
5. **Notification:** Stores the latest `BootReport` and cached raw evidence in memory on `DiagnosticModule`. Publishes `diagnostic.boot_report_ready` on the message bus and broadcasts `{"type": "boot_report_ready", ...}` on `/api/diagnostic/ws`.
6. **UI startup sync:** Both `qt6_gui` and `frontend/` listen for push events **and** issue one `GET /api/diagnostic/boot/report` request on startup/load (eliminating startup ordering races).
7. **Dismissal:**
   - Explicit **`×`** button calls `POST /api/diagnostic/boot/dismiss` with `{"incident_id": ...}`, persists the ID in `dismissed_incident_ids` (capped at 20), publishes `diagnostic.boot_report_dismissed`, and echoes it over `/api/diagnostic/ws` so both UIs close in sync.
   - Auto-dismiss timeout hides the modal **for the current app run only** without calling `/dismiss`; the warning badge remains visible in the Diagnostics drawer and the modal will re-appear on next app launch until explicitly dismissed.
8. **Orchestrator exit (`backend/main.py`):** In `_shutdown(shutdown_reason)`, calls `sentinel.mark_session_clean_exit(session_id, shutdown_reason)` setting `clean_exit: true` **except** when `shutdown_reason` starts with `"error_"` (unhandled orchestrator crash remains `clean_exit: false`).
9. **Standalone module mode:** If `DiagnosticModule` starts directly without `backend/main.py` (e.g. unit tests), missing `last_session` yields `app_clean_exit = None` (`unknown`) and does not trigger a false `app_unclean_exit` alert.

---

## 4. Persistence Schema (`<config_dir>/boot_diag_state.json`)

Written atomically via a temporary file in `<config_dir>` followed by `os.replace()`. Corrupted JSON is backed up to `boot_diag_state.json.corrupt` and reset cleanly without crashing startup.

```json
{
  "schema_version": 1,
  "active_session": {
    "session_id": "uuid4",
    "boot_id": "kernel-boot-id-or-win-last-boot-iso",
    "started_at": "2026-12-30T16:00:00Z",
    "clean_exit": false,
    "exit_reason": null
  },
  "last_session": {
    "session_id": "uuid4",
    "boot_id": "prev-boot-id",
    "started_at": "2026-12-30T10:00:00Z",
    "clean_exit": true,
    "exit_reason": "user_exit"
  },
  "dismissed_incident_ids": ["a1b2c3d4e5f6"],
  "recent_boots": [
    {
      "boot_id": "prev-boot-id",
      "recorded_at": "2026-12-30T16:00:05Z",
      "os_clean_shutdown": true,
      "app_clean_exit": true,
      "status": "clean"
    }
  ]
}
```

- `dismissed_incident_ids`: deduplicated FIFO list capped at 20 entries.
- `recent_boots`: deduplicated by `boot_id`, capped at 10 entries.

### `DiagnosticModule` Configuration Keys

Added to `get_default_config()` and `get_schema()` in `backend/modules/diagnostic/main.py`:

| Key | Type | Default | Constraints |
| :--- | :--- | :---: | :--- |
| `boot_diag_enabled` | `bool` | `True` | — |
| `boot_modal_timeout_sec` | `int` | `20` | `min=5, max=120` |
| `boot_diag_use_privileged_helper` | `bool` | `True` | — |

---

## 5. Collectors & Privileged Linux Helper

### Linux Privileged Helper (`services/linux/boot_diag_service/`)

Mirrors `services/linux/ap_manager_service/` with strict least-privilege design:

- **D-Bus identity:** Bus name `org.nemo.BootDiag`, object path `/org/nemo/BootDiag`, interface `org.nemo.BootDiag`.
- **Single read-only method:** `CollectBootEvidence() -> s` (returns JSON string, total payload capped at 2 MB). Takes **zero caller arguments** — no arbitrary file path or command execution is possible.
- **Polkit action:** `org.nemo.bootdiag.collect` (defaults `allow_any=yes`, `allow_inactive=yes`, `allow_active=yes` matching `org.nemo.APManager.policy` for headless automotive kiosks).
- **Systemd unit filename:** `org.nemo.BootDiag.service`, matching `SystemdService=org.nemo.BootDiag.service` in `org.nemo.BootDiag.dbus-service`.
- **Isolation:** `boot_diag_service.py` is self-contained (stdlib + `dbus-python`/`gi.repository.GLib` only, no imports from writable user directories) so root execution cannot be hijacked by tampering with module files.
- **Client fallback:** `collectors.py` calls `org.nemo.BootDiag.CollectBootEvidence()` with a 5 s timeout when `boot_diag_use_privileged_helper` is `True` and `dbus` (`dbus-python`) is available. On missing service, `AccessDenied`, timeout, or connection error, it logs at `debug`/`info` and runs the equivalent allowlisted collector logic in-process using current user permissions (`privileged_helper_used: false`).

### Linux Evidence Sources (Fixed Allowlist, 256 KB Cap Each)

| Source name | Origin | Notes |
| :--- | :--- | :--- |
| `boot_id` | `/proc/sys/kernel/random/boot_id` | Current boot identifier |
| `journal_boots` | `journalctl --list-boots --output=json` | Falls back to plain-text parsing; detects volatile/missing `/var/log/journal` |
| `wtmp_reboots` | `last -x -n 6 shutdown reboot` | Corroborates clean shutdown when available |
| `journal_prev_errors` | `journalctl -b -1 -p 0..4 --no-pager -n 1000` | Previous boot warnings/errors/critical |
| `journal_prev_tail` | `journalctl -b -1 --no-pager -n 200` | Final 200 lines before previous boot ended; used to verify clean shutdown targets (`Reached target.*Shutdown\|Power-Off\|Reboot`) |
| `kernel_curr_errors` | `journalctl -b 0 -k -p 0..4 --no-pager -n 500` (fallback `dmesg --level=emerg,alert,crit,err,warn`) | MCE, EDAC, thermal, PMIC, watchdog, I/O, ACPI/BERT |
| `syslog_fallback` | `/var/log/kern.log.1`, `/var/log/syslog.1` | Used only when persistent `journald` is unavailable |
| `pstore` | `/sys/fs/pstore/*` | Ramoops / `efi_pstore` crash dumps (each file capped at 256 KB; max 8 newest files) |
| `acpi_bert` | `/sys/firmware/acpi/tables/BERT` | Raw bytes (capped at 64 KB) + parsed 48-byte ACPI BERT header (`raw_data_length`, `raw_data_offset`) to distinguish empty/stub tables from real boot error records |
| `efi_crash_vars` | `/sys/firmware/efi/efivars/dump-type*` | Presence, names, sizes, timestamps (text/hex capped) |
| `dmi_bios` | `/sys/class/dmi/id/{sys_vendor,product_name,bios_version,bios_date,board_name}` | System/BIOS metadata |
| `power_supply` | `/sys/class/power_supply/*` | Snapshot matching `command_bar.py` fields (voltage, current, capacity, temp, status, AC online) |
| `coredumps_meta` | `coredumpctl list --since -24h --no-pager` (fallback: `/var/lib/systemd/coredump` listing) | Metadata only (PID, signal, binary, size, timestamp) |

### Windows Evidence Sources (`subprocess` via `wevtutil` / PowerShell)

All commands run with explicit 10 s timeouts and `CREATE_NO_WINDOW`. Missing tools or `Access Denied` yield `status: "unavailable"` or `"permission_denied"` without raising.

| Source name | Origin | Notes |
| :--- | :--- | :--- |
| `win_os_bios` | PowerShell `Get-CimInstance Win32_OperatingSystem, Win32_BIOS, Win32_ComputerSystem` (JSON) | `LastBootUpTime` (as `boot_id`), BIOS version, model |
| `win_system_events` | `wevtutil qe System /rd:true /c:200 /f:xml /q:"..."` | Event IDs: `41` (`Kernel-Power`, parses `BugcheckCode`, `PowerButtonTimestamp`), `6008` (unexpected shutdown), `1001` (`WER-SystemErrorReporting` BugCheck), `1074`/`6005`/`6006` (clean shutdown/boot proof), `18`/`19`/`46`/`47` (`WHEA-Logger`), `86`/`125` (thermal trips), `161` (`volmgr`), `105`/`524` (battery critical) |
| `win_app_events` | `wevtutil qe Application /rd:true /c:100 /f:xml /q:"..."` | Event IDs `1000`/`1001`/`1002` filtered to `python.exe` or `NemoHeadUnit` |
| `win_minidumps_meta` | `%SystemRoot%\Minidump\*.dmp` and `%SystemRoot%\MEMORY.DMP` | Existence, filename, byte size, mtime only |
| `power_supply` | `GetSystemPowerStatus` (ctypes, matching `command_bar.py`) | Current AC/battery snapshot |

---

## 6. Offline Rule Engine (`analyzer.py`)

Pure deterministic function with zero I/O or OS imports. Returns a `BootReport` dict:

```json
{
  "status": "clean | anomaly | unclean_app | unclean_os",
  "should_alert": true,
  "incident_id": "a1b2c3d4e5f6",
  "os_clean_shutdown": false,
  "app_clean_exit": true,
  "summary": "Device lost power unexpectedly during the previous boot.",
  "findings": [
    {
      "rule_id": "sudden_power_loss",
      "category": "power",
      "severity": "critical",
      "confidence": 0.85,
      "title": "Sudden Power Loss",
      "summary": "...",
      "suggested_action": "...",
      "evidence_refs": [{"source": "win_system_events", "excerpt": "..."}]
    }
  ],
  "sources": [{"name": "...", "status": "ok", "byte_size": 1234, "truncated": false, "note": ""}],
  "privileged_helper_used": true
}
```

### Rules & Severity Ranking

Findings sort by `(severity_rank desc, confidence desc)` (`critical` > `warning` > `info`).

| `rule_id` | Category | Severity | Match Conditions |
| :--- | :--- | :---: | :--- |
| `kernel_panic_or_bsod` | `kernel` | `critical` | Linux: `Kernel panic`, `Oops:`, `BUG:`, `Call Trace:` in previous-boot logs or `pstore` crash records. Windows: Event `1001` (BugCheck) or Event `41` with `BugcheckCode != 0`. |
| `thermal_shutdown` | `thermal` | `critical` | Linux: `critical temperature reached`, `THERMTRIP`, `thermal_zone.*shutting down`. Windows: Event `86`/`125` critical thermal trip. |
| `watchdog_reset` | `hardware` | `critical` | Linux: `watchdog: watchdog.*did not stop`, `iTCO_wdt.*reset`, or previous-boot watchdog timeout marker. |
| `hardware_firmware_error` | `firmware` | `critical` / `warning` | Linux: `mce: \[Hardware Error\]`, `EDAC.*UE`, `acpi_bert` with non-zero error data length (`raw_data_length > 0` or kernel `BERT` error record logged), `efi_crash_vars` present, fatal eMMC/NVMe/MMC I/O errors (`blk_update_request: I/O error`, `mmc.*timeout`). Windows: `WHEA-Logger` `18`/`19`/`46`/`47` (uncorrected/fatal → `critical`, repeated corrected ≥ 5 → `warning`). |
| `oom_kill` | `memory` | `warning` / `critical` | Linux: `Out of memory: Killed process` (critical if target matches `python`/`nemo`/`qt`). |
| `sudden_power_loss` | `power` | `critical` | `os_clean_shutdown is False` and no panic/thermal/watchdog rule fired (e.g. Windows Event `41` with `BugcheckCode == 0` / Event `6008`, or Linux previous journal ending abruptly without shutdown target). Adds battery/PMIC/EC note if power snapshot shows critical battery or AC drain. |
| `app_unclean_exit` | `app` | `warning` | `last_session["clean_exit"] is False`, or recent `win_app_events` crash/hang for `python.exe` / `NemoHeadUnit`, or recent `coredumps_meta` entry for the app. |
| `repeated_unclean_boots` | `pattern` | `warning` | ≥ 2 unclean OS or app entries among the last 5 `recent_boots` records. |

### Noise Filtering (Avoiding False Startup Alerts)

- **Benign tablet firmware noise** — patterns such as `ACPI BIOS Error.*Could not resolve symbol`, `ACPI Exception: AE_NOT_FOUND`, `AE_ALREADY_EXISTS`, `AE_TIME` without thermal/PMIC failure, and single isolated corrected WHEA/CE records (< 5) are recorded at `severity: "info"` for inclusion in the `.zip` archive and **never** set `should_alert = True`.
- `should_alert` is `True` **if and only if** `os_clean_shutdown is False`, OR `app_clean_exit is False`, OR at least one finding has `severity in ("critical", "warning")`.
- `status` priority: `unclean_os` > `unclean_app` > `anomaly` (when `should_alert` is `True` despite clean OS & app exit) > `clean`.
- `incident_id`: first 12 hex chars of `SHA-256(f"{boot_id}|{','.join(sorted(alerting_rule_ids))}|{prev_session_id}")`.

---

## 7. REST, WebSocket, Bus & ZIP Export Contract

All HTTP endpoints live under `DiagnosticModule`'s existing `/api/diagnostic` prefix:

| Method & Path | Behavior |
| :--- | :--- |
| `GET /api/diagnostic/boot/report` | Returns `{ready, should_alert, dismissed, incident_id, timeout_sec, report}`. Returns `{ready: false, timeout_sec: ...}` while the background scan is still running. |
| `POST /api/diagnostic/boot/dismiss` | Body: `{"incident_id": "<id>"}`. Validates non-empty string, appends to `dismissed_incident_ids`, persists atomically, emits `diagnostic.boot_report_dismissed` on bus + WS, returns `{status: "ok", dismissed: true, incident_id}`. |
| `POST /api/diagnostic/boot/rescan` | Schedules a fresh background scan; returns `202` `{status: "started"}`, or `409` `{status: "busy"}` if a scan is already running. |
| `GET /api/diagnostic/boot/export.zip` | Streams `application/zip` with `Content-Disposition: attachment; filename="nemo-boot-diag-<boot_short>-<YYYYMMDD-HHMMSS>.zip"`. Returns `409` if no scan has finished yet. |

**Bus topics:**
- `diagnostic.boot_report_ready` — payload matches `GET /api/diagnostic/boot/report`.
- `diagnostic.boot_report_dismissed` — `{"incident_id": "..."}`.

**WebSocket messages on `/api/diagnostic/ws`:**
- On connect, includes `boot_report` summary alongside existing `initial_status`.
- Broadcasts `{"type": "boot_report_ready", ...}` and `{"type": "boot_report_dismissed", "incident_id": "..."}`.

**ZIP Archive (`exporter.py`, stdlib `zipfile`, deflate, in-memory `BytesIO`):**
- `summary.txt` — human-readable verdict, ranked findings, BIOS/DMI info, power snapshot, and per-source collection status table.
- `report.json` — structured `BootReport` JSON.
- `sources/<source_name>.{txt,json,bin}` — grouped raw extracts (plus `sources/pstore/<filename>` and `sources/acpi_bert_header.json`).
- **Secret redaction:** Regex-scrubs WiFi/auth tokens (`wpa_passphrase=`, `psk=`, `password=`, `passphrase=`, `Authorization: Bearer ...`) from text sources before zipping.

---

## 8. UI Design (Qt6 GUI & Web Kiosk)

### Startup Modal (`BootDiagnosticModalWidget` & `frontend/js/boot_diagnostic.js`)

- Mounted over the active interface (above video/clock/drawers) with a dark translucent scrim and centered responsive card (fits 800×480 minimum window up to 1280×720+ tablets).
- Contents:
  - Header: severity pill (`CRITICAL` red `#f85149` / `WARNING` amber `#d29922`), primary verdict title, confidence percentage, and touch-friendly **`×`** button (≥ 44×44 px).
  - Body: 1-line summary, top 3 ranked findings with suggested checks, and a collapsible **View Details** panel showing grouped raw excerpts, source collection statuses (`ok`, `permission_denied`, `unavailable`, `truncated`), and whether `org.nemo.BootDiag` was used.
  - Footer: **Export ZIP** button + subtle auto-dismiss progress bar showing remaining seconds (`Closing in 18s…`).
- **Countdown & interaction rules:**
  - Starts at `timeout_sec` (default 20 s).
  - **Pauses permanently for this popup instance** on any click/tap inside the card, toggling **View Details**, or pressing **Export ZIP** (bar label switches to `Auto-close paused`).
  - Pressing **`×`** posts `/api/diagnostic/boot/dismiss` and closes the modal across both UIs.
  - When countdown reaches 0, modal hides locally for the current app run only (warning badge stays active in Diagnostics drawer; next app restart re-alerts until explicitly dismissed).
- **Qt6 threading:** All HTTP requests (`report`, `dismiss`, `rescan`, `export.zip`) run in background Python threads and report back via Qt signals to avoid blocking the GUI event loop.
- **Qt6 ZIP export:** Saves the downloaded bytes directly to `~/Downloads/nemo-boot-diag-*.zip` (falling back to `<config_dir>/exports/`) and displays a toast with the saved path — avoids broken native file dialogs under EGLFS kiosk mode.
- **Web Kiosk ZIP export:** Triggers a standard browser download from `/api/diagnostic/boot/export.zip`.

### Diagnostics Drawer Card (Both UIs)

Add a compact **"Last Boot / Shutdown Health"** card at the top of `DiagnosticsDrawerWidget` (`diagnostics_drawer.py`) and `frontend/js/diagnostic.js`:
- Status badge (`Healthy` green / `Warning` amber / `Critical` red / `Scanning…` gray) + unacknowledged dot if `should_alert && !dismissed`.
- Last verdict summary line.
- Buttons: **View Report** (re-opens modal without auto-dismiss countdown), **Rescan**, **Export ZIP**.

---

## 9. Error Handling & Edge Cases

- **Slow/hung OS commands:** Every subprocess call uses explicit timeouts (5 s for D-Bus, 10 s for `journalctl`/`wevtutil`/PowerShell) and kills on timeout.
- **Missing or broken `org.nemo.BootDiag`:** Falls back silently to unprivileged reads; report notes `privileged_helper_used: false` and marks restricted entries `permission_denied`.
- **Volatile journald (RAM-only logs):** Reports `os_clean_shutdown: null` with note `"Persistent journald not enabled"`; does **not** falsely alert as sudden power loss.
- **No `downloads` directory / read-only home on Qt6:** Falls back to `<config_dir>/exports/`, then `tempfile.gettempdir()`.
- **Corrupt `boot_diag_state.json`:** Moves file to `.corrupt` and re-initializes cleanly.
- **Dual execution modes:** Works identically in `--mode multiprocessing` and `--mode multithreading` (standard `BaseBackendModule` bus pub/sub + HTTP routes).
- **Cross-platform paths:** Uses `pathlib.Path`, `tempfile`, `os.replace`, and `sys.platform == "win32"` guards everywhere — zero hardcoded `/tmp`.

---

## 10. Packaging & Documentation Touchpoints

- `packaging/build_deb.sh` and `packaging/build_arch.sh`: Stage `services/linux/boot_diag_service/` systemd unit, D-Bus `.conf`, D-Bus `.dbus-service` (installed as `org.nemo.BootDiag.service`), and Polkit `.policy` alongside `ap_manager_service`.
- `packaging/postinst` and `packaging/prerm`: Set permissions (`chmod 700` on `boot_diag_service.py`), reload D-Bus, enable/start/stop/disable `org.nemo.BootDiag.service` cleanly.
- `README.md`: Document the startup boot/crash diagnostic subsystem, `/api/diagnostic/boot/*` endpoints, and `org.nemo.BootDiag` Linux service.
- `environment.yml` / `environment.windows.yml`: No changes required (zero new dependencies).

---

## 11. Testing & Verification Strategy

### Unit Tests (Pytest)

- `tests/unit/modules/test_boot_sentinel.py` — atomic write, session start/clean-exit/crash transitions, `error_` reason handling, `dismissed_incident_ids` cap (20), `recent_boots` cap (10), corrupt JSON recovery.
- `tests/unit/modules/test_boot_analyzer.py` — fixture coverage for every rule (`kernel_panic_or_bsod`, `thermal_shutdown`, `watchdog_reset`, `hardware_firmware_error` incl. non-empty vs stub BERT, `oom_kill`, `sudden_power_loss`, `app_unclean_exit`, `repeated_unclean_boots`), `incident_id` determinism, and explicit negative test verifying benign Bay Trail ACPI messages (`AE_NOT_FOUND`, `Could not resolve symbol`, `AE_ALREADY_EXISTS`) do **not** trigger `should_alert`.
- `tests/unit/modules/test_boot_collectors.py` — mocked `journalctl` JSON/text, volatile journal detection, `pstore` & 48-byte ACPI BERT header parsing, D-Bus→unprivileged fallback, mocked Windows `wevtutil` XML parsing (Event IDs `41`, `6008`, `1001`, `1074`, `WHEA-Logger`, `Application` `1000`), permission-denied handling.
- `tests/unit/modules/test_boot_exporter.py` — ZIP archive integrity, required files (`summary.txt`, `report.json`, `sources/`), truncation notes, secret/PSK redaction.
- `tests/unit/modules/test_boot_diag_service.py` — Linux-only tests verifying zero-arg read-only contract, allowlist paths, per-source 256 KB cap, and 2 MB total cap.
- `tests/unit/modules/test_boot_diagnostic_modal.py` — Qt6 offscreen widget tests: renders severity/verdict/findings, countdown ticks and auto-hides without calling dismiss, click/expand/export pauses countdown, **`×`** emits dismiss signal, View Details toggles panel, Export ZIP invokes handler.
- Extend `tests/test_diagnostic_module.py` for `/api/diagnostic/boot/{report,dismiss,rescan,export.zip}` routes and WebSocket broadcasts.

### Verification Workflow (per `AGENTS.md`)

1. Run unit tests (`pytest`) for all new and touched diagnostic/GUI modules.
2. Start backend (`python backend/main.py`) and inspect startup logs across all priority waves (confirm zero timeouts/warnings).
3. Test Web Kiosk modal + drawer via browser against live `/api/diagnostic/boot/*` endpoints (and verify ZIP download) and verify Qt6 modal rendering/logs.
4. Confirm clean runtime logs with the user before committing implementation changes.
