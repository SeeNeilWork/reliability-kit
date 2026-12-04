"""Command line: relkit watch | status | demo."""

from __future__ import annotations

import argparse
import io
import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from relkit import __version__
from relkit.alerts import build_notifiers, kind_label
from relkit.clock import Clock, SystemClock
from relkit.config import ConfigError, load_config
from relkit.demo import run_demo
from relkit.status import render_status
from relkit.watchdog import run_watch

EXIT_CONFIG_ERROR = 1


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="relkit",
        description="Make scheduled jobs observable: heartbeat, output checks, watchdog, alerts.",
    )
    p.add_argument("--version", action="version", version=f"relkit {__version__}")
    p.add_argument(
        "-c",
        "--config",
        default=os.environ.get("RELKIT_CONFIG", "relkit.yaml"),
        help="path to the YAML config (default: $RELKIT_CONFIG or ./relkit.yaml)",
    )
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("watch", help="check every job once and send alerts for what changed")
    sub.add_parser("status", help="show jobs, last runs, next expected runs, open findings")
    demo = sub.add_parser("demo", help="replay the five-night demo story (no real waiting)")
    demo.add_argument("--write", metavar="FILE", help="also write the output to FILE (UTF-8)")
    return p


def main(argv: Sequence[str] | None = None, clock: Clock | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    args = _parser().parse_args(argv)
    clock = clock or SystemClock()

    if args.command == "demo":
        buffer = io.StringIO()
        code = run_demo(buffer)
        sys.stdout.write(buffer.getvalue())
        if args.write:
            Path(args.write).write_text(buffer.getvalue(), encoding="utf-8", newline="\n")
        return code

    try:
        config = load_config(args.config)
        if args.command == "status":
            text, code = render_status(config, clock.now())
            print(text)
            return code
        notifiers = build_notifiers(config)
    except ConfigError as exc:
        print(f"relkit: config error: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    result = run_watch(config, clock, notifiers)
    sent = sum(e.action == "sent" for e in result.events)
    failed = sum(e.action == "failed" for e in result.events)
    for e in result.events:
        if e.action == "suppressed":
            print(f"  quiet: {e.key}: {kind_label(e.kind)} unchanged (repeat {e.repeats})")
    print(
        f"relkit watch: {len(result.findings)} open finding(s), {sent} alert(s) sent, "
        f"{failed} failed to send."
    )
    if failed:
        print("relkit: one or more alerts could not be delivered (see log above)", file=sys.stderr)
    return result.exit_code
