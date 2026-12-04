"""`relkit demo`: a scripted, deterministic five-night story using a fake clock.

It drives the real heartbeat, watchdog and alert code against a temporary state file. Only
the clock and the notifier are swapped: the clock so nothing waits, the notifier so the demo
can print each alert next to the check that produced it.
"""

from __future__ import annotations

import os
import tempfile
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TextIO

from relkit.alerts import Alert, AlertEvent, format_console, kind_label
from relkit.clock import FakeClock
from relkit.config import parse_config
from relkit.heartbeat import run
from relkit.schedule import format_duration
from relkit.status import render_status
from relkit.synthetic import write_extract
from relkit.watchdog import run_watch

JOB = "nightly-extract"
CLINIC = "Sableford Family Medicine"

DEMO_CONFIG = """\
state_file: demo-state.sqlite
state_stale_after: 48h
watchdog_stale_after: 1h
alerts:
  escalate_after: 3
  notify: [console]
jobs:
  nightly-extract:
    cron: "0 2 * * *"
    grace: 30m
    max_duration: 1h
    consecutive_failures: 2
    checks:
      output_file: out/sableford-claims.csv
      min_rows: 300
      required_columns: [claim_id, patient_ref, service_date, payer_id, billed_amount]
      max_blank_share: {payer_id: 0.05}
      max_file_age: 30m
"""


class RecordingNotifier:
    """Keeps alerts in memory; the demo prints them itself, in order."""

    name = "demo"

    def __init__(self) -> None:
        self.sent: list[Alert] = []

    def send(self, alert: Alert) -> None:
        self.sent.append(alert)


def _night(n: int) -> datetime:
    """02:00 UTC on night n (night 1 is 2026-03-02)."""
    return datetime(2026, 3, 1, 2, 0, tzinfo=UTC) + timedelta(days=n)


class _Demo:
    def __init__(self, out: TextIO, workdir: Path) -> None:
        self.out = out
        self.config = parse_config(DEMO_CONFIG, base_dir=workdir)
        self.job = self.config.job(JOB)
        self.clock = FakeClock(_night(1) - timedelta(minutes=10))
        self.notifier = RecordingNotifier()
        self.next_watch = _night(1) + timedelta(minutes=15)
        self.quiet: list[datetime] = []
        self.totals: Counter[str] = Counter()

    # -- output helpers ------------------------------------------------------

    def say(self, text: str = "") -> None:
        self.out.write(text + "\n")

    @staticmethod
    def t(when: datetime) -> str:
        return when.strftime("%m-%d %H:%M")

    def flush_quiet(self) -> None:
        if not self.quiet:
            return
        first, last, n = self.quiet[0], self.quiet[-1], len(self.quiet)
        if n == 1:
            self.say(f"  {self.t(first)}  watchdog: all clear")
        else:
            self.say(f"  {self.t(first)} to {self.t(last)}  watchdog: all clear ({n} checks)")
        self.quiet = []

    def show_event(self, when: datetime, e: AlertEvent) -> None:
        if e.action == "suppressed":
            self.totals["suppressed"] += 1
            if self.config.escalate_after and e.repeats < self.config.escalate_after:
                note = f"repeat {e.repeats} of {self.config.escalate_after} before escalation"
            else:
                note = f"repeat {e.repeats}, already escalated"
            self.say(
                f"  {self.t(when)}  watchdog: SUPPRESSED {e.key}: {kind_label(e.kind)} "
                f"(unchanged, {note})"
            )
            return
        self.totals["sent"] += 1
        self.say(f"  {self.t(when)}  watchdog: SENT {e.reason} alert")
        self.out.write(format_console(Alert(e.title, e.body, when), indent="    "))

    # -- story steps ---------------------------------------------------------

    def watch_until(self, until: datetime) -> None:
        """Run every hourly watchdog check (at :15) up to and including `until`."""
        while self.next_watch <= until:
            when = self.next_watch
            self.clock.set(when)
            result = run_watch(self.config, self.clock, [self.notifier], tz=UTC)
            self.totals["checks"] += 1
            if result.exit_code != 0:  # pragma: no cover - would mean a bug in the demo
                raise RuntimeError(f"watchdog exited {result.exit_code} at {when}")
            if not result.events:
                self.quiet.append(when)
            else:
                self.flush_quiet()
                for event in result.events:
                    self.show_event(when, event)
            self.next_watch += timedelta(hours=1)

    def start_night(self, n: int, title: str) -> datetime:
        start = _night(n)
        self.watch_until(start - timedelta(minutes=1))
        self.flush_quiet()
        self.say()
        self.say(f"Night {n} ({start:%Y-%m-%d}): {title}")
        return start

    def job_runs(self, start: datetime, rows: int, seed: int, minutes: int) -> None:
        self.clock.set(start)
        self.say(f"  {self.t(start)}  job started")
        output = self.job.checks.output_file
        assert output is not None
        with run(JOB, config=self.config, clock=self.clock) as r:
            r.rows = write_extract(output, rows, seed, start.date() - timedelta(days=1))
            finished = self.clock.advance(minutes=minutes)
            os.utime(output, (finished.timestamp(), finished.timestamp()))
        detail = f": {r.summary}" if r.summary else ""
        self.say(f"  {self.t(finished)}  job finished: {r.status}, {r.rows} rows{detail}")

    def job_hangs(self, start: datetime) -> None:
        self.clock.set(start)
        hung = run(JOB, config=self.config, clock=self.clock)
        hung.__enter__()  # the heartbeat records the start; the job never comes back
        self.say(f"  {self.t(start)}  job started, then hangs (no finish is ever recorded)")

    def play(self) -> None:
        job, checks = self.job, self.job.checks
        self.say(f"relkit demo: {CLINIC} nightly claims extract")
        self.say("All data is synthetic and time is simulated (no real waiting). Times are UTC.")
        self.say()
        self.say(
            f"Job {JOB}: {job.schedule.describe()}, grace {format_duration(job.grace)}, "
            f"max duration {format_duration(job.max_duration)}."
        )
        blank_col, blank_max = next(iter(checks.max_blank_share.items()))
        assert checks.max_file_age is not None
        self.say(
            f"Output checks: at least {checks.min_rows} rows, "
            f"{len(checks.required_columns)} required columns, {blank_col} at most "
            f"{blank_max:.0%} blank, file under {format_duration(checks.max_file_age)} old."
        )
        self.say(
            "Watchdog: checks every hour at :15. Unchanged findings stay quiet; escalation "
            f"after {self.config.escalate_after} unchanged checks."
        )

        start = self.start_night(1, "a normal run")
        self.job_runs(start, rows=412, seed=1, minutes=4)

        start = self.start_night(2, "the job hangs")
        self.job_hangs(start)

        start = self.start_night(3, 'the job "succeeds" but writes only 12 rows')
        self.job_runs(start, rows=12, seed=3, minutes=1)

        start = self.start_night(4, "the job does not run at all")
        self.say(f"  {self.t(start)}  nothing starts (its scheduled task was left disabled)")

        start = self.start_night(5, "the job is fixed and runs normally")
        self.job_runs(start, rows=405, seed=5, minutes=4)
        self.watch_until(start + timedelta(minutes=15))
        self.flush_quiet()

        self.say()
        self.say("Final `relkit status`:")
        self.say()
        text, _ = render_status(self.config, self.clock.now(), tz=UTC)
        for line in text.splitlines():
            self.say(f"  {line}".rstrip())
        self.say()
        self.say(
            f"Totals: {self.totals['checks']} watchdog checks, {self.totals['sent']} alerts "
            f"sent, {self.totals['suppressed']} repeats suppressed."
        )


def run_demo(out: TextIO) -> int:
    with tempfile.TemporaryDirectory(prefix="relkit-demo-", ignore_cleanup_errors=True) as tmp:
        _Demo(out, Path(tmp)).play()
    return 0
