from __future__ import annotations

from datetime import UTC, timedelta, timezone

from conftest import T0

from relkit.display import fmt_time, table


def test_fmt_time_short_and_long_zone_names():
    assert fmt_time(None) == "never"
    assert fmt_time(T0, UTC) == "2026-03-02 02:00 UTC"
    pacific = timezone(timedelta(hours=-8), "Pacific Standard Time")
    assert fmt_time(T0, pacific) == "2026-03-01 18:00 UTC-08:00"
    india = timezone(timedelta(hours=5, minutes=30))
    assert fmt_time(T0, india) == "2026-03-02 07:30 UTC+05:30"


def test_fmt_time_defaults_to_local_time():
    assert fmt_time(T0).startswith(f"{T0.astimezone():%Y-%m-%d %H:%M}")


def test_table_pads_columns():
    assert table(["A", "BB"], [["xyz", "1"]]) == "A    BB\n---  --\nxyz  1"
