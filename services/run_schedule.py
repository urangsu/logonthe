"""Persisted one-shot reservations; dispatch is claimed before external work."""
from copy import deepcopy
from datetime import datetime
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")


class RunSchedule:
    def __init__(self, config):
        self.config = config
        saved = config.get("run_schedule", {})
        self.current = deepcopy(saved) if isinstance(saved, dict) else {}
        if self.current.get("state") == "dispatching":
            self.finish("interrupted")

    def _save(self, value):
        self.config.update_many({"run_schedule": deepcopy(value)})
        self.current = value

    def register(self, date, time, count, settings, *, now=None):
        now = now or datetime.now(KST)
        try:
            due = datetime.strptime(f"{date.strip()} {time.strip()}", "%Y-%m-%d %H:%M").replace(tzinfo=KST)
            count = int(str(count).strip())
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("날짜는 YYYY-MM-DD, 시간은 HH:MM, 목표는 정수로 입력해 주세요.") from exc
        if not 1 <= count <= 500:
            raise ValueError("목표 개수는 1~500 사이여야 합니다.")
        if due <= now:
            raise ValueError("현재 시각 이후로 예약해 주세요. (한국 시간)")
        snapshot = deepcopy(settings)
        snapshot["max_feed_items"] = count
        self._save({"due_at": due.isoformat(), "target_count": count, "settings": snapshot, "state": "armed"})

    def cancel(self):
        self.finish("cancelled")

    def finish(self, state):
        self._save({**self.current, "state": state})

    def claim(self, *, now=None, busy=False):
        if self.current.get("state") != "armed":
            return None
        now = now or datetime.now(KST)
        try:
            due = datetime.fromisoformat(self.current["due_at"])
            if due.tzinfo is None:
                raise ValueError("missing_timezone")
            count = self.current["target_count"]
            settings = self.current["settings"]
            if type(count) is not int or not 1 <= count <= 500 or not isinstance(settings, dict):
                raise ValueError("invalid_settings")
        except (ValueError, KeyError, TypeError):
            self.finish("invalid")
            return None
        if now < due:
            return None
        if (now - due).total_seconds() > 300:
            self.finish("expired")
            return None
        if busy:
            self.finish("blocked")
            return None
        self.finish("dispatching")
        return deepcopy(self.current)
