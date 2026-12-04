from __future__ import annotations

import io
import runpy
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import BASE_YAML, T0

from relkit import __version__
from relkit.cli import main
from relkit.clock import FakeClock
from relkit.demo import run_demo
from relkit.state import FAILED, StateStore

GOLDEN = Path(__file__).resolve().parents[1] / "docs" / "demo-output.txt"


def write_config(tmp_path: Path, text: str = BASE_YAML) -> Path:
    path = tmp_path / "relkit.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_demo_output_matches_golden_file():
    out = io.StringIO()
    assert run_demo(out) == 0
    expected = GOLDEN.read_text(encoding="utf-8")
    assert out.getvalue() == expected


def test_demo_tells_the_whole_story():
    out = io.StringIO()
    run_demo(out)
    text = out.getvalue()
    assert "Sableford Family Medicine" in text
    for expected in [
        "WARNING nightly-extract: run overdue",
        "CRITICAL nightly-extract: run timed out (hung)",
        "WARNING nightly-extract: suspect output",
        "WARNING nightly-extract: missed run",
        "ESCALATED nightly-extract: missed run is still unresolved",
        "SUPPRESSED nightly-extract",
    ]:
        assert expected in text
    assert text.count("RECOVERED") == 1


def test_cli_demo_write(tmp_path, capsys):
    target = tmp_path / "demo.txt"
    assert main(["demo", "--write", str(target)]) == 0
    printed = capsys.readouterr().out
    assert target.read_bytes().decode("utf-8") == printed
    assert b"\r\n" not in target.read_bytes()


def test_cli_watch_ok(tmp_path, capsys):
    cfg = write_config(tmp_path)
    StateStore(tmp_path / "state.sqlite").initialize(T0)
    code = main(["-c", str(cfg), "watch"], clock=FakeClock(T0 + timedelta(minutes=5)))
    assert code == 0
    assert "relkit watch: 0 open finding(s), 0 alert(s) sent, 0 failed to send." in (
        capsys.readouterr().out
    )


def test_cli_watch_prints_alerts_and_quiet_repeats(tmp_path, capsys):
    cfg = write_config(tmp_path)
    store = StateStore(tmp_path / "state.sqlite")
    run_id = store.start_run("nightly", T0)
    store.finish_run(run_id, T0, FAILED, None, "OSError: share offline")
    assert main(["-c", str(cfg), "watch"], clock=FakeClock(T0 + timedelta(hours=1))) == 0
    assert "ALERT  WARNING nightly: run failed" in capsys.readouterr().out
    assert main(["-c", str(cfg), "watch"], clock=FakeClock(T0 + timedelta(hours=2))) == 0
    assert "quiet: nightly: run failed unchanged (repeat 1)" in capsys.readouterr().out


def test_cli_watch_failed_delivery_exits_nonzero(tmp_path, capsys):
    text = BASE_YAML.replace("notify: [console]", "notify: [{file: blocked}]")
    cfg = write_config(tmp_path, text)
    (tmp_path / "blocked").mkdir()  # cannot append to a directory
    store = StateStore(tmp_path / "state.sqlite")
    store.start_run("nightly", T0)  # will be overdue
    code = main(["-c", str(cfg), "watch"], clock=FakeClock(T0 + timedelta(hours=1, minutes=5)))
    assert code == 2
    captured = capsys.readouterr()
    assert "1 failed to send" in captured.out
    assert "could not be delivered" in captured.err


def test_cli_watch_missing_state_file_exits_3(tmp_path, capsys):
    cfg = write_config(tmp_path)
    assert main(["-c", str(cfg), "watch"], clock=FakeClock(T0)) == 3
    assert "state file unreadable" in capsys.readouterr().out


def test_cli_status(tmp_path, capsys):
    cfg = write_config(tmp_path)
    StateStore(tmp_path / "state.sqlite").initialize(T0)
    assert main(["-c", str(cfg), "status"], clock=FakeClock(T0)) == 0
    out = capsys.readouterr().out
    assert "JOB" in out and "NEXT EXPECTED" in out and "nightly" in out


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (None, "config file not found"),
        (BASE_YAML.replace("0 2 * * *", "0 2 * *"), "expected 5 fields"),
        (BASE_YAML.replace("grace: 30m", "grace: half an hour"), "bad duration"),
    ],
)
def test_cli_config_errors_exit_1(tmp_path, capsys, text, message):
    cfg = tmp_path / "missing.yaml" if text is None else write_config(tmp_path, text)
    assert main(["-c", str(cfg), "watch"]) == 1
    err = capsys.readouterr().err
    assert "config error" in err and message in err


def test_cli_version(capsys):
    with pytest.raises(SystemExit) as info:
        main(["--version"])
    assert info.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_python_dash_m_entry_point(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["relkit", "-c", str(tmp_path / "none.yaml"), "status"])
    with pytest.raises(SystemExit) as info:
        runpy.run_module("relkit", run_name="__main__")
    assert info.value.code == 1
