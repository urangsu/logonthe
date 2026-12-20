import threading
import queue
from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch

from app.run_control import RunControl, StopRequestedException
from services.screen_session import screen_block_reason, classify_session


def test_session_classification_fails_closed():
    assert classify_session({"CGSSessionScreenIsLocked": True}) == "screen_locked"
    assert classify_session({"kCGSessionOnConsoleKey": True}) is None
    assert classify_session({"kCGSSessionOnConsoleKey": True}) is None
    assert classify_session({"kCGSSessionScreenIsLocked": True, "kCGSSessionOnConsoleKey": True}) == "screen_locked"
    assert classify_session({"kCGSessionOnConsoleKey": False}) == "screen_session_unavailable"
    assert classify_session(None) == "screen_session_unavailable"


def test_screen_guard_is_not_required_on_other_platforms():
    with patch("services.screen_session.sys.platform", "linux"):
        assert screen_block_reason() is None


def test_lock_blocks_side_effects_until_unlock_and_manual_resume():
    locked = threading.Event()
    locked.set()
    control = RunControl(execution_guard=lambda: "screen_locked" if locked.is_set() else None)
    acted = threading.Event()
    worker = threading.Thread(target=lambda: (control.checkpoint("before_like"), acted.set()))
    worker.start()
    try:
        assert control.pause_ack_event.wait(1)
        assert control.pause_reason == "screen_locked"
        control.request_resume()
        assert not acted.wait(0.1)
        locked.clear()
        assert not acted.wait(0.1)  # Unlock does not authorize an automatic restart.
        control.request_resume()
        assert acted.wait(1)
    finally:
        control.request_stop()
        worker.join(1)
    assert not worker.is_alive()


def test_stop_interrupts_locked_session_wait():
    control = RunControl(execution_guard=lambda: "screen_locked")
    stopped = threading.Event()

    def run():
        try:
            control.checkpoint("before_browser_start")
        except StopRequestedException:
            stopped.set()

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert control.pause_ack_event.wait(1)
        control.request_stop()
        assert stopped.wait(1)
    finally:
        control.request_stop()
        worker.join(1)
    assert not worker.is_alive()


def test_worker_notifications_enqueue_without_calling_tk():
    from ui.main_window import MainWindow

    callback = MagicMock()
    window = SimpleNamespace(
        _ui_notifications=queue.SimpleQueue(), _ui_notifications_closed=False,
        after=MagicMock(), _drain_ui_notifications=MagicMock(),
    )
    worker = threading.Thread(target=lambda: MainWindow._post_ui(window, callback, "paused"))
    worker.start()
    worker.join(1)
    assert not worker.is_alive()
    callback.assert_not_called()
    window.after.assert_not_called()
    MainWindow._drain_ui_notifications(window)
    callback.assert_called_once_with("paused")
    window.after.assert_called_once_with(50, window._drain_ui_notifications)
    window._ui_notifications_closed = True
    MainWindow._post_ui(window, callback, "closed")
    assert window._ui_notifications.empty()
