"""Cross-platform filesystem path helpers (pure stdlib)."""

import os
import sys
from pathlib import Path


def get_user_config_dir() -> Path:
    """Return cross-platform OS standard user configuration directory, creating it if absent."""
    cfg_env = os.environ.get("NEMO_CONFIG_DIR", "").strip()
    if cfg_env:
        path = Path(cfg_env)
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
