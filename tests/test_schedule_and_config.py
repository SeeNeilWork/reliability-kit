from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import make_config

from relkit.config import ConfigError, load_config
from relkit.schedule import (
    CronSchedule,
    IntervalSchedule,
    ScheduleError,
    format_duration,
    parse_duration,
)

REPO = Path(__file__).resolve().parents[1]


def dt(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


# -- durations ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [("90s", 90), ("15m", 900), ("1h30m", 5400), ("2d", 172800), ("1h 5m", 3900), (45, 45)],
)
def test_parse_duration(text, expected):
    assert parse_duration(text) == timedelta(seconds=expected)


@pytest.mark.parametrize("text", ["", "abc", "15 minutes", "10x", "0m", "-5m", 0, True, "m5"])
def test_parse_duration_rejects_bad_values(text):
    with pytest.raises(ScheduleError):
        parse_duration(text)


def test_format_duration():
    assert format_duration(timedelta(seconds=0)) == "0s"
    assert format_duration(timedelta(seconds=45)) == "45s"
    assert format_duration(timedelta(minutes=75)) == "1h 15m"
    assert format_duration(timedelta(days=2, hours=3, minutes=9)) == "2d 3h"
    assert format_duration(timedelta(minutes=-5)) == "-5m"


# -- cron ---------------------------------------------------------------------


def test_cron_daily_previous_and_next():
    cron = CronSchedule.parse("0 2 * * *")
    assert cron.previous(dt(2026, 3, 2, 2, 0)) == dt(2026, 3, 2, 2, 0)
    assert cron.previous(dt(2026, 3, 2, 1, 59)) == dt(2026, 3, 1, 2, 0)
    assert cron.next_after(dt(2026, 3, 2, 2, 0)) == dt(2026, 3, 3, 2, 0)
    assert cron.describe() == "cron '0 2 * * *' (UTC)"


def test_cron_lists_ranges_and_steps():
    cron = CronSchedule.parse("*/15 9-17 * * 1-5")  # every 15 min, office hours, weekdays
    assert cron.minutes == {0, 15, 30, 45}
    assert cron.hours == set(range(9, 18))
    # 2026-03-07 is a Saturday: the previous slot is Friday 17:45
    assert cron.previous(dt(2026, 3, 7, 12, 0)) == dt(2026, 3, 6, 17, 45)
    assert cron.next_after(dt(2026, 3, 6, 17, 45)) == dt(2026, 3, 9, 9, 0)
    assert CronSchedule.parse("5,35 0 1 1 7").weekdays == {0}  # 7 means Sunday
    assert CronSchedule.parse("10/20 * * * *").minutes == {10, 30, 50}


def test_cron_day_of_month_or_day_of_week():
    cron = CronSchedule.parse("0 6 1 * 1")  # the 1st of the month OR any Monday
    assert cron.next_after(dt(2026, 3, 1, 6, 0)) == dt(2026, 3, 2, 6, 0)  # Monday the 2nd
    assert cron.next_after(dt(2026, 3, 30, 6, 0)) == dt(2026, 4, 1, 6, 0)  # Wed the 1st


def test_cron_with_no_matching_day_returns_none():
    cron = CronSchedule.parse("0 0 31 2 *")  # 31 February never happens
    assert cron.previous(dt(2026, 3, 1)) is None
    assert cron.next_after(dt(2026, 3, 1)) is None


@pytest.mark.parametrize(
    ("expr", "message"),
    [
        ("0 2 * *", "expected 5 fields"),
        ("60 2 * * *", "out of range"),
        ("0 24 * * *", "out of range"),
        ("0 2 * * MON", "only numbers"),
        ("*/0 * * * *", "step"),
        ("0 5-2 * * *", "out of range"),
        ("0 a-b * * *", "range"),
    ],
)
def test_bad_cron(expr, message):
    with pytest.raises(ScheduleError, match=message):
        CronSchedule.parse(expr)


# -- intervals ------------------------------------------------------------------


def test_interval_with_anchor():
    sched = IntervalSchedule(timedelta(hours=6), anchor=dt(2026, 3, 1, 1, 0))
    assert sched.previous(dt(2026, 3, 1, 0, 59)) is None
    assert sched.next_after(dt(2026, 3, 1, 0, 0)) == dt(2026, 3, 1, 1, 0)
    assert sched.previous(dt(2026, 3, 1, 12, 0)) == dt(2026, 3, 1, 7, 0)
    assert sched.next_after(dt(2026, 3, 1, 7, 0)) == dt(2026, 3, 1, 13, 0)
    assert sched.describe() == "every 6h"


def test_interval_default_anchor_is_aligned_to_utc_epoch():
    sched = IntervalSchedule(timedelta(minutes=15))
    assert sched.previous(dt(2026, 3, 1, 10, 22)) == dt(2026, 3, 1, 10, 15)


# -- config -------------------------------------------------------------------


def test_example_config_loads():
    cfg = load_config(REPO / "examples" / "relkit.yaml")
    job = cfg.job("nightly-extract")
    assert job.grace == timedelta(minutes=30)
    assert job.checks.min_rows == 300
    assert job.checks.output_file == REPO / "examples" / "out" / "sableford-claims.csv"
    assert cfg.state_file == REPO / "examples" / "relkit-state.sqlite"
    assert [n.kind for n in cfg.notifiers] == ["console", "file"]


def test_unknown_job(config):
    with pytest.raises(ConfigError, match="unknown job 'nope'; jobs in config: nightly"):
        config.job("nope")


BAD_CONFIGS = [
    ("jobs:\n  a: {every: 1h}\n", "missing 'state_file'"),
    ("state_file: s\njobs: {}\n", "at least one job"),
    ("- just a list\n", "YAML mapping"),
    ("state_file: s\njobs:\n  a: {every: soon}\n", "job 'a' every: bad duration 'soon'"),
    ("state_file: s\njobs:\n  a: {cron: '0 25 * * *'}\n", "job 'a': cron hour value"),
    ("state_file: s\njobs:\n  a: {cron: '0 2 * * *', every: 1h}\n", "exactly one of"),
    ("state_file: s\njobs:\n  a: {grace: 5m}\n", "exactly one of"),
    ("state_file: s\njobs:\n  a: {every: 1h, grace: 1h}\n", "grace must be shorter"),
    ("state_file: s\njobs:\n  a: {every: 1h, retries: 3}\n", "unknown key(s) in job 'a': retries"),
    ("state_file: s\ncolour: red\njobs:\n  a: {every: 1h}\n", "unknown key(s) in top level"),
    ("state_file: s\njobs:\n  a: {every: 1h, consecutive_failures: 0}\n", ">= 1"),
    ("state_file: s\njobs:\n  a: {every: 1h, anchor: 'tuesday'}\n", "ISO date-time"),
    ("state_file: s\njobs:\n  a: {every: 1h, anchor: '2026-01-01T02:00'}\n", "timezone"),
    ("state_file: s\njobs:\n  a: {every: 1h, checks: {min_rows: -1}}\n", "min_rows"),
    ("state_file: s\njobs:\n  a: {every: 1h, checks: {required_columns: x}}\n", "list"),
    ("state_file: s\njobs:\n  a: {every: 1h, checks: {max_blank_share: {p: 2}}}\n", "0 to 1"),
    ("state_file: s\njobs:\n  a: {every: 1h, checks: {max_blank_share: [p]}}\n", "map column"),
    ("state_file: s\njobs:\n  a: {every: 1h, checks: [1]}\n", "checks must be a mapping"),
    ("state_file: s\njobs:\n  a: 5\n", "must be a mapping"),
    ("state_file: s\nalerts: [1]\njobs:\n  a: {every: 1h}\n", "'alerts' must be a mapping"),
    ("state_file: s\nalerts: {notify: []}\njobs:\n  a: {every: 1h}\n", "non-empty list"),
    (
        "state_file: s\nalerts: {notify: [{slack: x}]}\njobs:\n  a: {every: 1h}\n",
        "unknown notifier 'slack'",
    ),
    ("state_file: s\nalerts: {notify: [email]}\njobs:\n  a: {every: 1h}\n", "single-key"),
    ("state_file: s\nalerts: {escalate_after: -1}\njobs:\n  a: {every: 1h}\n", ">= 0"),
    ("state_file: [unclosed\n", "not valid YAML"),
]


@pytest.mark.parametrize(("text", "message"), BAD_CONFIGS)
def test_bad_config_gives_clear_error(tmp_path, text, message):
    with pytest.raises(ConfigError) as info:
        make_config(tmp_path, text)
    assert message in str(info.value)


def test_full_config_options(tmp_path):
    cfg = make_config(
        tmp_path,
        "state_file: s.sqlite\n"
        "alerts:\n  notify:\n    - console\n    - {file: a.log}\n    - {apprise: 'json://x'}\n"
        "    - {apprise_env: MY_URL}\n"
        "jobs:\n  a:\n    every: 6h\n    anchor: '2026-01-01T01:00:00+00:00'\n"
        "    checks: {max_file_age: 10m, max_blank_share: {p: 0}}\n",
    )
    job = cfg.job("a")
    assert isinstance(job.schedule, IntervalSchedule)
    assert job.schedule.anchor == dt(2026, 1, 1, 1, 0)
    assert job.checks.max_file_age == timedelta(minutes=10)
    assert job.checks.any
    kinds = [(n.kind, n.from_env) for n in cfg.notifiers]
    assert kinds == [("console", False), ("file", False), ("apprise", False), ("apprise", True)]
    assert cfg.notifiers[1].target == str(tmp_path / "a.log")


def test_load_config_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="config file not found"):
        load_config(tmp_path / "nope.yaml")


def test_load_config_unreadable(tmp_path):
    with pytest.raises(ConfigError, match="cannot read config file"):
        load_config(tmp_path)  # a directory, not a file
