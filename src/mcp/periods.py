"""Date-range parsing and the matching comparison period."""

from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

MAX_DAYS = 400


class ToolError(Exception):
    """A problem the caller can fix; the message is shown to Claude as-is."""


@dataclass(frozen=True)
class Period:
    """An inclusive date range."""

    start: date
    end: date

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "start_date": self.start.isoformat(),
            "end_date": self.end.isoformat(),
            "days": self.days,
        }


def parse_period(start: Any, end: Any) -> Period:
    """Validate ``YYYY-MM-DD`` inputs."""
    try:
        period = Period(date.fromisoformat(str(start)), date.fromisoformat(str(end)))
    except ValueError as exc:
        raise ToolError("日期格式要是 YYYY-MM-DD，而且 start_date 和 end_date 都要填。") from exc
    if period.start > period.end:
        raise ToolError("start_date 不能晚於 end_date。")
    if period.days > MAX_DAYS:
        raise ToolError(f"一次最多查 {MAX_DAYS} 天，請縮短期間。")
    return period


def previous_period(period: Period) -> Period:
    """Whole calendar months compare with the months before; else equal length."""
    last_day = monthrange(period.end.year, period.end.month)[1]
    if period.start.day == 1 and period.end.day == last_day:
        months = (
            (period.end.year - period.start.year) * 12 + period.end.month - period.start.month + 1
        )
        index = period.start.year * 12 + period.start.month - 1 - months
        return Period(date(index // 12, index % 12 + 1, 1), period.start - timedelta(days=1))
    return Period(period.start - timedelta(days=period.days), period.start - timedelta(days=1))
