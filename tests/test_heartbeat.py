from __future__ import annotations

import csv
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import make_config

from relkit.clock import FakeClock, SystemClock
from relkit.config import ConfigError
from relkit.heartbeat import monitored, run, summarize_exception
from relkit.state import FAILED, OK, SUSPECT, StateStore

CHECKED_YAML = """\
state_file: state.sqlite
jobs:
  nightly:
    cron: "0 2 * * *"
    checks:
      output_file: out.csv
      min_rows: 3
      required_columns: [claim_id, payer_id]
"""


def write_csv(path: Path, rows: int, columns: tuple[str, ...] = ("claim_id", "payer_id")) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(columns)
        for i in range(rows):
            w.writerow([f"SFM-TEST-{i}", "PAYER-A"][: len(columns)])


def test_return_value_passes_through_and_run_is_recorded(config, clock):
    @monitored("nightly", config=config, clock=clock, rows_from=len)
    def job(n: int) -> list[int]:
        clock.advance(minutes=4)
        return list(range(n))

    sentinel = job(7)
    assert sentinel == list(range(7))

    [r] = StateStore(config.state_file).recent_runs("nightly")
    assert r.status == OK
    assert r.row_count == 7
    assert r.duration_s == 240
    assert r.summary is None


def test_decorator_preserves_function_metadata(config, clock):
    @monitored("nightly", config=config, clock=clock)
    def my_job() -> None:
        """Docstring."""

    assert my_job.__name__ == "my_job"
    assert my_job.__doc__ == "Docstring."


def test_exception_passes_through_unchanged_and_is_recorded(config, clock):
    original = ValueError("payer file missing\nsecond line")

    @monitored("nightly", config=config, clock=clock)
    def job() -> None:
        raise original

    with pytest.raises(ValueError) as info:
        job()
    assert info.value is original

    [r] = StateStore(config.state_file).recent_runs("nightly")
    assert r.status == FAILED
    assert r.summary == "ValueError: payer file missing"


def test_context_manager_does_not_swallow_base_exceptions(config, clock):
    with pytest.raises(KeyboardInterrupt), run("nightly", config=config, clock=clock):
        raise KeyboardInterrupt
    [r] = StateStore(config.state_file).recent_runs("nightly")
    assert r.status == FAILED
    assert r.summary == "KeyboardInterrupt"


def test_state_write_failure_does_not_break_the_job(tmp_path, clock, caplog):
    # The "state file" is a directory, so SQLite cannot open it.
    @monitored("nightly", state_file=tmp_path, clock=clock)
    def job() -> str:
        return "extract written"

    with caplog.at_level(logging.WARNING, logger="relkit"):
        assert job() == "extract written"
    assert "could not record start of nightly" in caplog.text
    assert "was not recorded" in caplog.text


def test_state_write_failure_keeps_the_jobs_own_exception(tmp_path, clock, caplog):
    with pytest.raises(ZeroDivisionError), run("nightly", state_file=tmp_path, clock=clock):
        1 / 0  # noqa: B018
    assert "could not record start" in caplog.text


def test_failure_on_finish_is_only_a_warning(config, clock, monkeypatch, caplog):
    def boom(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(StateStore, "finish_run", boom)
    with run("nightly", config=config, clock=clock) as r:
        r.rows = 5
    assert r.status == OK
    assert "could not record end of nightly: disk full" in caplog.text


def test_rows_from_failure_is_logged_and_result_kept(config, clock, caplog):
    @monitored("nightly", config=config, clock=clock, rows_from=lambda result: result["rows"])
    def job() -> str:
        return "not a dict"

    assert job() == "not a dict"
    assert "rows_from failed for nightly" in caplog.text


def test_failed_output_check_marks_run_suspect(tmp_path, clock):
    cfg = make_config(tmp_path, CHECKED_YAML)
    with run("nightly", config=cfg, clock=clock) as r:
        write_csv(tmp_path / "out.csv", rows=2)
    assert r.status == SUSPECT
    assert r.rows == 2  # counted from the output file because the job did not report it
    assert r.summary == "only 2 rows (expected at least 3)"
    [stored] = StateStore(cfg.state_file).recent_runs("nightly")
    assert stored.status == SUSPECT
    assert stored.row_count == 2


def test_passing_output_checks_mark_run_ok(tmp_path, clock):
    cfg = make_config(tmp_path, CHECKED_YAML)
    with run("nightly", config=cfg, clock=clock) as r:
        write_csv(tmp_path / "out.csv", rows=5)
    assert r.status == OK
    assert r.check_failures == []


def test_output_file_reported_at_runtime_overrides_config(tmp_path, clock):
    cfg = make_config(tmp_path, CHECKED_YAML)
    other = tmp_path / "other.csv"
    with run("nightly", config=cfg, clock=clock) as r:
        write_csv(other, rows=4, columns=("claim_id",))
        r.output_file = other
    assert r.status == SUSPECT
    assert r.summary == "missing required column(s): payer_id"


def test_check_crash_is_reported_as_suspect_not_raised(tmp_path, clock, monkeypatch):
    cfg = make_config(tmp_path, CHECKED_YAML)
    write_csv(tmp_path / "out.csv", rows=5)

    def broken(*args: object, **kwargs: object) -> list[str]:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr("relkit.heartbeat.run_checks", broken)
    with run("nightly", config=cfg, clock=clock) as r:
        r.rows = 5
    assert r.status == SUSPECT
    assert r.summary is not None and r.summary.startswith("checks could not run")


def test_row_count_failure_is_only_a_warning(tmp_path, clock, monkeypatch, caplog):
    cfg = make_config(tmp_path, CHECKED_YAML)
    write_csv(tmp_path / "out.csv", rows=5)

    def broken(path: Path) -> int:
        raise OSError("locked")

    monkeypatch.setattr("relkit.heartbeat.count_csv_rows", broken)
    with run("nightly", config=cfg, clock=clock):
        pass
    assert "could not count rows" in caplog.text


def test_unknown_job_fails_fast_at_decoration(config):
    with pytest.raises(ConfigError, match="unknown job 'nightly-extrct'"):
        monitored("nightly-extrct", config=config)


def test_config_path_is_accepted(tmp_path, clock):
    path = tmp_path / "relkit.yaml"
    path.write_text(CHECKED_YAML, encoding="utf-8")

    @monitored("nightly", config=path, clock=clock, rows_from=lambda _: 9)
    def job() -> None:
        write_csv(tmp_path / "out.csv", rows=9)

    job()
    assert StateStore(tmp_path / "state.sqlite").recent_runs("nightly")[0].status == OK


def test_run_requires_config_or_state_file():
    with pytest.raises(ValueError, match="config="):
        run("nightly")


def test_summary_is_truncated():
    text = summarize_exception(RuntimeError("x" * 500))
    assert len(text) == 200
    assert text.endswith("...")


def test_fake_clock_rejects_naive_datetimes_and_moves_only_when_told():
    with pytest.raises(ValueError, match="naive"):
        FakeClock(datetime(2026, 1, 1))
    clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
    assert clock.now() == clock.now()
    assert clock.advance(timedelta(hours=1)).hour == 1
    assert SystemClock().now().tzinfo is UTC
