"""Watchdog: read the state file and config, and work out what is wrong right now.

Each job has at most one open finding: its most serious current problem. That keeps alerts
simple to reason about: a job is either fine or it has one thing wrong with it, and when it
is fine again exactly one "recovered" message goes out.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo

from relkit.alerts import AlertEvent, AlertManager, Notifier, deliver_unsaved
from relkit.clock import Clock
from relkit.config import Config, JobConfig
from relkit.display import fmt_time
from relkit.schedule import format_duration
from relkit.state import FAILED, RUNNING, SUSPECT, TIMED_OUT, Run, StateError, StateStore

log = logging.getLogger("relkit")

WARNING = "warning"
CRITICAL = "critical"
STATE_KEY = "(state file)"
WATCHDOG_KEY = "watchdog_last_run_at"
# A run that starts up to this long before its scheduled time still counts for that slot.
EARLY_TOLERANCE = timedelta(minutes=1)
_TINY = timedelta(microseconds=1)

EXIT_OK = 0
EXIT_DELIVERY_FAILED = 2
EXIT_STATE_PROBLEM = 3


@dataclass(frozen=True)
class Finding:
    key: str
    kind: str
    severity: str
    message: str
    timed_out_run_id: int | None = None


def evaluate_job(
    job: JobConfig,
    runs: list[Run],
    monitored_since: datetime | None,
    now: datetime,
    tz: tzinfo | None = None,
) -> Finding | None:
    """The single most serious problem with `job`, or None. `runs` is most-recent-first."""
    latest = runs[0] if runs else None

    # 1. A run that started but has not finished in time.
    if latest is not None and latest.status == RUNNING:
        elapsed = now - latest.started_at
        if elapsed > job.max_duration + job.grace:
            return Finding(
                job.name,
                "timed_out",
                CRITICAL,
                f"The run that started {fmt_time(latest.started_at, tz)} has not finished after "
                f"{format_duration(elapsed)} (limit {format_duration(job.max_duration)} plus "
                f"{format_duration(job.grace)} grace). It is now recorded as timed out.",
                timed_out_run_id=latest.id,
            )
        if elapsed > job.max_duration:
            return Finding(
                job.name,
                "overdue",
                WARNING,
                f"Still running after {format_duration(elapsed)}; it should finish within "
                f"{format_duration(job.max_duration)}.",
            )

    # 2. The most recent slot whose grace period has fully passed had no run start.
    due = job.schedule.previous(now - job.grace - _TINY)
    if due is not None:
        started = any(r.started_at >= due - EARLY_TOLERANCE for r in runs)
        watched = latest is not None or (monitored_since is not None and monitored_since <= due)
        if not started and watched:
            last = (
                f"The last run started {fmt_time(latest.started_at, tz)}."
                if latest is not None
                else "No run has ever been recorded."
            )
            return Finding(
                job.name,
                "missed",
                WARNING,
                f"A run was due at {fmt_time(due, tz)} and none started within the "
                f"{format_duration(job.grace)} grace period. {last}",
            )

    # 3. How the last finished run ended.
    finished = [r for r in runs if r.status != RUNNING]
    if not finished:
        return None
    last_run = finished[0]
    when = fmt_time(last_run.started_at, tz)
    if last_run.status in (FAILED, TIMED_OUT):
        streak = 0
        for r in finished:
            if r.status not in (FAILED, TIMED_OUT):
                break
            streak += 1
        if streak >= job.consecutive_failures:
            return Finding(
                job.name,
                "consecutive_failures",
                CRITICAL,
                f"The last {streak} runs all failed. Latest ({when}): {last_run.summary}",
            )
        if last_run.status == TIMED_OUT:
            return Finding(
                job.name,
                "timed_out",
                CRITICAL,
                f"The run that started {when} never reported finishing and was recorded as "
                "timed out.",
            )
        return Finding(
            job.name, "failed", WARNING, f"The run that started {when} failed: {last_run.summary}"
        )
    if last_run.status == SUSPECT:
        return Finding(
            job.name,
            "suspect",
            WARNING,
            f"The run that started {when} finished, but its output looks wrong: {last_run.summary}",
        )
    return None


def evaluate_state_freshness(
    last_write: datetime | None, now: datetime, stale_after: timedelta, tz: tzinfo | None = None
) -> Finding | None:
    if last_write is None or now - last_write <= stale_after:
        return None
    return Finding(
        STATE_KEY,
        "state_stale",
        WARNING,
        f"No job has written to the state file since {fmt_time(last_write, tz)} "
        f"(more than {format_duration(stale_after)}). Check that jobs and the watchdog point "
        "at the same state file.",
    )


def evaluate(
    config: Config, store: StateStore, now: datetime, tz: tzinfo | None = None
) -> list[Finding]:
    """All current findings. Raises StateError if the state file cannot be read."""
    store.check_readable()
    created = store.get_time("created_at")
    findings: list[Finding] = []
    for name in sorted(config.jobs):
        finding = evaluate_job(config.jobs[name], store.recent_runs(name), created, now, tz)
        if finding is not None:
            findings.append(finding)
    last_write = store.get_time("last_job_write_at") or created
    stale = evaluate_state_freshness(last_write, now, config.state_stale_after, tz)
    if stale is not None:
        findings.append(stale)
    return findings


@dataclass
class WatchResult:
    findings: list[Finding]
    events: list[AlertEvent] = field(default_factory=list)
    exit_code: int = EXIT_OK


def run_watch(
    config: Config, clock: Clock, notifiers: list[Notifier], tz: tzinfo | None = None
) -> WatchResult:
    """One watchdog pass: evaluate, alert on what changed, and record the watchdog heartbeat."""
    now = clock.now()
    store = StateStore(config.state_file)
    try:
        findings = evaluate(config, store, now, tz)
    except StateError as exc:
        # Without a readable state file there is no dedup state, so alert every time.
        finding = Finding(
            STATE_KEY,
            "state_unreadable",
            CRITICAL,
            f"{exc}. Jobs cannot be checked until this is fixed.",
        )
        log.error("relkit: %s", exc)
        event = deliver_unsaved(finding, notifiers, now, tz)
        code = EXIT_STATE_PROBLEM if event.action == "sent" else EXIT_DELIVERY_FAILED
        return WatchResult([finding], [event], code)

    result = WatchResult(findings)
    try:
        for f in findings:
            if f.timed_out_run_id is not None:
                store.mark_timed_out(
                    f.timed_out_run_id, now, "never reported finishing; marked timed out"
                )
        manager = AlertManager(store, notifiers, config.escalate_after, tz)
        result.events = manager.process(findings, now)
        store.set_time(WATCHDOG_KEY, now)
    except StateError as exc:
        log.error("relkit: could not update the state file: %s", exc)
        result.exit_code = EXIT_STATE_PROBLEM
    if any(e.action == "failed" for e in result.events):
        result.exit_code = EXIT_DELIVERY_FAILED
    return result
