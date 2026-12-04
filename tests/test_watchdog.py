from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from conftest import T0, FailingNotifier, ListNotifier, make_config

from relkit.clock import FakeClock
from relkit.config import Config
from relkit.state import FAILED, OK, RUNNING, SUSPECT, TIMED_OUT, StateStore
from relkit.status import render_status
from relkit.watchdog import (
    CRITICAL,
    EXIT_DELIVERY_FAILED,
    EXIT_OK,
    EXIT_STATE_PROBLEM,
    STATE_KEY,
    WARNING,
    evaluate,
    evaluate_state_freshness,
    run_watch,
)

S = timedelta(seconds=1)
DAY = timedelta(days=1)


def add_run(
    store: StateStore,
    start: datetime,
    status: str = OK,
    minutes: int = 4,
    rows: int | None = 400,
    summary: str | None = None,
) -> int:
    run_id = store.start_run("nightly", start)
    if status != RUNNING:
        store.finish_run(run_id, start + timedelta(minutes=minutes), status, rows, summary)
    return run_id


def findings_at(config: Config, when: datetime):
    return evaluate(config, StateStore(config.state_file), when, tz=UTC)


def only(config: Config, when: datetime):
    found = [f for f in findings_at(config, when) if f.key == "nightly"]
    assert len(found) <= 1
    return found[0] if found else None


# -- missed runs ----------------------------------------------------------------


def test_healthy_job_has_no_findings(config):
    add_run(StateStore(config.state_file), T0)
    assert findings_at(config, T0 + timedelta(hours=1)) == []


def test_missed_run_boundary_is_exactly_the_grace_period(config):
    add_run(StateStore(config.state_file), T0)  # night 1 ran
    next_slot = T0 + DAY
    assert only(config, next_slot + timedelta(minutes=30)) is None  # exactly at grace: fine
    f = only(config, next_slot + timedelta(minutes=30) + S)
    assert f is not None
    assert (f.kind, f.severity) == ("missed", WARNING)
    assert "due at 2026-03-03 02:00 UTC" in f.message
    assert "last run started 2026-03-02 02:00 UTC" in f.message


def test_run_that_starts_late_but_within_grace_is_not_missed(config):
    store = StateStore(config.state_file)
    add_run(store, T0)
    add_run(store, T0 + DAY + timedelta(minutes=29))
    assert only(config, T0 + DAY + timedelta(hours=2)) is None


def test_no_runs_ever_is_missed_only_after_monitoring_began(config):
    store = StateStore(config.state_file)
    store.initialize(T0 + timedelta(minutes=10))  # set up after tonight's slot
    assert only(config, T0 + timedelta(hours=3)) is None
    f = only(config, T0 + DAY + timedelta(minutes=31))
    assert f is not None and f.kind == "missed"
    assert "No run has ever been recorded" in f.message


def test_interval_schedule_missed(tmp_path):
    cfg = make_config(
        tmp_path,
        "state_file: s.sqlite\njobs:\n  nightly: {every: 1h, grace: 10m}\n",
    )
    store = StateStore(cfg.state_file)
    add_run(store, T0, minutes=1)
    assert only(cfg, T0 + timedelta(hours=1, minutes=10)) is None
    f = only(cfg, T0 + timedelta(hours=1, minutes=10) + S)
    assert f is not None and f.kind == "missed"


# -- overdue and hung -----------------------------------------------------------


def test_overdue_and_timed_out_boundaries(config):
    store = StateStore(config.state_file)
    run_id = add_run(store, T0, status=RUNNING)
    assert only(config, T0 + timedelta(hours=1)) is None  # exactly max_duration: fine
    f = only(config, T0 + timedelta(hours=1) + S)
    assert f is not None and (f.kind, f.severity) == ("overdue", WARNING)
    f = only(config, T0 + timedelta(hours=1, minutes=30))  # exactly max + grace: still overdue
    assert f is not None and f.kind == "overdue"
    f = only(config, T0 + timedelta(hours=1, minutes=30) + S)
    assert f is not None and (f.kind, f.severity) == ("timed_out", CRITICAL)
    assert f.timed_out_run_id == run_id


def test_watchdog_marks_hung_run_as_timed_out(config):
    store = StateStore(config.state_file)
    add_run(store, T0, status=RUNNING)
    clock = FakeClock(T0 + timedelta(hours=2))
    result = run_watch(config, clock, [ListNotifier()], tz=UTC)
    assert result.exit_code == EXIT_OK
    [r] = store.recent_runs("nightly")
    assert r.status == TIMED_OUT
    # still reported (as the same finding) on the next pass
    f = only(config, T0 + timedelta(hours=3))
    assert f is not None and (f.kind, f.severity) == ("timed_out", CRITICAL)


def test_late_finish_after_timeout_is_recorded_honestly(config):
    store = StateStore(config.state_file)
    run_id = add_run(store, T0, status=RUNNING)
    store.mark_timed_out(run_id, T0 + timedelta(hours=2), "marked")
    store.finish_run(run_id, T0 + timedelta(hours=3), OK, 400, None)
    assert store.recent_runs("nightly")[0].status == OK


# -- failures and suspect output -------------------------------------------------


def test_single_failure_is_a_warning(config):
    add_run(StateStore(config.state_file), T0, status=FAILED, summary="ValueError: boom")
    f = only(config, T0 + timedelta(hours=1))
    assert f is not None and (f.kind, f.severity) == ("failed", WARNING)
    assert "ValueError: boom" in f.message


def test_consecutive_failures_reach_threshold(config):
    store = StateStore(config.state_file)
    add_run(store, T0 - 2 * DAY, status=OK)
    add_run(store, T0 - DAY, status=TIMED_OUT)
    add_run(store, T0, status=FAILED, summary="OSError: share offline")
    f = only(config, T0 + timedelta(hours=1))
    assert f is not None and (f.kind, f.severity) == ("consecutive_failures", CRITICAL)
    assert f.message.startswith("The last 2 runs all failed")


def test_success_resets_the_failure_streak(config):
    store = StateStore(config.state_file)
    add_run(store, T0 - DAY, status=FAILED)
    add_run(store, T0, status=OK)
    assert only(config, T0 + timedelta(hours=1)) is None


def test_suspect_output_is_a_finding(config):
    add_run(
        StateStore(config.state_file),
        T0,
        status=SUSPECT,
        rows=12,
        summary="only 12 rows (expected at least 300)",
    )
    f = only(config, T0 + timedelta(hours=1))
    assert f is not None and (f.kind, f.severity) == ("suspect", WARNING)
    assert "only 12 rows" in f.message


def test_running_within_limits_reports_previous_result(config):
    store = StateStore(config.state_file)
    add_run(store, T0 - DAY, status=FAILED, summary="boom")
    add_run(store, T0, status=RUNNING)
    f = only(config, T0 + timedelta(minutes=10))
    assert f is not None and f.kind == "failed"


# -- the state file itself ----------------------------------------------------------


def test_state_staleness_boundary():
    limit = timedelta(hours=48)
    assert evaluate_state_freshness(T0, T0 + limit, limit) is None
    f = evaluate_state_freshness(T0, T0 + limit + S, limit, tz=UTC)
    assert f is not None
    assert (f.key, f.kind) == (STATE_KEY, "state_stale")
    assert evaluate_state_freshness(None, T0, limit) is None


def test_stale_state_file_is_reported(config):
    add_run(StateStore(config.state_file), T0)
    keys = {f.kind for f in findings_at(config, T0 + timedelta(hours=49))}
    assert "state_stale" in keys


@pytest.mark.parametrize("problem", ["missing", "garbage", "foreign"])
def test_unreadable_state_file_is_a_critical_finding(config, problem):
    path = config.state_file
    if problem == "garbage":
        path.write_bytes(b"this is not a database at all" * 50)
    elif problem == "foreign":
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TABLE something_else (x)")
        conn.close()
    notifier = ListNotifier()
    result = run_watch(config, FakeClock(T0), [notifier], tz=UTC)
    assert result.exit_code == EXIT_STATE_PROBLEM
    [f] = result.findings
    assert (f.key, f.kind, f.severity) == (STATE_KEY, "state_unreadable", CRITICAL)
    assert len(notifier.sent) == 1
    assert "state file unreadable" in notifier.sent[0].title
    # no dedup is possible without state, so the next pass alerts again
    run_watch(config, FakeClock(T0 + timedelta(minutes=15)), [notifier], tz=UTC)
    assert len(notifier.sent) == 2


def test_unreadable_state_with_failed_delivery_exits_with_delivery_code(config):
    result = run_watch(config, FakeClock(T0), [FailingNotifier()], tz=UTC)
    assert result.exit_code == EXIT_DELIVERY_FAILED


def test_failed_delivery_gives_nonzero_exit(config):
    add_run(StateStore(config.state_file), T0, status=FAILED)
    result = run_watch(config, FakeClock(T0 + timedelta(hours=1)), [FailingNotifier()], tz=UTC)
    assert result.exit_code == EXIT_DELIVERY_FAILED
    assert [e.action for e in result.events] == ["failed"]


def test_state_write_error_during_watch_gives_state_exit_code(config, monkeypatch):
    add_run(StateStore(config.state_file), T0)
    from relkit.state import StateError

    def boom(self, key, when):
        raise StateError("database is locked")

    monkeypatch.setattr(StateStore, "set_time", boom)
    result = run_watch(config, FakeClock(T0 + timedelta(hours=1)), [ListNotifier()], tz=UTC)
    assert result.exit_code == EXIT_STATE_PROBLEM


# -- watchdog heartbeat and status --------------------------------------------------


def test_watchdog_records_its_own_heartbeat_and_status_shows_it(config):
    store = StateStore(config.state_file)
    add_run(store, T0, rows=412)
    text, code = render_status(config, T0 + timedelta(minutes=5), tz=UTC)
    assert code == 0
    assert "Watchdog: has never run" in text

    run_watch(config, FakeClock(T0 + timedelta(minutes=15)), [ListNotifier()], tz=UTC)
    text, _ = render_status(config, T0 + timedelta(minutes=20), tz=UTC)
    assert "Watchdog: last ran 2026-03-02 02:15 UTC (5m ago)." in text
    assert (
        "nightly  2026-03-02 02:00 UTC  ok, 412 rows, took 4m  2026-03-03 02:00 UTC  none" in text
    )
    assert "No open findings." in text

    text, _ = render_status(config, T0 + timedelta(hours=3), tz=UTC)
    assert "WARNING: that is longer than 1h" in text  # a dead watchdog is visible


def test_status_lists_open_findings_and_running_jobs(config):
    store = StateStore(config.state_file)
    add_run(store, T0, status=RUNNING)
    text, _ = render_status(config, T0 + timedelta(minutes=70), tz=UTC)
    assert "still running (1h 10m)" in text
    assert "run overdue" in text
    assert "Open findings:\n  - nightly: Still running after 1h 10m" in text


def test_status_with_timed_out_run(config):
    store = StateStore(config.state_file)
    run_id = add_run(store, T0, status=RUNNING)
    store.mark_timed_out(run_id, T0 + timedelta(hours=2), "never reported finishing")
    text, _ = render_status(config, T0 + timedelta(hours=3), tz=UTC)
    assert "timed out" in text


def test_status_without_state_file(config):
    text, code = render_status(config, T0, tz=UTC)
    assert code == EXIT_STATE_PROBLEM
    assert "Cannot read the state file" in text


def test_status_for_a_job_that_never_ran(tmp_path):
    cfg = make_config(
        tmp_path,
        "state_file: s.sqlite\njobs:\n  nightly: {cron: '0 2 * * *'}\n"
        "  weekly: {cron: '0 3 * * 0'}\n",
    )
    add_run(StateStore(cfg.state_file), T0)
    text, _ = render_status(cfg, T0 + timedelta(minutes=10), tz=UTC)
    assert "weekly   never" in text
