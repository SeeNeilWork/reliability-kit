from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from relkit.alerts import Alert
from relkit.clock import FakeClock
from relkit.config import Config, parse_config

T0 = datetime(2026, 3, 2, 2, 0, tzinfo=UTC)  # a scheduled slot for the test job

BASE_YAML = """\
state_file: state.sqlite
state_stale_after: 48h
alerts:
  escalate_after: 3
  notify: [console]
jobs:
  nightly:
    cron: "0 2 * * *"
    grace: 30m
    max_duration: 1h
    consecutive_failures: 2
"""


def make_config(tmp_path: Path, text: str = BASE_YAML) -> Config:
    return parse_config(text, base_dir=tmp_path)


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return make_config(tmp_path)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(T0)


class ListNotifier:
    name = "list"

    def __init__(self) -> None:
        self.sent: list[Alert] = []

    def send(self, alert: Alert) -> None:
        self.sent.append(alert)


class FailingNotifier:
    name = "failing"

    def send(self, alert: Alert) -> None:
        raise RuntimeError("smtp server unreachable")
