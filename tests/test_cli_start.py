"""Ctrl-C at the installed entry point, before the command has reached main()."""

import os
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]


def _installed(folder: Path, command: str) -> Path:
    """The command as an installer writes it, out of this tree's own pyproject.toml."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    module, function = project["scripts"][command].split(":")
    script = folder / command
    script.write_text(
        f"#!{sys.executable}\nimport sys\n"
        f"from {module} import {function}\nsys.exit({function}())\n", encoding="utf-8",
    )
    script.chmod(0o755)
    return script


# Pause inside the real import, before the finder that loads the command.
# Record later invocations too, so an interrupted loop cannot quietly continue.
HOLD = """
import os, sys, time

class Hold:
    def find_spec(self, fullname, path, target=None):
        if fullname == os.environ["HOLD_IMPORT"]:
            with open("started", "a") as log:
                log.write(sys.argv[1] + "\\n")
            if sys.argv[1] == "one.csv":
                time.sleep(30)

sys.meta_path.insert(0, Hold())
"""


@pytest.mark.skipif(os.name == "nt", reason="POSIX foreground process group and Bash loop")
@pytest.mark.parametrize("command", ["check", "fetch", "backtest", "loop"])
def test_ctrl_c_during_import_is_silent(tmp_path: Path, command: str) -> None:
    module = "check" if command == "loop" else command
    script = _installed(tmp_path, f"pineforge-{module}")
    (tmp_path / "sitecustomize.py").write_text(HOLD, encoding="utf-8")
    for name in ("one.csv", "two.csv", "three.csv"):
        (tmp_path / name).touch()
    args = [str(script), "one.csv"]
    if command == "loop":
        args = ["bash", "-c", 'for f in *.csv; do "$1" "$f"; done', "loop", str(script)]
    env = {**os.environ, "PYTHONPATH": f"{tmp_path}{os.pathsep}{ROOT / 'src'}",
           "HOLD_IMPORT": f"pineforge_data.cli.{module}"}
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        run = subprocess.Popen(
            args, cwd=tmp_path, env=env, start_new_session=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    finally:
        signal.signal(signal.SIGINT, before)
    log = tmp_path / "started"
    try:
        deadline = time.monotonic() + 15
        while run.poll() is None and time.monotonic() < deadline:
            if log.exists() and log.stat().st_size:
                break
            time.sleep(0.01)
        assert log.exists() and log.stat().st_size and run.poll() is None
        os.killpg(run.pid, signal.SIGINT)
        out, err = run.communicate(timeout=10)
    finally:
        if run.poll() is None:
            os.killpg(run.pid, signal.SIGKILL)
            run.wait(timeout=10)
    assert log.read_text().splitlines() == ["one.csv"]
    assert run.returncode == -signal.SIGINT
    assert (out, err) == (b"", b"")


@pytest.mark.skipif(os.name == "nt", reason="POSIX inheritance of ignored SIGINT across exec")
def test_ignored_ctrl_c_stays_ignored_during_import(tmp_path: Path) -> None:
    script = _installed(tmp_path, "pineforge-check")
    (tmp_path / "sitecustomize.py").write_text("""
import os, signal, sys

class Interrupt:
    def find_spec(self, fullname, path, target=None):
        if fullname == "pineforge_data.cli.check":
            os.kill(os.getpid(), signal.SIGINT)
            with open("continued", "x") as log:
                log.write(fullname)

sys.meta_path.insert(0, Interrupt())
""", encoding="utf-8")
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        run = subprocess.Popen(
            [str(script), "--help"], cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, "PYTHONPATH": f"{tmp_path}{os.pathsep}{ROOT / 'src'}"},
        )
    finally:
        signal.signal(signal.SIGINT, before)
    out, err = run.communicate(timeout=10)
    assert (run.returncode, err) == (0, b"")
    assert (tmp_path / "continued").read_text() == "pineforge_data.cli.check"
    assert b"usage: pineforge-check" in out and b"--facts" in out
