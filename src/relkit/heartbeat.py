"""Heartbeat: record every run of a job without ever getting in the job's way.

    with run("nightly-extract", config="relkit.yaml") as r:
        r.rows = write_extract()

    @monitored("nightly-extract", config="relkit.yaml", rows_from=len)
    def nightly_extract(): ...

The wrapped job's return value and exceptions always pass through untouched. If the state
file cannot be written, relkit logs a warning and the job carries on.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import Any, ParamSpec, TypeVar

from relkit.checks import count_csv_rows, run_checks
from relkit.clock import Clock, SystemClock
from relkit.config import ChecksConfig, Config, load_config
from relkit.state import FAILED, OK, SUSPECT, StateStore

log = logging.getLogger("relkit")

P = ParamSpec("P")
R = TypeVar("R")

SUMMARY_LIMIT = 200


@dataclass
class RunHandle:
    """What the job can tell relkit about this run, and what relkit recorded."""

    job: str
    started_at: datetime
    rows: int | None = None
    output_file: Path | None = None
    run_id: int | None = None
    status: str | None = None
    summary: str | None = None
    check_failures: list[str] = field(default_factory=list)


def summarize_exception(exc: BaseException) -> str:
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    summary = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    return summary if len(summary) <= SUMMARY_LIMIT else summary[: SUMMARY_LIMIT - 3] + "..."


def _resolve(
    job: str, config: Config | str | Path | None, state_file: str | Path | None
) -> tuple[Path, ChecksConfig]:
    """Bad config is a setup mistake, so it fails fast with a ConfigError."""
    if config is not None:
        cfg = config if isinstance(config, Config) else load_config(config)
        return cfg.state_file, cfg.job(job).checks
    if state_file is not None:
        return Path(state_file), ChecksConfig()
    raise ValueError("pass either config= (path or Config) or state_file=")


class run:  # noqa: N801 - reads naturally as `with run(...)`
    """Context manager that records one run of `job`."""

    def __init__(
        self,
        job: str,
        *,
        config: Config | str | Path | None = None,
        state_file: str | Path | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.job = job
        self.state_path, self.checks = _resolve(job, config, state_file)
        self.clock = clock or SystemClock()
        self.store = StateStore(self.state_path)
        self.handle: RunHandle | None = None

    def __enter__(self) -> RunHandle:
        now = self.clock.now()
        self.handle = RunHandle(job=self.job, started_at=now)
        try:
            self.handle.run_id = self.store.start_run(self.job, now)
        except Exception as exc:  # never let bookkeeping break the job
            log.warning("relkit: could not record start of %s: %s", self.job, exc)
        return self.handle

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        try:
            self._finish(exc)
        except Exception as err:  # pragma: no cover - _finish already guards each step
            log.warning("relkit: could not record end of %s: %s", self.job, err)
        return False  # never swallow the job's exception

    def _finish(self, exc: BaseException | None) -> None:
        handle = self.handle
        assert handle is not None
        now = self.clock.now()
        output = handle.output_file or self.checks.output_file

        if handle.rows is None and output is not None and exc is None:
            try:
                if Path(output).is_file():
                    handle.rows = count_csv_rows(Path(output))
            except Exception as err:
                log.warning("relkit: could not count rows in output of %s: %s", self.job, err)

        if exc is not None:
            handle.status, handle.summary = FAILED, summarize_exception(exc)
        else:
            if self.checks.any:
                try:
                    handle.check_failures = run_checks(
                        self.checks,
                        now,
                        row_count=handle.rows,
                        output_file=Path(output) if output else None,
                    )
                except Exception as err:
                    handle.check_failures = [f"checks could not run: {err}"]
            if handle.check_failures:
                handle.status, handle.summary = SUSPECT, "; ".join(handle.check_failures)
            else:
                handle.status, handle.summary = OK, None

        if handle.run_id is None:
            log.warning("relkit: run of %s was not recorded (start was not saved)", self.job)
            return
        try:
            self.store.finish_run(handle.run_id, now, handle.status, handle.rows, handle.summary)
        except Exception as err:
            log.warning("relkit: could not record end of %s: %s", self.job, err)


def monitored(
    job: str,
    *,
    config: Config | str | Path | None = None,
    state_file: str | Path | None = None,
    clock: Clock | None = None,
    rows_from: Callable[[Any], int | None] | None = None,
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Decorator form of `run`. `rows_from(result)` may derive the row count from the return
    value (for example `rows_from=len`)."""
    resolved = config if config is None or isinstance(config, Config) else load_config(config)
    _resolve(job, resolved, state_file)  # validate now, at decoration time

    def decorate(fn: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(fn)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            with run(job, config=resolved, state_file=state_file, clock=clock) as r:
                result = fn(*args, **kwargs)
                if rows_from is not None:
                    try:
                        r.rows = rows_from(result)
                    except Exception as err:
                        log.warning("relkit: rows_from failed for %s: %s", job, err)
                return result

        return wrapper

    return decorate
