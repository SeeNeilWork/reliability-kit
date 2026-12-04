"""Output checks: does the job's output look like real output, not just "it exited 0"?"""

from __future__ import annotations

import csv
from datetime import UTC, datetime
from pathlib import Path

from relkit.config import ChecksConfig
from relkit.schedule import format_duration


def count_csv_rows(path: Path) -> int:
    """Data rows in a CSV file (header excluded)."""
    with path.open(encoding="utf-8", newline="") as fh:
        return max(sum(1 for _ in csv.reader(fh)) - 1, 0)


def run_checks(
    checks: ChecksConfig,
    now: datetime,
    row_count: int | None = None,
    output_file: Path | None = None,
) -> list[str]:
    """Return a plain-English reason for every failed check (empty list = all passed).

    `output_file` overrides the configured file. Column checks read it as a UTF-8 CSV.
    If `row_count` is None and there is an output file, rows are counted from the file.
    """
    failures: list[str] = []
    path = output_file or checks.output_file
    needs_file = bool(checks.required_columns or checks.max_blank_share or checks.max_file_age)

    if path is not None and not path.is_file():
        if needs_file or (checks.min_rows is not None and row_count is None):
            return [f"output file {path.name} was not found"]
        path = None
    if path is None and needs_file:
        return ["no output_file configured or reported, so file checks could not run"]

    if checks.max_file_age is not None and path is not None:
        modified = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
        age = now - modified
        if age > checks.max_file_age:
            failures.append(
                f"output file is {format_duration(age)} old "
                f"(limit {format_duration(checks.max_file_age)})"
            )

    header: list[str] = []
    rows: list[list[str]] = []
    if path is not None and (
        checks.required_columns
        or checks.max_blank_share
        or (checks.min_rows is not None and row_count is None)
    ):
        with path.open(encoding="utf-8", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, [])
            rows = list(reader)
        if row_count is None:
            row_count = len(rows)

    if checks.min_rows is not None:
        if row_count is None:
            failures.append("row count was not reported, so min_rows could not be checked")
        elif row_count < checks.min_rows:
            failures.append(f"only {row_count} rows (expected at least {checks.min_rows})")

    missing = [c for c in checks.required_columns if c not in header]
    if missing:
        failures.append(f"missing required column(s): {', '.join(missing)}")

    for column, limit in checks.max_blank_share.items():
        if column not in header:
            if column not in missing:
                failures.append(f"column {column} not found for blank-value check")
            continue
        if not rows:
            continue
        idx = header.index(column)
        blanks = sum(1 for r in rows if idx >= len(r) or not r[idx].strip())
        share = blanks / len(rows)
        if share > limit:
            failures.append(f"{share:.1%} of {column} values are blank (limit {limit:.1%})")
    return failures
