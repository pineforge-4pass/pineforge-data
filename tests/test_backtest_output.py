"""pineforge-backtest never writes over a file that it hasn't made, unless it is told to."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pytest

from pineforge_data.cli import backtest

PRICES = b"timestamp,open,high,low,close,volume\n0,1,2,1,2,10\n"
REPORT = {
    "schema_version": 1, "request_id": None, "provider": {},
    "backtest": {"applied_inputs": {}, "trades": []},
}


class Folder:
    def __init__(self, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.path = path
        self.runs = 0
        (path / "prices.csv").write_bytes(PRICES)
        (path / "strategy.pine").write_text("//@version=6\nstrategy('x')\n")
        (path / "settings.json").write_text(json.dumps({"path": "prices.csv"}))
        (path / "inputs.json").write_text('{"Length": 14}')
        monkeypatch.chdir(path)
        monkeypatch.setattr(backtest, "run_harness", self.run)

    async def run(self, _args: argparse.Namespace) -> dict[str, object]:
        self.runs += 1
        return dict(REPORT)

    def write(self, output: str, *more: str) -> int:
        return backtest.main([
            "--pine", "strategy.pine", "--strategy-params", "inputs.json", "--provider", "csv",
            "--venue", "file", "--provider-config", "settings.json", "--symbol", "X",
            "--timeframe", "1m", "--start", "0", "--end", "60000", "--output", output, *more,
        ])


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Folder:
    return Folder(tmp_path, monkeypatch)


@pytest.mark.parametrize("text", [
    b"my notes on this strategy\n",
    PRICES,
    b'{"Length": 14}',
    b'{"trades": [], "schema_version": 1}',
    b'{\n  "backtest": {\n    "start": "2024-01-01"\n  }\n}\n',
    b"\n",
])
def test_a_file_of_somebody_elses_stays_and_nothing_runs(
    folder: Folder, capsys: pytest.CaptureFixture[str], text: bytes,
) -> None:
    mine = folder.path / "mine.txt"
    mine.write_bytes(text)
    assert folder.write("mine.txt") == 2
    assert (mine.read_bytes(), folder.runs) == (text, 0)
    assert capsys.readouterr().err == (
        "error: mine.txt is there already and isn't a report of pineforge-backtest. "
        "Name another file, or add --overwrite.\n"
    )
    assert folder.write("mine.txt", "--overwrite") == 0
    assert json.loads(mine.read_bytes()) == REPORT
    assert not capsys.readouterr().out


@pytest.mark.parametrize("output", [[], ["--output", "report.json"]])
@pytest.mark.parametrize(("option", "said", "words"), [
    ("--provider-config", "nowhere.json",
     "--provider-config nowhere.json: No such file or directory"),
    ("--strategy-overrides", "strategy.pine",
     "--strategy-overrides strategy.pine isn't a JSON file: Expecting value: line 1 column 1 "
     "(char 0)"),
    ("--strategy-params", "list.json",
     "--strategy-params list.json: expected an object with options"),
    *(
        (option, said, f"{option} takes the name of a file. Write what stands between the quotes "
         f"into one, such as options.json, and say {option} options.json")
        for option, said in (
            ("--provider-config", '{"path": "prices.csv"}'),
            # What is typed can hold a key, and a path turns // into /: nothing of it is repeated.
            ("--provider-config", '{"apiKey": "my-secret", "url": "https://example.org/a"}'),
            ("--strategy-params", '{"apiKey": "my-secret", "url": "https://example.org/a"}'),
            ("--strategy-overrides", ' {"apiKey": "my-secret", "url": "https://example.org/a"}'),
            ("--syminfo", '{"apiKey": "my-secret", "url": "https://example.org/a"}'),
        )
    ),
])
def test_an_option_that_names_a_file_says_what_is_wrong_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    option: str, said: str, words: str, output: list[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "strategy.pine").write_text("//@version=6\nstrategy('x')\n")
    (tmp_path / "prices.csv").write_bytes(PRICES)
    (tmp_path / "settings.json").write_text('{"path": "prices.csv"}')
    (tmp_path / "list.json").write_text("[14]")
    options = {"--provider-config": "settings.json"} | {option: said}
    assert backtest.main([
        "--pine", "strategy.pine", "--provider", "csv", "--venue", "file", "--symbol", "X",
        "--timeframe", "1m", "--start", "0", "--end", "60000", *output,
        *(word for pair in options.items() for word in pair),
    ]) == 1
    assert capsys.readouterr().err == f"error: {words}\n"
    assert not (tmp_path / "report.json").exists()


@pytest.mark.parametrize("overwrite", [[], ["--overwrite"]])
@pytest.mark.parametrize("name", ["strategy.pine", "settings.json", "inputs.json", "prices.csv"])
def test_a_file_that_the_command_reads_is_never_its_output(
    folder: Folder, capsys: pytest.CaptureFixture[str], name: str, overwrite: list[str],
) -> None:
    """The price file as well, which only the provider's settings name, and by any other name."""
    before = (folder.path / name).read_bytes()
    os.link(folder.path / name, folder.path / "second")
    (folder.path / "link").symlink_to(name)
    for output in (name, f"./{name}", "second", "link"):
        assert folder.write(output, *overwrite) == 2
        assert (folder.path / name).read_bytes() == before
        assert capsys.readouterr().err == (
            f"error: {Path(output)} is a file that this command reads. "
            "Name another file for --output.\n"
        )
    assert folder.runs == 0


@pytest.mark.parametrize("pretty", [[], ["--pretty"]])
def test_an_older_report_is_replaced_and_says_so_even_without_statistics(
    folder: Folder, capsys: pytest.CaptureFixture[str], pretty: list[str],
) -> None:
    for more in (pretty, [], ["--pretty"]):
        assert folder.write("report.json", *more) == 0
    assert folder.runs == 3
    said = capsys.readouterr()
    assert not said.err
    assert said.out == "Your older report of this name was replaced.\n" * 2
    assert json.loads((folder.path / "report.json").read_bytes()) == REPORT


def test_an_empty_file_and_a_device_are_written_to(folder: Folder) -> None:
    (folder.path / "empty.json").touch()
    assert folder.write("empty.json") == 0
    assert folder.write("/dev/null") == 0
    assert folder.runs == 2


@pytest.mark.parametrize(("output", "said"), [
    ("reports", "error: reports is a folder. Name a file for --output.\n"),
    ("nowhere/report.json", "error: There is no folder nowhere. Make it, or name another file for "
     "--output.\n"),
    ("strategy.pine/report.json", "error: strategy.pine is a file, not a folder. Name another file "
     "for --output.\n"),
])
def test_what_can_never_be_written_is_said_before_the_run(
    folder: Folder, capsys: pytest.CaptureFixture[str], output: str, said: str,
) -> None:
    (folder.path / "reports").mkdir()
    assert (folder.write(output), folder.runs) == (2, 0)
    assert capsys.readouterr().err == said


def test_a_file_that_comes_during_the_run_stays_and_the_report_is_printed(
    folder: Folder, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    mine = folder.path / "report.json"

    async def run(_args: argparse.Namespace) -> dict[str, object]:
        mine.write_text("my notes\n")
        return dict(REPORT)

    monkeypatch.setattr(backtest, "run_harness", run)
    assert folder.write("report.json") == 2
    said = capsys.readouterr()
    assert mine.read_text() == "my notes\n"
    assert json.loads(said.out) == REPORT
    assert said.err.startswith("error: report.json is there already and isn't a report")


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="Linux alone has a full disk to try")
def test_a_report_that_a_full_disk_refuses_is_printed(
    folder: Folder, capsys: pytest.CaptureFixture[str],
) -> None:
    assert folder.write("/dev/full") == 1
    said = capsys.readouterr()
    assert json.loads(said.out) == REPORT
    assert said.err.startswith("error: ")
