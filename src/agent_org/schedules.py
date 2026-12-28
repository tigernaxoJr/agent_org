"""Calendar rules and validated templates for scheduled task cards."""

import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from datetime import time as clock
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jsonschema import ValidationError

from agent_org.validation import card_error, validate_card

NOT_AN_EXECUTOR = "請選擇執行職位。執行長只安排工作，不執行任務。"
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIME = re.compile(r"[0-9]{2}:[0-9]{2}")


def _date(value: object, label: str) -> date:
    if isinstance(value, str) and _DATE.fullmatch(value):
        try:
            result = date.fromisoformat(value)
            if 1970 <= result.year <= 9998:
                return result
        except ValueError:
            pass
    raise ValueError(f"{label}須為有效日期（YYYY-MM-DD）。")


@dataclass(frozen=True)
class Calendar:
    timezone: str
    start_date: str
    time: str
    weekdays: tuple[int, ...] = ()
    end_date: str | None = None

    @classmethod
    def parse(cls, value: dict[str, Any]) -> "Calendar":
        timezone, at = value.get("timezone"), value.get("time")
        if not isinstance(timezone, str) or len(timezone) > 100:
            raise ValueError("請指定有效的時區，例如 Asia/Taipei。")
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError("請指定有效的時區，例如 Asia/Taipei。") from error
        if not isinstance(at, str) or not _TIME.fullmatch(at):
            raise ValueError("時間須為 HH:MM，例如 19:00。")
        try:
            clock.fromisoformat(at)
        except ValueError as error:
            raise ValueError("時間須介於 00:00 和 23:59。") from error
        first = _date(value.get("start_date"), "開始日期")
        days = value.get("weekdays", [])
        if not isinstance(days, list) or any(type(day) is not int or not 1 <= day <= 7 for day in days):
            raise ValueError("星期須使用 1 到 7，星期一為 1。")
        last = _date(value["end_date"], "結束日期") if value.get("end_date") is not None else None
        if last is not None and (not days or last < first):
            raise ValueError("每週排程的結束日期須等於或晚於開始日期。")
        return cls(timezone, first.isoformat(), at, tuple(sorted(set(days))), last.isoformat() if last else None)

    def _at(self, day: date, zone: ZoneInfo) -> int:
        # Fold 0 chooses the first repeated time and moves a missing time forward
        # by the size of the clock change.
        return int(datetime.combine(day, clock.fromisoformat(self.time), zone).timestamp())

    def next_after(self, now: float) -> int | None:
        zone = ZoneInfo(self.timezone)
        start = date.fromisoformat(self.start_date)
        if not self.weekdays:
            at = self._at(start, zone)
            return at if at > now else None
        day = max(start, datetime.fromtimestamp(now, zone).date())
        end = date.fromisoformat(self.end_date) if self.end_date else None
        for offset in range(8):
            candidate = day + timedelta(days=offset)
            if end is not None and candidate > end:
                break
            at = self._at(candidate, zone)
            if candidate.isoweekday() in self.weekdays and at > now:
                return at
        return None

    def latest_due(self, now: float, first_due: int) -> int | None:
        if not self.weekdays:
            return first_due
        zone = ZoneInfo(self.timezone)
        today = datetime.fromtimestamp(now, zone).date()
        if self.end_date and today > date.fromisoformat(self.end_date):
            return None
        for offset in range(8):
            candidate = today - timedelta(days=offset)
            at = self._at(candidate, zone)
            if at < first_due:
                return None
            if candidate.isoweekday() in self.weekdays and at <= now:
                return at
        return None


def schedule_template(body: dict[str, Any]) -> dict[str, Any]:
    """Normalize an editable schedule and leave runtime fields to the board."""
    if body.keys() - {"timezone", "start_date", "time", "weekdays", "end_date", "card", "tool"}:
        raise ValueError("排程含有未知的欄位。")
    if not isinstance(card := body.get("card"), dict):
        raise TypeError("請填寫這個排程的任務內容。")
    if card.get("kind", "task") != "task" or "id" in card:
        raise ValueError("排程只可建立由執行職位處理的新任務。")
    card = {
        "scope": {"paths": []}, "labels": [],
        "context": {"related_cards": [], "lessons": []},
        **card, "kind": "task",
    }
    try:
        validate_card(card)
    except ValidationError as error:
        raise ValueError(card_error(error)) from error
    if card["role_id"] == "orchestrator":
        raise ValueError(NOT_AN_EXECUTOR)
    if not card["title"].strip() or not card["description"].strip() or not any(
        item.strip() for item in card["acceptance"]
    ):
        raise ValueError("請填寫任務名稱、工作內容與至少一項驗收條件。")
    template = {**asdict(Calendar.parse(body)), "card": card}
    if (tool := body.get("tool")) is not None:
        if (
            not isinstance(tool, dict) or tool.keys() - {"id", "input"} or not isinstance(tool.get("id"), str)
            or not isinstance(tool.get("input", {}), dict)
        ):
            raise ValueError("排程使用的工具格式不正確。")
        template["tool"] = tool
    return template
