"""Expected schedules: a fixed interval or a simple five-field cron expression (in UTC)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Protocol

from relkit.clock import ensure_utc

_DURATION_PART = re.compile(r"(\d+)\s*([dhms])")
_UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SEARCH_DAYS = 366 * 5  # covers any valid cron, including Feb 29 only


class ScheduleError(ValueError):
    """Raised for an interval or cron expression that cannot be understood."""


def parse_duration(text: str | int | float) -> timedelta:
    """Parse '90s', '15m', '1h30m', '2d'. Bare numbers are seconds."""
    if isinstance(text, bool):
        raise ScheduleError(f"bad duration {text!r}: expected something like '15m' or '2h'")
    if isinstance(text, (int, float)):
        if text <= 0:
            raise ScheduleError(f"bad duration {text!r}: must be greater than zero")
        return timedelta(seconds=text)
    cleaned = str(text).strip().lower().replace(" ", "")
    pos = 0
    total = 0
    for match in _DURATION_PART.finditer(cleaned):
        if match.start() != pos:
            break
        total += int(match.group(1)) * _UNIT_SECONDS[match.group(2)]
        pos = match.end()
    if not cleaned or pos != len(cleaned):
        raise ScheduleError(
            f"bad duration {text!r}: expected something like '90s', '15m', '1h30m' or '2d'"
        )
    if total <= 0:
        raise ScheduleError(f"bad duration {text!r}: must be greater than zero")
    return timedelta(seconds=total)


class Schedule(Protocol):
    def previous(self, at: datetime) -> datetime | None:
        """Latest scheduled time at or before `at`, or None if there is none."""
        ...

    def next_after(self, at: datetime) -> datetime | None:
        """Earliest scheduled time strictly after `at`."""
        ...

    def describe(self) -> str: ...


@dataclass(frozen=True)
class IntervalSchedule:
    every: timedelta
    anchor: datetime = _EPOCH

    def previous(self, at: datetime) -> datetime | None:
        at = ensure_utc(at)
        if at < self.anchor:
            return None
        steps = (at - self.anchor) // self.every
        return self.anchor + steps * self.every

    def next_after(self, at: datetime) -> datetime | None:
        at = ensure_utc(at)
        if at < self.anchor:
            return self.anchor
        prev = self.previous(at)
        assert prev is not None
        return prev + self.every

    def describe(self) -> str:
        return f"every {format_duration(self.every)}"


def _parse_cron_field(field: str, low: int, high: int, name: str) -> frozenset[int]:
    values: set[int] = set()
    for part in field.split(","):
        step = 1
        if "/" in part:
            part, step_text = part.split("/", 1)
            if not step_text.isdigit() or int(step_text) == 0:
                raise ScheduleError(f"bad cron {name} step {step_text!r}")
            step = int(step_text)
        if part == "*":
            start, end = low, high
        elif "-" in part:
            a, b = part.split("-", 1)
            if not (a.isdigit() and b.isdigit()):
                raise ScheduleError(f"bad cron {name} range {part!r}")
            start, end = int(a), int(b)
        elif part.isdigit():
            start = end = int(part)
            if step != 1:
                end = high
        else:
            raise ScheduleError(
                f"bad cron {name} value {part!r} (only numbers, '*', ranges, lists and steps "
                "are supported)"
            )
        if start < low or end > high or start > end:
            raise ScheduleError(f"cron {name} value {part!r} out of range {low}-{high}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


@dataclass(frozen=True)
class CronSchedule:
    """Five-field cron: minute hour day-of-month month day-of-week. Times are UTC."""

    expression: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sunday
    days_restricted: bool
    weekdays_restricted: bool

    @classmethod
    def parse(cls, expression: str) -> CronSchedule:
        fields = str(expression).split()
        if len(fields) != 5:
            raise ScheduleError(
                f"bad cron {expression!r}: expected 5 fields "
                "(minute hour day-of-month month day-of-week)"
            )
        minute, hour, dom, month, dow = fields
        weekdays = _parse_cron_field(dow, 0, 7, "day-of-week")
        weekdays = frozenset(0 if d == 7 else d for d in weekdays)
        return cls(
            expression=" ".join(fields),
            minutes=_parse_cron_field(minute, 0, 59, "minute"),
            hours=_parse_cron_field(hour, 0, 23, "hour"),
            days=_parse_cron_field(dom, 1, 31, "day-of-month"),
            months=_parse_cron_field(month, 1, 12, "month"),
            weekdays=weekdays,
            days_restricted=dom != "*",
            weekdays_restricted=dow != "*",
        )

    def _day_matches(self, d: date) -> bool:
        if d.month not in self.months:
            return False
        dom_ok = d.day in self.days
        dow_ok = (d.weekday() + 1) % 7 in self.weekdays
        if self.days_restricted and self.weekdays_restricted:
            return dom_ok or dow_ok  # classic cron: either matches
        return dom_ok and dow_ok

    def previous(self, at: datetime) -> datetime | None:
        at = ensure_utc(at).replace(second=0, microsecond=0)
        hours = sorted(self.hours, reverse=True)
        minutes = sorted(self.minutes, reverse=True)
        for offset in range(_SEARCH_DAYS):
            d = at.date() - timedelta(days=offset)
            if not self._day_matches(d):
                continue
            for h in hours:
                for m in minutes:
                    candidate = datetime(d.year, d.month, d.day, h, m, tzinfo=UTC)
                    if candidate <= at:
                        return candidate
        return None

    def next_after(self, at: datetime) -> datetime | None:
        at = ensure_utc(at)
        hours = sorted(self.hours)
        minutes = sorted(self.minutes)
        for offset in range(_SEARCH_DAYS):
            d = at.date() + timedelta(days=offset)
            if not self._day_matches(d):
                continue
            for h in hours:
                for m in minutes:
                    candidate = datetime(d.year, d.month, d.day, h, m, tzinfo=UTC)
                    if candidate > at:
                        return candidate
        return None

    def describe(self) -> str:
        return f"cron '{self.expression}' (UTC)"


def format_duration(delta: timedelta) -> str:
    """Human-friendly duration: '45s', '15m', '1h 15m', '2d 3h'."""
    seconds = int(delta.total_seconds())
    if seconds < 0:
        return "-" + format_duration(-delta)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes and not days:
        parts.append(f"{minutes}m")
    if secs and not (days or hours):
        parts.append(f"{secs}s")
    return " ".join(parts) or "0s"
