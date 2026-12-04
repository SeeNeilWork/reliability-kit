"""Exception-only alerting.

Rules, per finding key (one key per job, plus one for the state file):
  * new finding, or its kind or severity changed  -> send
  * unchanged since the last check                 -> stay quiet (count a repeat)
  * unchanged for `escalate_after` repeats         -> send one escalation, then quiet again
  * finding gone                                   -> send one "recovered" message
Dedup state is only saved after a successful delivery, so a failed send is retried on the
next watchdog pass instead of being forgotten.

Delivery goes through notifiers: console and file (built in) and Apprise
(https://github.com/caronc/apprise), which covers email, Slack, Teams, SMS gateways and more.
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from datetime import datetime, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TextIO

from relkit.config import Config, ConfigError, NotifierConfig
from relkit.display import fmt_time
from relkit.state import AlertState, StateStore

if TYPE_CHECKING:
    from relkit.watchdog import Finding

log = logging.getLogger("relkit")

KIND_LABELS = {
    "missed": "missed run",
    "overdue": "run overdue",
    "timed_out": "run timed out (hung)",
    "failed": "run failed",
    "consecutive_failures": "repeated failures",
    "suspect": "suspect output",
    "state_unreadable": "state file unreadable",
    "state_stale": "state file stale",
}


def kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind, kind)


@dataclass(frozen=True)
class Alert:
    title: str
    body: str
    sent_at: datetime


class NotifierError(RuntimeError):
    pass


class Notifier(Protocol):
    name: str

    def send(self, alert: Alert) -> None:
        """Deliver the alert or raise an exception."""
        ...


class ConsoleNotifier:
    name = "console"

    def __init__(self, stream: TextIO | None = None) -> None:
        self.stream = stream

    def send(self, alert: Alert) -> None:
        out = self.stream or sys.stdout
        out.write(format_console(alert))
        out.flush()


def format_console(alert: Alert, indent: str = "  ") -> str:
    lines = [f"{indent}ALERT  {alert.title}"]
    lines.extend(f"{indent}       {line}" for line in alert.body.splitlines())
    return "\n".join(lines) + "\n"


class FileNotifier:
    name = "file"

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def send(self, alert: Alert) -> None:
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(f"{alert.sent_at.isoformat()}  {alert.title}\n  {alert.body}\n")


class AppriseNotifier:
    """Sends through Apprise. The URL can hold credentials, so it is never logged or shown."""

    name = "apprise"

    def __init__(self, url: str, apprise_module: Any = None) -> None:
        self._url = url
        self._apprise = apprise_module

    def send(self, alert: Alert) -> None:
        mod = self._apprise
        if mod is None:
            import apprise as mod
        ap = mod.Apprise()
        if not ap.add(self._url):
            raise NotifierError("Apprise rejected the notification URL (URL not shown)")
        if not ap.notify(title=alert.title, body=alert.body):
            raise NotifierError("Apprise reported that the notification was not delivered")


def build_notifiers(config: Config, stream: TextIO | None = None) -> list[Notifier]:
    notifiers: list[Notifier] = []
    for spec in config.notifiers:
        notifiers.append(_build(spec, stream))
    return notifiers


def _build(spec: NotifierConfig, stream: TextIO | None) -> Notifier:
    if spec.kind == "console":
        return ConsoleNotifier(stream)
    if spec.kind == "file":
        assert spec.target is not None
        return FileNotifier(spec.target)
    assert spec.target is not None
    if spec.from_env:
        url = os.environ.get(spec.target)
        if not url:
            raise ConfigError(f"environment variable {spec.target} (apprise_env) is not set")
        return AppriseNotifier(url)
    return AppriseNotifier(spec.target)


@dataclass(frozen=True)
class AlertEvent:
    key: str
    kind: str
    severity: str
    reason: str  # new, changed, repeat, escalated, recovered
    action: str  # sent, suppressed, failed
    title: str
    body: str
    repeats: int = 0


def deliver(notifiers: list[Notifier], alert: Alert) -> bool:
    """Send to every notifier. Returns False (and logs) if any of them failed."""
    ok = True
    for notifier in notifiers:
        try:
            notifier.send(alert)
        except Exception as exc:
            ok = False
            log.error("relkit: alert delivery via %s failed: %s", notifier.name, exc)
    return ok


def _title(reason: str, key: str, kind: str, severity: str) -> str:
    if reason == "recovered":
        return f"RECOVERED {key}: {kind_label(kind)} has cleared"
    if reason == "escalated":
        return f"ESCALATED {key}: {kind_label(kind)} is still unresolved"
    return f"{severity.upper()} {key}: {kind_label(kind)}"


def deliver_unsaved(
    finding: Finding, notifiers: list[Notifier], now: datetime, tz: tzinfo | None = None
) -> AlertEvent:
    """Send a finding with no dedup (used when the state file itself is unreadable)."""
    title = _title("new", finding.key, finding.kind, finding.severity)
    ok = deliver(notifiers, Alert(title, finding.message, now))
    return AlertEvent(
        finding.key,
        finding.kind,
        finding.severity,
        "new",
        "sent" if ok else "failed",
        title,
        finding.message,
    )


class AlertManager:
    def __init__(
        self,
        store: StateStore,
        notifiers: list[Notifier],
        escalate_after: int,
        tz: tzinfo | None = None,
    ) -> None:
        self.store = store
        self.notifiers = notifiers
        self.escalate_after = escalate_after
        self.tz = tz

    def process(self, findings: list[Finding], now: datetime) -> list[AlertEvent]:
        previous = self.store.alert_states()
        events: list[AlertEvent] = []
        current_keys = set()
        for f in sorted(findings, key=lambda x: x.key):
            current_keys.add(f.key)
            events.append(self._one(f, previous.get(f.key), now))
        for key in sorted(set(previous) - current_keys):
            events.append(self._recovered(previous[key], now))
        return events

    def _send(self, title: str, body: str, now: datetime) -> bool:
        return deliver(self.notifiers, Alert(title, body, now))

    def _one(self, f: Finding, st: AlertState | None, now: datetime) -> AlertEvent:
        if st is None or (st.kind, st.severity) != (f.kind, f.severity):
            reason = "new" if st is None else "changed"
            title = _title(reason, f.key, f.kind, f.severity)
            ok = self._send(title, f.message, now)
            if ok:
                self.store.save_alert_state(
                    AlertState(f.key, f.kind, f.severity, f.message, now, now, 0, False)
                )
            return AlertEvent(
                f.key, f.kind, f.severity, reason, "sent" if ok else "failed", title, f.message
            )

        repeats = st.repeats + 1
        updated = AlertState(
            f.key, f.kind, f.severity, f.message, st.first_seen, now, repeats, st.escalated
        )
        if self.escalate_after and not st.escalated and repeats >= self.escalate_after:
            title = _title("escalated", f.key, f.kind, f.severity)
            body = (
                f"{f.message}\nFirst alerted {fmt_time(st.first_seen, self.tz)}; unchanged "
                f"for {repeats} more watchdog checks."
            )
            ok = self._send(title, body, now)
            if ok:
                self.store.save_alert_state(
                    AlertState(
                        f.key, f.kind, f.severity, f.message, st.first_seen, now, repeats, True
                    )
                )
            return AlertEvent(
                f.key,
                f.kind,
                f.severity,
                "escalated",
                "sent" if ok else "failed",
                title,
                body,
                repeats,
            )

        self.store.save_alert_state(updated)
        return AlertEvent(
            f.key,
            f.kind,
            f.severity,
            "repeat",
            "suppressed",
            _title("repeat", f.key, f.kind, f.severity),
            f.message,
            repeats,
        )

    def _recovered(self, st: AlertState, now: datetime) -> AlertEvent:
        title = _title("recovered", st.key, st.kind, st.severity)
        body = (
            f"{st.key} looks healthy again. The problem was first alerted "
            f"{fmt_time(st.first_seen, self.tz)}."
        )
        ok = self._send(title, body, now)
        if ok:
            self.store.delete_alert_state(st.key)
        return AlertEvent(
            st.key,
            st.kind,
            st.severity,
            "recovered",
            "sent" if ok else "failed",
            title,
            body,
            st.repeats,
        )
