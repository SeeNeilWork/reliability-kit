# relkit: a reliability kit for scheduled jobs

relkit is a small Python library and command-line tool that lets you see what your scheduled
jobs are doing without a monitoring platform. A nightly data extract, a report build or a sync
can be wrapped in a few lines, and relkit will tell you when it stops running, hangs, or
"succeeds" with output that is obviously wrong.

This is version 1, a portfolio project. The demo uses a fictional clinic and synthetic data.

## The problem: no news is not good news

Scheduled jobs tend to fail without anyone noticing:

- **The job stops running.** Someone disables the scheduled task, a server is rebuilt, or a
  password expires. Nothing errors, because nothing runs.
- **The job hangs.** It starts, then waits forever on a locked file or a dead network share.
- **The job "succeeds" with bad output.** It exits normally but writes 12 rows instead of
  400, or a key column comes back blank.

In all three cases the usual signal is silence, and silence looks the same as success. People
downstream only find out when a report is wrong or a file never arrives. relkit makes that
silence visible. It also tries hard not to flood you with repeat alerts, because alerts that
fire constantly get ignored.

## What each piece does

| Piece | What it does |
|---|---|
| **Heartbeat** (`relkit.run`, `relkit.monitored`) | Records every run of a job in a small SQLite state file: start, end, status (`ok`, `failed`, `timed_out`, `ok_but_suspect`), duration, row count and a short error summary. If the state file can't be written, it logs a warning and the job carries on. The job's return value and exceptions always pass through unchanged. |
| **Output checks** | Optional checks from the config, run when a job finishes: a minimum row count, required columns, a maximum share of blank values in a column, and a maximum age for the output file. A failed check marks the run `ok_but_suspect`, and the watchdog alerts on it. |
| **Watchdog** (`relkit watch`) | Runs on its own schedule (every 15 minutes, for example). It reads the state file and config and reports **missed runs**, runs that are **overdue** or have **timed out (hung)**, **failed** and **repeatedly failed** runs, **suspect output**, and a **state file that is unreadable or stale**. It also records a heartbeat of its own, so `relkit status` can show when a watchdog has stopped running. |
| **Exception-only alerts** | A finding is sent when it is new or its severity changes. While it stays the same, relkit stays quiet. After N unchanged checks it sends one escalation, and when the problem clears it sends one "recovered" message. The dedup state lives in the same SQLite file. If an alert can't be delivered, the error is logged and `relkit watch` exits with code 2. |
| **CLI** | `relkit watch`, `relkit status` (a plain-English table of jobs, last run, next expected run and open findings) and `relkit demo`. |

Each job has at most **one open finding at a time**, which is its most serious current
problem. A job that has had a bad week still produces exactly one "recovered" message when
it is healthy again.

## The demo story

`relkit demo` replays five nights of a fictional clinic's nightly claims extract,
**Sableford Family Medicine**. It runs the real heartbeat, watchdog and alert code against a
temporary state file. Only the clock is simulated, so nothing actually waits and the output is
the same on every run. The watchdog checks once an hour at :15.

1. **Night 1:** the job runs normally (412 rows). Every check is all clear.
2. **Night 2:** the job hangs. It is flagged **overdue** after 1h, then **timed out** after
   1h + 30m grace. The repeats are suppressed and one escalation goes out.
3. **Night 3:** the job "succeeds" but writes 12 rows instead of about 400. The run is flagged
   **suspect output**.
4. **Night 4:** the job doesn't run at all. A **missed run** alert goes out, then an
   escalation.
5. **Night 5:** the job runs normally again and **one recovered** alert is sent.

An excerpt of the real output (the full run is in [docs/demo-output.txt](docs/demo-output.txt)):

```text
Night 4 (2026-03-05): the job does not run at all
  03-05 02:00  nothing starts (its scheduled task was left disabled)
  03-05 02:15  watchdog: SUPPRESSED nightly-extract: suspect output (unchanged, repeat 24, already escalated)
  03-05 03:15  watchdog: SENT changed alert
    ALERT  WARNING nightly-extract: missed run
           A run was due at 2026-03-05 02:00 UTC and none started within the 30m grace period. The last run started 2026-03-04 02:00 UTC.
  03-05 04:15  watchdog: SUPPRESSED nightly-extract: missed run (unchanged, repeat 1 of 3 before escalation)
  03-05 05:15  watchdog: SUPPRESSED nightly-extract: missed run (unchanged, repeat 2 of 3 before escalation)
  03-05 06:15  watchdog: SENT escalated alert
    ALERT  ESCALATED nightly-extract: missed run is still unresolved
           A run was due at 2026-03-05 02:00 UTC and none started within the 30m grace period. The last run started 2026-03-04 02:00 UTC.
           First alerted 2026-03-05 03:15 UTC; unchanged for 3 more watchdog checks.
...
Night 5 (2026-03-06): the job is fixed and runs normally
  03-06 02:00  job started
  03-06 02:04  job finished: ok, 405 rows
  03-06 02:15  watchdog: SENT recovered alert
    ALERT  RECOVERED nightly-extract: missed run has cleared
           nightly-extract looks healthy again. The problem was first alerted 2026-03-05 03:15 UTC.
...
Totals: 97 watchdog checks, 8 alerts sent, 64 repeats suppressed.
```

To regenerate the golden file after an intentional change (a test checks that the file
matches the demo exactly):

```bash
relkit demo --write docs/demo-output.txt
```

## Quick start

```bash
pip install -e .          # from a clone of this repo (Python 3.11+)
relkit demo               # see the story above
```

Wrap your own job. The code change is just these few lines, plus a small YAML config file (see
the config reference below):

```python
from relkit import run

with run("nightly-extract", config="relkit.yaml") as r:
    r.rows = build_my_extract()  # your existing code; report a row count if you have one
    r.output_file = "out/claims.csv"  # optional; otherwise the config's output_file is used
```

Or use the decorator:

```python
from relkit import monitored


@monitored("nightly-extract", config="relkit.yaml", rows_from=len)
def build_my_extract() -> list[dict]: ...
```

Then schedule the watchdog separately, for example every 15 minutes:

```bash
# cron (Linux/macOS)
*/15 * * * * relkit -c /path/to/relkit.yaml watch

# Windows Task Scheduler: a task that runs every 15 minutes with
#   program:   relkit
#   arguments: -c C:\path\to\relkit.yaml watch
```

`relkit -c relkit.yaml status` shows where things stand at any time. A complete example is
in [examples/](examples/) (`python examples/nightly_extract.py`, then
`relkit -c examples/relkit.yaml status`).

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Finished normally. Findings may be open, but every alert was delivered. |
| 1 | Config error: the file is missing, the YAML is invalid, a job is unknown, or an interval or cron is bad. |
| 2 | At least one alert could not be delivered. |
| 3 | The state file is missing, unreadable, or could not be updated. |

## Config reference

```yaml
state_file: relkit-state.sqlite   # required; relative paths are resolved from the config's folder
state_stale_after: 48h            # alert if no job has written to the state file for this long
watchdog_stale_after: 1h          # `relkit status` warns if the watchdog hasn't run for this long

alerts:
  escalate_after: 3               # unchanged checks before one escalation (0 = never escalate)
  notify:                         # every notifier gets every alert
    - console                     # print to stdout
    - file: alerts.log            # append to a UTF-8 text file
    - apprise: "json://localhost" # any Apprise URL (email, Slack, Teams, ntfy, ...)
    - apprise_env: RELKIT_APPRISE_URL  # same, but the URL is read from an environment variable

jobs:
  nightly-extract:
    cron: "0 2 * * *"             # five-field cron, evaluated in UTC ...
    # every: 24h                  # ... or a fixed interval instead of cron
    # anchor: "2026-01-01T02:00:00+00:00"  # optional start point for `every` (default: UTC epoch)
    grace: 30m                    # how late a run may start (default 15m)
    max_duration: 1h              # longer than this = overdue (default 1h)
                                  # longer than max_duration + grace = timed out (hung)
    consecutive_failures: 2       # this many failed or timed-out runs in a row = critical (default 2)
    checks:                       # all optional
      output_file: out/claims.csv # CSV read as UTF-8 for the column and age checks
      min_rows: 300
      required_columns: [claim_id, payer_id]
      max_blank_share:
        payer_id: 0.05            # at most 5% blank
      max_file_age: 30m           # output must have been written within this long of the run ending
```

Durations are written like `90s`, `15m`, `1h30m` or `2d`. Cron supports numbers, `*`, ranges
(`1-5`), lists (`1,15`) and steps (`*/15`). Names like `MON` are not supported. Unknown keys,
bad durations, bad cron expressions and unknown job names all stop with a plain error message.

### How the findings are decided

- **Missed:** the most recent scheduled time whose grace period has fully passed had no run
  start (a run that starts up to one minute early still counts). A check at exactly
  `due + grace` is not missed yet; one second later it is. Slots from before the state file
  existed are ignored.
- **Overdue / timed out:** a run is still in progress after `max_duration` (warning) or after
  `max_duration + grace` (critical). At that point the watchdog records the run as `timed_out`.
  If the job does finish later, its real result overwrites that.
- **Failed / repeated failures:** the last finished run failed (warning), or the last
  `consecutive_failures` runs all failed or timed out (critical).
- **Suspect output:** the last run finished but at least one output check failed.
- **State file unreadable / stale:** the file is missing or isn't a relkit SQLite file, or no
  job has written to it for `state_stale_after`. Without a readable state file there is no
  dedup state, so this alert is sent on every watchdog pass until it is fixed.

## Honest limitations

- **Single machine.** Jobs and the watchdog share one SQLite file, so they need to run on the
  same machine (or reliably share the file). There's no server, network protocol or
  multi-host coordination.
- **SQLite state.** That's fine for a handful of jobs that run every few minutes or less often.
  It isn't built for high-frequency or high-volume event streams.
- **The watchdog doesn't schedule itself.** Something else (cron, Windows Task Scheduler,
  systemd timers) has to run `relkit watch`. If that schedule dies, `relkit status` shows that
  the watchdog is stale, but nothing pushes an alert about it, because the watchdog is the
  part that sends alerts. Monitoring the watchdog itself still needs something external.
- **The heartbeat can't stop a hung job.** It only records what happened. Killing a stuck
  process is up to your scheduler.
- **Cron is evaluated in UTC** and covers only the common subset described above. Times are
  shown in the machine's local time.
- **Output checks read CSV files.** Other formats need the job to report a row count itself.
- **This isn't a replacement for a real monitoring platform.** There are no dashboards, no
  metrics history, no on-call rotation and no high availability. relkit is for the gap where
  you have a few important scheduled jobs and no monitoring at all.
- **v1, synthetic demo only.** The demo clinic and every row it generates are fictional, with
  obviously fake IDs (`SFM-TEST-...`, `FAKE-PT-...`). relkit hasn't been used in production.

## Development

```bash
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
ruff check . && ruff format --check .
pytest --cov
```

The tests never sleep and never depend on the real date. All time logic goes through an
injectable clock (`relkit.clock.FakeClock`), and UTC is used internally. CI runs ruff and
pytest on Ubuntu and Windows with Python 3.11 and 3.12.

## Credits and licenses

- relkit is released under the [MIT License](LICENSE), copyright SeeNeilWork.
- Alert delivery uses [Apprise](https://github.com/caronc/apprise) by Chris Caron
  (BSD-2-Clause), which supports dozens of notification services through one URL format.
- Config parsing uses [PyYAML](https://pyyaml.org/) (MIT).
- Tests use [pytest](https://pytest.org/) and [pytest-cov](https://github.com/pytest-dev/pytest-cov)
  (MIT), and linting uses [Ruff](https://github.com/astral-sh/ruff) (MIT).
