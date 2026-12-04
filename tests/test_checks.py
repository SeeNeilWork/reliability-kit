from __future__ import annotations

import csv
import os
from datetime import timedelta
from pathlib import Path

from conftest import T0

from relkit.checks import count_csv_rows, run_checks
from relkit.config import ChecksConfig


def write(path: Path, header: list[str], rows: list[list[str]]) -> Path:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)
    os.utime(path, (T0.timestamp(), T0.timestamp()))
    return path


def test_min_rows_boundary():
    checks = ChecksConfig(min_rows=300)
    assert run_checks(checks, T0, row_count=300) == []
    assert run_checks(checks, T0, row_count=299) == ["only 299 rows (expected at least 300)"]


def test_min_rows_without_a_count_is_a_failure():
    assert run_checks(ChecksConfig(min_rows=1), T0) == [
        "row count was not reported, so min_rows could not be checked"
    ]


def test_rows_counted_from_file_when_not_reported(tmp_path):
    f = write(tmp_path / "x.csv", ["a"], [["1"], ["2"]])
    assert count_csv_rows(f) == 2
    assert run_checks(ChecksConfig(min_rows=3), T0, output_file=f) == [
        "only 2 rows (expected at least 3)"
    ]


def test_required_columns(tmp_path):
    f = write(tmp_path / "x.csv", ["claim_id"], [["1"]])
    checks = ChecksConfig(required_columns=("claim_id", "payer_id", "billed_amount"))
    assert run_checks(checks, T0, output_file=f) == [
        "missing required column(s): payer_id, billed_amount"
    ]


def test_blank_share_at_limit_passes_and_above_fails(tmp_path):
    rows = [["PAYER-A"]] * 19 + [[""]]  # exactly 5% blank
    f = write(tmp_path / "x.csv", ["payer_id"], rows)
    assert run_checks(ChecksConfig(max_blank_share={"payer_id": 0.05}), T0, output_file=f) == []
    f = write(tmp_path / "y.csv", ["payer_id"], [*rows[:-2], [" "], [""]])  # 10% blank
    assert run_checks(ChecksConfig(max_blank_share={"payer_id": 0.05}), T0, output_file=f) == [
        "10.0% of payer_id values are blank (limit 5.0%)"
    ]


def test_blank_share_for_missing_column_and_empty_file(tmp_path):
    f = write(tmp_path / "x.csv", ["claim_id"], [["1"]])
    assert run_checks(ChecksConfig(max_blank_share={"payer_id": 0.1}), T0, output_file=f) == [
        "column payer_id not found for blank-value check"
    ]
    empty = write(tmp_path / "e.csv", ["payer_id"], [])
    assert run_checks(ChecksConfig(max_blank_share={"payer_id": 0.1}), T0, output_file=empty) == []


def test_file_age_boundary(tmp_path):
    f = write(tmp_path / "x.csv", ["a"], [["1"]])
    checks = ChecksConfig(max_file_age=timedelta(minutes=30))
    assert run_checks(checks, T0 + timedelta(minutes=30), output_file=f) == []
    assert run_checks(checks, T0 + timedelta(minutes=30, seconds=1), output_file=f) == [
        "output file is 30m 1s old (limit 30m)"
    ]


def test_missing_output_file(tmp_path):
    checks = ChecksConfig(required_columns=("a",))
    assert run_checks(checks, T0, output_file=tmp_path / "gone.csv") == [
        "output file gone.csv was not found"
    ]
    assert run_checks(checks, T0) == [
        "no output_file configured or reported, so file checks could not run"
    ]


def test_missing_file_is_ignored_when_only_a_reported_count_is_checked(tmp_path):
    checks = ChecksConfig(min_rows=1, output_file=tmp_path / "gone.csv")
    assert run_checks(checks, T0, row_count=5) == []
