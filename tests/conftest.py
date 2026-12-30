import os
import sys
import pytest
from unittest.mock import MagicMock

_SESSION_QAPP = None


@pytest.fixture(scope="session", autouse=True)
def _pin_offscreen_qapplication():
    """Keep a single QApplication alive for the full pytest worker lifetime."""
    global _SESSION_QAPP
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
        yield
        return
    try:
        from PyQt6.QtWidgets import QApplication
    except ImportError:
        yield
        return

    if _SESSION_QAPP is None:
        _SESSION_QAPP = QApplication.instance() or QApplication([])
    yield


@pytest.fixture
def mock_bus():
    bus = MagicMock()
    bus.subscriptions = {}

    def _subscribe(topic, cb):
        bus.subscriptions[topic] = cb

    bus.subscribe.side_effect = _subscribe
    return bus
