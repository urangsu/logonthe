from copy import deepcopy
from datetime import datetime, timedelta

import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock
import os

from services.run_schedule import RunSchedule, KST


class MemoryConfig:
    def __init__(self):
        self.data = {}

    def get(self, key, default=None):
        return deepcopy(self.data.get(key, default))

    def update_many(self, values):
        self.data.update(deepcopy(values))


@pytest.mark.parametrize("state,working,awake", [("armed", False, True), ("cancelled", False, False), ("started", True, True)])
def test_gui_awake_covers_reservation_and_worker(state, working, awake):
    from ui.main_window import MainWindow
    guard = MagicMock()
    worker = MagicMock()
    worker.is_alive.return_value = working
    window = SimpleNamespace(run_schedule=SimpleNamespace(current={"state": state}), worker_thread=worker, _schedule_awake=guard)
    MainWindow._sync_schedule_awake(window)
    assert guard.start.call_count == int(awake)
    assert guard.stop.call_count == int(not awake)


NOW = datetime(2026, 10, 31, 12, 0, tzinfo=KST)


def test_due_reservation_is_claimed_once_and_keeps_settings_snapshot():
    config = MemoryConfig()
    schedule = RunSchedule(config)
    settings = {"feed_source": "neighbor", "max_feed_items": 3}
    schedule.register("2026-10-31", "12:01", "40", settings, now=NOW)
    settings["feed_source"] = "recommendation"
    assert schedule.claim(now=NOW) is None
    restored = RunSchedule(config)
    claimed = restored.claim(now=NOW + timedelta(minutes=1))
    assert claimed["settings"] == {"feed_source": "neighbor", "max_feed_items": 40}
    assert restored.claim(now=NOW + timedelta(minutes=1)) is None
    restored.finish("started")
    assert config.get("run_schedule")["state"] == "started"


@pytest.mark.parametrize("busy,delay,expected", [(True, 60, "blocked"), (False, 361, "expired")])
def test_busy_and_stale_schedules_do_not_launch(busy, delay, expected):
    schedule = RunSchedule(MemoryConfig())
    schedule.register("2026-10-31", "12:01", 40, {}, now=NOW)
    assert schedule.claim(now=NOW + timedelta(seconds=60 + delay), busy=busy) is None
    assert schedule.current["state"] == expected


@pytest.mark.parametrize("date,time,count", [
    ("2026-02-30", "13:00", 40), ("2026-10-31", "25:00", 40),
    ("2026-10-31", "11:00", 40), ("2026-10-31", "13:00", 0),
    ("2026-10-31", "13:00", 501), ("2026-10-31", "13:00", "1.5"),
])
def test_invalid_registration_does_not_replace_reservation(date, time, count):
    schedule = RunSchedule(MemoryConfig())
    schedule.register("2026-10-31", "13:00", 40, {}, now=NOW)
    before = deepcopy(schedule.current)
    with pytest.raises(ValueError):
        schedule.register(date, time, count, {}, now=NOW)
    assert schedule.current == before


def test_cancel_and_restart_never_replay_claimed_schedule():
    config = MemoryConfig()
    schedule = RunSchedule(config)
    schedule.register("2026-10-31", "12:01", 40, {}, now=NOW)
    schedule.cancel()
    assert schedule.claim(now=NOW + timedelta(minutes=1)) is None
    schedule.register("2026-10-31", "12:01", 40, {}, now=NOW)
    assert schedule.claim(now=NOW + timedelta(minutes=1))
    restored = RunSchedule(config)
    assert restored.current["state"] == "interrupted"
    assert restored.claim(now=NOW + timedelta(minutes=1)) is None


@pytest.mark.parametrize("busy,bridge_ok,launch_ok,expected", [
    (False, True, True, "started"), (False, True, False, "failed"),
    (False, False, True, "failed"), (True, True, True, "blocked"),
])
def test_gui_tick_reuses_launch_path_without_live_browser(busy, bridge_ok, launch_ok, expected):
    from ui.main_window import MainWindow
    config = MemoryConfig()
    schedule = RunSchedule(config)
    from services.run_schedule import datetime as real_datetime
    now = real_datetime.now(KST)
    schedule.register((now + timedelta(minutes=2)).strftime("%Y-%m-%d"),
                      (now + timedelta(minutes=2)).strftime("%H:%M"), 40,
                      {"gemini_web_enabled": True, "comment_enabled": True}, now=now)
    schedule.current["due_at"] = now.isoformat()
    dummy = SimpleNamespace(
        run_schedule=schedule, config_service=config, _schedule_closing=False,
        worker_thread=None, audit_thread=None,
        _schedule_is_busy=MagicMock(return_value=busy),
        _ensure_local_bridge_server=MagicMock(return_value=bridge_ok),
        _launch_feed_task=MagicMock(return_value=launch_ok),
        _render_schedule_status=MagicMock(), after=MagicMock(),
        _schedule_tick=MagicMock(),
    )
    MainWindow._schedule_tick(dummy)
    assert schedule.current["state"] == expected
    assert dummy._launch_feed_task.call_count == int(not busy and bridge_ok)
    dummy.after.assert_called_once()


@pytest.mark.skipif(os.environ.get("NAVER_GUI_TEST") != "1", reason="Requires local Tk display")
def test_schedule_tab_register_cancel_and_snapshot_without_live_start(tmp_path):
    from unittest.mock import patch
    from services.config import ConfigService
    from services.history import HistoryStore
    from ui.main_window import MainWindow
    from src.logger import logger
    config = ConfigService(str(tmp_path / "config.json"))
    history = HistoryStore(str(tmp_path / "history.json"))
    with patch("ui.main_window.ConfigService", return_value=config), \
         patch("ui.main_window.HistoryStore", return_value=history), \
         patch("ui.main_window.GeminiBridgeHTTPServer"), \
         patch("ui.main_window.DisplayAwakeGuard"), \
         patch.object(logger, "register_gui_callback"), \
         patch.object(MainWindow, "_launch_feed_task") as launch:
        app = MainWindow()
        try:
            app.tabview.set("예약 실행")
            for width in (860, 940):
                app.geometry(f"{width}x640")
                app.update()
                for entry in (app.schedule_date_entry, app.schedule_time_entry, app.schedule_count_entry):
                    assert entry.winfo_viewable()
                    assert entry.winfo_rootx() + entry.winfo_width() <= app.winfo_rootx() + app.winfo_width()
            due = datetime.now(KST) + timedelta(hours=1)
            for entry, value in ((app.schedule_date_entry, due.strftime("%Y-%m-%d")),
                                 (app.schedule_time_entry, due.strftime("%H:%M")),
                                 (app.schedule_count_entry, "40")):
                entry.delete(0, "end")
                entry.insert(0, value)
            app._register_schedule()
            saved = ConfigService(config.config_path).get("run_schedule")
            assert saved["state"] == "armed"
            assert saved["settings"]["max_feed_items"] == 40
            assert saved["settings"]["feed_source"] == app.source_var.get()
            app._cancel_schedule()
            assert ConfigService(config.config_path).get("run_schedule")["state"] == "cancelled"
            launch.assert_not_called()
        finally:
            app._on_close()
