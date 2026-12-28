"""Ctrl-C while the strategy runs: the container goes, and the prompt comes back."""

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# In place of Docker. Like the real one, `run` hands Ctrl-C to a container that doesn't heed it.
DOCKER = """#!{python}
import json, os, pathlib, signal, sys, time
home, (what, *rest) = pathlib.Path({home!r}), sys.argv[1:]
with open(home / "asked.txt", "a") as asked:
    asked.write(json.dumps(sys.argv[1:]) + chr(10))
if what == "run":
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    number = pathlib.Path(rest[rest.index("--cidfile") + 1])
    number.touch()
    (home / "runs").touch()
    time.sleep({creating})
    number.write_text("c0ffee")
    until = time.monotonic() + 40
    while time.monotonic() < until and not (home / "removed").exists():
        time.sleep(0.02)
    sys.exit(137)
if what == "rm":
    (home / "removed").touch()
print("[{{}}]")
"""


@pytest.fixture
def heard() -> Iterator[None]:
    """What a shell starts with & ignores Ctrl-C, and so does everything that it starts itself."""

    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, before)


@pytest.mark.usefixtures("heard")
@pytest.mark.skipif(os.name == "nt", reason="the stand-in for Docker is a POSIX script")
@pytest.mark.parametrize("moment", ["it runs", "it has no number yet", "its prices are written"])
def test_ctrl_c_ends_the_command_and_leaves_no_container(tmp_path: Path, moment: str) -> None:
    early = moment == "its prices are written"
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    creating = 1.5 if moment == "it has no number yet" else 0
    script = DOCKER.format(python=sys.executable, home=str(tmp_path), creating=creating)
    docker.write_text(script)
    docker.chmod(0o755)
    (tmp_path / "strategy.pine").write_text('//@version=6\nstrategy("X")\n')
    count = 300_000 if early else 10
    rows = [f"{1735689600000 + n * 60000},1,2,1,2,5" for n in range(count)]
    (tmp_path / "bars.csv").write_text("timestamp,open,high,low,close,volume\n" + "\n".join(rows))
    (tmp_path / "bars.json").write_text(json.dumps({"path": "bars.csv"}))
    words = "--provider csv --provider-config bars.json --venue OWN --symbol OWN --timeframe 1m"
    times = ["--start", "2025-01-01T00:00:00Z", "--end", "2026-01-01T00:00:00Z"]
    command = [sys.executable, "-m", "pineforge_data.cli.backtest", "--pine", "strategy.pine"]
    path = f"{docker.parent}{os.pathsep}{os.environ['PATH']}"
    where = {"PATH": path, "PYTHONPATH": str(ROOT / "src"), "PINEFORGE_SERVER_URL": ""}
    where["TMPDIR"] = str(tmp_path)
    run = subprocess.Popen(
        [*command, *words.split(), *times, "--output", "report.json"], cwd=tmp_path,
        env={**os.environ, **where}, start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    sign = "pineforge-data-*" if early else "runs"
    until = time.monotonic() + 60
    while not [*tmp_path.glob(sign)] and run.poll() is None and time.monotonic() < until:
        time.sleep(0.005)
    assert [*tmp_path.glob(sign)], run.communicate()

    pressed = time.monotonic()
    os.killpg(run.pid, signal.SIGINT)  # as a terminal does it: to everybody in the foreground
    printed, said = run.communicate(timeout=60)

    assert time.monotonic() - pressed < 20
    asked = [json.loads(line) for line in (tmp_path / "asked.txt").read_text().splitlines()]
    assert any(words[0] == "run" for words in asked) != early
    assert (["rm", "--force", "--volumes", "c0ffee"] in asked) != early
    assert said.splitlines()[-1] == "stopped. No report was written." and "Traceback" not in said
    assert said.count("stopped.") == 1
    assert (run.returncode, printed) == (-signal.SIGINT, "")
    assert not (tmp_path / "report.json").exists()
