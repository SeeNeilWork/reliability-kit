"""Load and validate the YAML config. Every problem becomes a ConfigError with a plain message."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from relkit.clock import ensure_utc
from relkit.schedule import (
    CronSchedule,
    IntervalSchedule,
    Schedule,
    ScheduleError,
    parse_duration,
)


class ConfigError(ValueError):
    """The config file is missing, malformed, or refers to something that does not exist."""


@dataclass(frozen=True)
class ChecksConfig:
    output_file: Path | None = None
    min_rows: int | None = None
    required_columns: tuple[str, ...] = ()
    max_blank_share: dict[str, float] = field(default_factory=dict)
    max_file_age: timedelta | None = None

    @property
    def any(self) -> bool:
        return bool(
            self.min_rows is not None
            or self.required_columns
            or self.max_blank_share
            or self.max_file_age is not None
        )


@dataclass(frozen=True)
class JobConfig:
    name: str
    schedule: Schedule
    grace: timedelta = timedelta(minutes=15)
    max_duration: timedelta = timedelta(hours=1)
    consecutive_failures: int = 2
    checks: ChecksConfig = field(default_factory=ChecksConfig)


@dataclass(frozen=True)
class NotifierConfig:
    kind: str  # "console", "file" or "apprise"
    target: str | None = None  # file path, Apprise URL, or env var name holding the URL
    from_env: bool = False


@dataclass(frozen=True)
class Config:
    state_file: Path
    jobs: dict[str, JobConfig]
    escalate_after: int = 3
    notifiers: tuple[NotifierConfig, ...] = (NotifierConfig("console"),)
    state_stale_after: timedelta = timedelta(hours=48)
    watchdog_stale_after: timedelta = timedelta(hours=1)

    def job(self, name: str) -> JobConfig:
        try:
            return self.jobs[name]
        except KeyError:
            known = ", ".join(sorted(self.jobs)) or "(none)"
            raise ConfigError(f"unknown job {name!r}; jobs in config: {known}") from None


_TOP_KEYS = {"state_file", "state_stale_after", "watchdog_stale_after", "alerts", "jobs"}
_JOB_KEYS = {"cron", "every", "anchor", "grace", "max_duration", "consecutive_failures", "checks"}
_CHECK_KEYS = {"output_file", "min_rows", "required_columns", "max_blank_share", "max_file_age"}
_ALERT_KEYS = {"escalate_after", "notify"}


def load_config(path: str | Path) -> Config:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc}") from None
    return parse_config(text, base_dir=path.resolve().parent)


def parse_config(text: str, base_dir: Path) -> Config:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"config is not valid YAML: {exc}") from None
    if not isinstance(raw, dict):
        raise ConfigError("config must be a YAML mapping with at least 'state_file' and 'jobs'")
    _reject_unknown(raw, _TOP_KEYS, "top level")

    if "state_file" not in raw:
        raise ConfigError("config is missing 'state_file'")
    state_file = _resolve(base_dir, raw["state_file"])

    jobs_raw = raw.get("jobs")
    if not isinstance(jobs_raw, dict) or not jobs_raw:
        raise ConfigError("config must define at least one job under 'jobs'")
    jobs = {str(name): _parse_job(str(name), spec, base_dir) for name, spec in jobs_raw.items()}

    alerts = raw.get("alerts") or {}
    if not isinstance(alerts, dict):
        raise ConfigError("'alerts' must be a mapping")
    _reject_unknown(alerts, _ALERT_KEYS, "alerts")
    escalate_after = _int(alerts.get("escalate_after", 3), "alerts.escalate_after", minimum=0)
    notifiers = _parse_notifiers(alerts.get("notify", ["console"]), base_dir)

    return Config(
        state_file=state_file,
        jobs=jobs,
        escalate_after=escalate_after,
        notifiers=notifiers,
        state_stale_after=_duration(raw.get("state_stale_after", "48h"), "state_stale_after"),
        watchdog_stale_after=_duration(
            raw.get("watchdog_stale_after", "1h"), "watchdog_stale_after"
        ),
    )


def _parse_job(name: str, spec: Any, base_dir: Path) -> JobConfig:
    where = f"job {name!r}"
    if not isinstance(spec, dict):
        raise ConfigError(f"{where} must be a mapping")
    _reject_unknown(spec, _JOB_KEYS, where)

    if ("cron" in spec) == ("every" in spec):
        raise ConfigError(f"{where} needs exactly one of 'cron' or 'every'")
    grace = _duration(spec.get("grace", "15m"), f"{where} grace")
    schedule: Schedule
    if "cron" in spec:
        try:
            schedule = CronSchedule.parse(str(spec["cron"]))
        except ScheduleError as exc:
            raise ConfigError(f"{where}: {exc}") from None
    else:
        every = _duration(spec["every"], f"{where} every")
        anchor = spec.get("anchor")
        if anchor is None:
            schedule = IntervalSchedule(every)
        else:
            schedule = IntervalSchedule(every, _datetime(anchor, f"{where} anchor"))
        if grace >= every:
            raise ConfigError(f"{where}: grace must be shorter than the interval ('every')")

    return JobConfig(
        name=name,
        schedule=schedule,
        grace=grace,
        max_duration=_duration(spec.get("max_duration", "1h"), f"{where} max_duration"),
        consecutive_failures=_int(
            spec.get("consecutive_failures", 2), f"{where} consecutive_failures", minimum=1
        ),
        checks=_parse_checks(spec.get("checks") or {}, base_dir, where),
    )


def _parse_checks(spec: Any, base_dir: Path, where: str) -> ChecksConfig:
    if not isinstance(spec, dict):
        raise ConfigError(f"{where} checks must be a mapping")
    _reject_unknown(spec, _CHECK_KEYS, f"{where} checks")
    columns = spec.get("required_columns") or []
    if not isinstance(columns, list) or not all(isinstance(c, str) for c in columns):
        raise ConfigError(f"{where} checks.required_columns must be a list of column names")
    blanks = spec.get("max_blank_share") or {}
    if not isinstance(blanks, dict):
        raise ConfigError(f"{where} checks.max_blank_share must map column -> share (0 to 1)")
    shares: dict[str, float] = {}
    for column, share in blanks.items():
        if isinstance(share, bool) or not isinstance(share, (int, float)) or not 0 <= share <= 1:
            raise ConfigError(
                f"{where} checks.max_blank_share for {column!r} must be a number from 0 to 1"
            )
        shares[str(column)] = float(share)
    min_rows = spec.get("min_rows")
    return ChecksConfig(
        output_file=_resolve(base_dir, spec["output_file"]) if spec.get("output_file") else None,
        min_rows=None if min_rows is None else _int(min_rows, f"{where} checks.min_rows", 0),
        required_columns=tuple(columns),
        max_blank_share=shares,
        max_file_age=(
            _duration(spec["max_file_age"], f"{where} checks.max_file_age")
            if spec.get("max_file_age") is not None
            else None
        ),
    )


def _parse_notifiers(items: Any, base_dir: Path) -> tuple[NotifierConfig, ...]:
    if not isinstance(items, list) or not items:
        raise ConfigError("alerts.notify must be a non-empty list")
    result = []
    for item in items:
        if item == "console":
            result.append(NotifierConfig("console"))
        elif isinstance(item, dict) and len(item) == 1:
            kind, value = next(iter(item.items()))
            if kind == "file":
                result.append(NotifierConfig("file", str(_resolve(base_dir, value))))
            elif kind == "apprise":
                result.append(NotifierConfig("apprise", str(value)))
            elif kind == "apprise_env":
                result.append(NotifierConfig("apprise", str(value), from_env=True))
            else:
                raise ConfigError(
                    f"unknown notifier {kind!r} (use console, file, apprise, or apprise_env)"
                )
        else:
            raise ConfigError(
                "each alerts.notify entry must be 'console' or a single-key mapping such as "
                "{file: alerts.log}"
            )
    return tuple(result)


def _reject_unknown(mapping: dict[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(map(str, mapping)) - allowed)
    if unknown:
        raise ConfigError(
            f"unknown key(s) in {where}: {', '.join(unknown)} "
            f"(allowed: {', '.join(sorted(allowed))})"
        )


def _resolve(base_dir: Path, value: Any) -> Path:
    p = Path(str(value)).expanduser()
    return p if p.is_absolute() else base_dir / p


def _duration(value: Any, where: str) -> timedelta:
    try:
        return parse_duration(value)
    except ScheduleError as exc:
        raise ConfigError(f"{where}: {exc}") from None


def _int(value: Any, where: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigError(f"{where} must be a whole number >= {minimum}, got {value!r}")
    return value


def _datetime(value: Any, where: str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value))
        except ValueError:
            raise ConfigError(f"{where} must be an ISO date-time, got {value!r}") from None
    if dt.tzinfo is None:
        raise ConfigError(f"{where} must include a timezone, e.g. 2026-01-01T02:00:00+00:00")
    return ensure_utc(dt)
