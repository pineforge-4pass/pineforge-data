"""A command that the check offers runs as it stands, and Ctrl-C ends a check with one line."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from pineforge_data.cli.check import main

ROOT = Path(__file__).parents[1]
HEADER = "time,open,high,low,close,volume\n"
DAYS = HEADER + "".join(
    f"{(datetime(2025, 1, 6, tzinfo=UTC) + timedelta(n)).isoformat()},100,103,98,101,5\n"
    for n in range(30)
)


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    Path("days.csv").write_text(DAYS, encoding="utf-8")
    script = tmp_path / ".venv" / "bin" / "pineforge-check"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o755)
    return tmp_path


def _offered(capsys: pytest.CaptureFixture[str], *args: str) -> list[str]:
    assert main([*args]) == 0
    return [line.strip() for line in capsys.readouterr().out.splitlines()[1:3]]


@pytest.mark.parametrize("found", [False, True])
def test_the_offered_commands_start_as_this_one_did(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], found: bool,
) -> None:
    typed = os.path.join(".venv", "bin", "pineforge-check")
    monkeypatch.setattr(sys, "argv", [typed, "days.csv"])
    monkeypatch.setenv("PATH", str(folder / ".venv" / "bin") if found else str(folder))
    # The name alone runs only where the environment is activated.
    name = "pineforge-check" if found else typed
    assert _offered(capsys, "days.csv") == [
        f"{name} days.csv --day-stamp beginning", f"{name} days.csv --day-stamp end",
    ]


def test_a_command_of_another_name_isnt_offered(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", [str(folder / "check.py"), "days.csv"])
    assert _offered(capsys, "days.csv")[0] == "pineforge-check days.csv --day-stamp beginning"


def test_an_offered_command_also_takes_a_file_that_looks_like_an_option(
    folder: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    Path("-days.csv").write_text(DAYS, encoding="utf-8")
    offered = _offered(capsys, "--", "-days.csv")
    assert offered[0] == "pineforge-check --day-stamp beginning -- -days.csv"
    for line in offered:
        assert main(shlex.split(line)[1:]) == 0
        assert "use one of these commands" not in capsys.readouterr().out


@pytest.fixture
def heard() -> Iterator[None]:
    """What a shell starts with & ignores Ctrl-C, and so does everything that it starts itself."""

    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, before)


def test_a_host_catching_ctrl_c_still_hears_its_next_interrupt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    previous = Mock()
    monkeypatch.setattr(sys, "excepthook", previous)
    monkeypatch.setattr("pineforge_data.cli.check._check", Mock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt) as stopped:
        main([])
    assert capsys.readouterr().err == "stopped.\n"
    first = stopped.value
    sys.excepthook(type(first), first, first.__traceback__)
    previous.assert_not_called()
    try:
        raise KeyboardInterrupt
    except KeyboardInterrupt as later:
        sys.excepthook(type(later), later, later.__traceback__)
        previous.assert_called_once_with(type(later), later, later.__traceback__)


@pytest.mark.usefixtures("heard")
@pytest.mark.skipif(os.name == "nt", reason="sending SIGINT to a process group requires POSIX")
def test_ctrl_c_ends_a_check_with_one_line() -> None:
    run = subprocess.Popen(
        [sys.executable, "-m", "pineforge_data.cli.check", "-"],
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, start_new_session=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert run.stdin is not None
    row = b"2025-01-02T14:30:00Z,27,29,26,28,5\n"
    # More than a pipe holds: once it is all written, the check is reading.
    run.stdin.write(HEADER.encode() + row * (400_000 // len(row)))
    run.stdin.flush()
    os.killpg(run.pid, signal.SIGINT)
    printed, said = run.communicate(timeout=30)
    # Ended by the signal itself: a shell stops its loop over many files only then.
    assert (run.returncode, printed, said) == (-signal.SIGINT, b"", b"stopped.\n")
