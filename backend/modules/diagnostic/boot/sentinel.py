"""Atomic persistent session marker, dismissed incidents, and recent boot history."""

import json
import os
import subprocess
import sys
import tempfile
import threading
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
_STATE_LOCK = threading.Lock()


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
    """Return the path to the persistent boot diagnostic state JSON file."""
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
    """Load persisted state, backing up corrupt JSON to '.corrupt' and resetting."""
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
    """Record a new active session as unclean until clean exit is marked."""
    with _STATE_LOCK:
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
    """Update active_session exit status; reasons starting with 'error_' stay unclean."""
    with _STATE_LOCK:
        state = load_state(config_dir)
        active = state.get("active_session")
        if isinstance(active, dict) and active.get("session_id") == session_id:
            active["clean_exit"] = not str(reason).startswith("error_")
            active["exit_reason"] = str(reason)
            active["exited_at"] = _now_iso()
            _save_state(state, config_dir)


def dismiss_incident(incident_id: str, config_dir: Optional[Path] = None) -> list[str]:
    """Append an incident ID to the dismissed list, deduplicated and capped."""
    with _STATE_LOCK:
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
    """Record or update a boot summary entry, deduplicated by boot_id and capped."""
    with _STATE_LOCK:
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
