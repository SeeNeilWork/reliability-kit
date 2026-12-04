from __future__ import annotations

import io
import logging
from datetime import UTC, timedelta

import pytest
from conftest import T0, FailingNotifier, ListNotifier, make_config

from relkit.alerts import (
    Alert,
    AlertManager,
    AppriseNotifier,
    ConsoleNotifier,
    FileNotifier,
    NotifierError,
    build_notifiers,
    deliver,
)
from relkit.config import ConfigError
from relkit.state import StateStore
from relkit.watchdog import CRITICAL, WARNING, Finding

MISSED = Finding("nightly", "missed", WARNING, "A run was due and none started.")


@pytest.fixture
def store(config):
    s = StateStore(config.state_file)
    s.initialize(T0)
    return s


def manager(store, notifier, escalate_after=3):
    return AlertManager(store, [notifier], escalate_after, tz=UTC)


def at(n: int):
    return T0 + timedelta(minutes=15 * n)


def test_new_finding_is_sent_then_quiet_while_unchanged(store):
    n = ListNotifier()
    m = manager(store, n)
    [e] = m.process([MISSED], at(0))
    assert (e.reason, e.action) == ("new", "sent")
    assert n.sent[0].title == "WARNING nightly: missed run"
    for i in (1, 2):
        [e] = m.process([MISSED], at(i))
        assert (e.reason, e.action, e.repeats) == ("repeat", "suppressed", i)
    assert len(n.sent) == 1


def test_escalates_once_after_n_repeats(store):
    n = ListNotifier()
    m = manager(store, n, escalate_after=3)
    actions = [m.process([MISSED], at(i))[0] for i in range(7)]
    assert [(e.reason, e.action) for e in actions] == [
        ("new", "sent"),
        ("repeat", "suppressed"),
        ("repeat", "suppressed"),
        ("escalated", "sent"),
        ("repeat", "suppressed"),
        ("repeat", "suppressed"),
        ("repeat", "suppressed"),
    ]
    assert n.sent[1].title == "ESCALATED nightly: missed run is still unresolved"
    assert "unchanged for 3 more watchdog checks" in n.sent[1].body


def test_escalation_can_be_disabled(store):
    n = ListNotifier()
    m = manager(store, n, escalate_after=0)
    for i in range(10):
        m.process([MISSED], at(i))
    assert len(n.sent) == 1


def test_changed_severity_or_kind_is_sent_and_resets_repeats(store):
    n = ListNotifier()
    m = manager(store, n)
    m.process([MISSED], at(0))
    m.process([MISSED], at(1))
    worse = Finding("nightly", "missed", CRITICAL, "still nothing")
    [e] = m.process([worse], at(2))
    assert (e.reason, e.action) == ("changed", "sent")
    assert n.sent[-1].title == "CRITICAL nightly: missed run"
    [e] = m.process([worse], at(3))
    assert e.repeats == 1
    other = Finding("nightly", "failed", WARNING, "boom")
    [e] = m.process([other], at(4))
    assert e.reason == "changed"


def test_message_text_change_alone_stays_quiet(store):
    n = ListNotifier()
    m = manager(store, n)
    m.process([Finding("nightly", "overdue", WARNING, "running 1h 5m")], at(0))
    [e] = m.process([Finding("nightly", "overdue", WARNING, "running 1h 20m")], at(1))
    assert e.action == "suppressed"


def test_exactly_one_recovered_message(store):
    n = ListNotifier()
    m = manager(store, n)
    m.process([MISSED], at(0))
    [e] = m.process([], at(1))
    assert (e.reason, e.action) == ("recovered", "sent")
    assert n.sent[-1].title == "RECOVERED nightly: missed run has cleared"
    assert m.process([], at(2)) == []
    assert m.process([], at(3)) == []
    assert len(n.sent) == 2


def test_failed_delivery_is_not_forgotten(store, caplog):
    m = manager(store, FailingNotifier())
    with caplog.at_level(logging.ERROR, logger="relkit"):
        [e] = m.process([MISSED], at(0))
    assert e.action == "failed"
    assert "alert delivery via failing failed: smtp server unreachable" in caplog.text
    assert store.alert_states() == {}  # dedup state only saved after a real delivery

    n = ListNotifier()
    [e] = manager(store, n).process([MISSED], at(1))
    assert (e.reason, e.action) == ("new", "sent")  # retried, not silently dropped


def test_failed_escalation_and_recovery_are_retried(store):
    good = ListNotifier()
    manager(store, good).process([MISSED], at(0))
    for i in (1, 2):
        manager(store, good).process([MISSED], at(i))
    [e] = manager(store, FailingNotifier()).process([MISSED], at(3))
    assert (e.reason, e.action) == ("escalated", "failed")
    [e] = manager(store, good).process([MISSED], at(4))
    assert (e.reason, e.action) == ("escalated", "sent")

    [e] = manager(store, FailingNotifier()).process([], at(5))
    assert (e.reason, e.action) == ("recovered", "failed")
    [e] = manager(store, good).process([], at(6))
    assert (e.reason, e.action) == ("recovered", "sent")


def test_one_failing_notifier_fails_the_delivery_but_others_still_get_it(caplog):
    good = ListNotifier()
    alert = Alert("t", "b", T0)
    assert deliver([FailingNotifier(), good], alert) is False
    assert good.sent == [alert]
    assert deliver([good], alert) is True


# -- notifiers ------------------------------------------------------------------------


def test_console_notifier_format():
    out = io.StringIO()
    ConsoleNotifier(out).send(Alert("WARNING job: missed run", "line one\nline two", T0))
    assert out.getvalue() == (
        "  ALERT  WARNING job: missed run\n         line one\n         line two\n"
    )


def test_file_notifier_appends_utf8(tmp_path):
    path = tmp_path / "alerts.log"
    FileNotifier(path).send(Alert("t1", "café", T0))
    FileNotifier(path).send(Alert("t2", "b", T0))
    text = path.read_text(encoding="utf-8")
    assert "t1" in text and "café" in text and "t2" in text


def test_file_notifier_failure_raises(tmp_path):
    with pytest.raises(OSError):
        FileNotifier(tmp_path).send(Alert("t", "b", T0))  # a directory


class FakeApprise:
    def __init__(self, add_ok=True, notify_ok=True):
        self.add_ok, self.notify_ok, self.calls = add_ok, notify_ok, []

    def Apprise(self):  # noqa: N802 - mimics the apprise module API
        return self

    def add(self, url):
        self.calls.append(("add", url))
        return self.add_ok

    def notify(self, title, body):
        self.calls.append(("notify", title, body))
        return self.notify_ok


def test_apprise_notifier_success():
    fake = FakeApprise()
    AppriseNotifier("json://localhost", fake).send(Alert("t", "b", T0))
    assert fake.calls == [("add", "json://localhost"), ("notify", "t", "b")]


@pytest.mark.parametrize(
    ("fake", "message"),
    [(FakeApprise(add_ok=False), "rejected"), (FakeApprise(notify_ok=False), "not delivered")],
)
def test_apprise_notifier_failures_raise_without_showing_the_url(fake, message):
    with pytest.raises(NotifierError, match=message) as info:
        AppriseNotifier("mailto://user:secret@example.com", fake).send(Alert("t", "b", T0))
    assert "secret" not in str(info.value)


def test_apprise_notifier_uses_real_apprise_module():
    # An unsupported scheme is rejected by real Apprise without any network access.
    with pytest.raises(NotifierError, match="rejected"):
        AppriseNotifier("notarealscheme://nothing").send(Alert("t", "b", T0))


def test_build_notifiers(tmp_path, monkeypatch):
    cfg = make_config(
        tmp_path,
        "state_file: s\nalerts:\n  notify: [console, {file: a.log}, {apprise: 'json://x'},"
        " {apprise_env: RELKIT_TEST_URL}]\njobs:\n  a: {every: 1h}\n",
    )
    monkeypatch.delenv("RELKIT_TEST_URL", raising=False)
    with pytest.raises(ConfigError, match="RELKIT_TEST_URL"):
        build_notifiers(cfg)
    monkeypatch.setenv("RELKIT_TEST_URL", "json://y")
    names = [n.name for n in build_notifiers(cfg)]
    assert names == ["console", "file", "apprise", "apprise"]
