"""`relkit status`: a plain-English view of every job. Read-only."""

from __future__ import annotations

from datetime import datetime, timedelta, tzinfo

from relkit.alerts import kind_label
from relkit.config import Config
from relkit.display import fmt_time, table
from relkit.schedule import format_duration
from relkit.state import RUNNING, Run, StateError, StateStore
from relkit.watchdog import EXIT_OK, EXIT_STATE_PROBLEM, WATCHDOG_KEY, evaluate

_RESULT_WORDS = {
    "ok": "ok",
    "failed": "failed",
    "timed_out": "timed out",
    "ok_but_suspect": "suspect output",
}


def _result(run: Run, now: datetime) -> str:
    if run.status == RUNNING:
        return f"still running ({format_duration(now - run.started_at)})"
    parts = [_RESULT_WORDS.get(run.status, run.status)]
    if run.row_count is not None:
        parts.append(f"{run.row_count} rows")
    if run.duration_s is not None and run.status != "timed_out":
        parts.append(f"took {format_duration(timedelta(seconds=run.duration_s))}")
    return ", ".join(parts)


def render_status(config: Config, now: datetime, tz: tzinfo | None = None) -> tuple[str, int]:
    store = StateStore(config.state_file)
    try:
        findings = {f.key: f for f in evaluate(config, store, now, tz)}
        watchdog_at = store.get_time(WATCHDOG_KEY)
        last_runs = {name: store.recent_runs(name, 1) for name in config.jobs}
    except StateError as exc:
        return (
            f"relkit status at {fmt_time(now, tz)}\n\nCannot read the state file: {exc}\n"
            "No job has recorded a run yet, or the path in the config is wrong.",
            EXIT_STATE_PROBLEM,
        )

    lines = [f"relkit status at {fmt_time(now, tz)}", ""]
    if watchdog_at is None:
        lines.append(
            "Watchdog: has never run against this state file. Schedule `relkit watch` "
            "with cron or Task Scheduler."
        )
    else:
        ago = now - watchdog_at
        line = f"Watchdog: last ran {fmt_time(watchdog_at, tz)} ({format_duration(ago)} ago)."
        if ago > config.watchdog_stale_after:
            line += (
                f" WARNING: that is longer than {format_duration(config.watchdog_stale_after)};"
                " check that its schedule is still running."
            )
        lines.append(line)
    lines.append("")

    rows = []
    for name in sorted(config.jobs):
        job = config.jobs[name]
        runs = last_runs[name]
        finding = findings.get(name)
        rows.append(
            [
                name,
                fmt_time(runs[0].started_at, tz) if runs else "never",
                _result(runs[0], now) if runs else "-",
                fmt_time(job.schedule.next_after(now), tz),
                kind_label(finding.kind) if finding else "none",
            ]
        )
    lines.append(table(["JOB", "LAST RUN", "RESULT", "NEXT EXPECTED", "OPEN FINDING"], rows))
    lines.append("")
    if findings:
        lines.append("Open findings:")
        for key in sorted(findings):
            lines.append(f"  - {key}: {findings[key].message}")
    else:
        lines.append("No open findings.")
    return "\n".join(lines), EXIT_OK
