"""Keep the printed report, commands and finding names in the guide current."""

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from pineforge_data.cli.backtest import build_parser
from pineforge_data.cli.check import main
from pineforge_data.price_check import KINDS, check_file, report_text
from pineforge_data.price_check.hours import read_session

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs" / "price-check.md"
BACKTEST = ROOT / "docs" / "backtesting.md"
EXAMPLE = ROOT / "tests" / "price_check" / "cases" / "missing-bars"


@pytest.mark.parametrize(
    ("page", "defaults"),
    [
        (GUIDE, "Always name the weekdays, from 1 for Sunday to 7 for Saturday. Without them the "
                "hours mean Monday to Friday, here and in a backtest. A Saturday or Sunday that "
                "your file has inside these hours counts as a trading day in a backtest; this "
                "check names its bars as outside the hours."),
        (BACKTEST, "Name the weekdays (1 is Sunday). Without them the hours mean Monday to "
                   "Friday, here and in the price check. A Saturday or Sunday that your bars have "
                   "inside these hours still counts as a trading day in the backtest."),
    ],
    ids=["check", "backtest"],
)
def test_session_examples_name_the_weekdays(page: Path, defaults: str) -> None:
    text = page.read_text(encoding="utf-8")
    # The hours of one day need no weekdays, and hours joined by a U are named as what isn't read.
    corrections = r'"session_corrections": \[\[.*?\]\]|`"session_corrections": .*?`'
    text = re.sub(corrections + r"|`\d{4}-\d{4}U\S*`", "", text)
    sessions = re.findall(r"\b\d{4}F?-\d{4}(?:,\d{4}-\d{4})*(?::\w+)?", text)
    market = json.loads((EXAMPLE / "facts.json").read_bytes())
    hours = read_session(market["session"])
    assert hours and hours in [read_session(session) for session in sessions]
    for session in sessions:
        assert re.search(r":[1-7]+\Z", session), session
        assert read_session(session), session
    assert defaults in " ".join(text.split())


def test_what_the_guide_says_on_hours_over_midnight() -> None:
    text = " ".join(GUIDE.read_text(encoding="utf-8").split())
    assert "`1700-1600:23456` opens on Sunday evening for Monday" in text
    single = read_session("1700-1600:23456")
    assert single and (single[0].from_, single[0].to, single[0].day) == (1020, 1440 + 960, 1)
    assert "`1500-0500,0845-1345:23456`, the night begins on the day that is named" in text
    parts = read_session("1500-0500,0845-1345:23456")
    assert parts
    assert [(part.from_ - 1440, part.to - 1440) for part in parts if part.day == 1] == [
        (525, 825), (900, 1440 + 300),
    ]
    assert "`1900F-0745,0830-1320:23456` opens on Sunday evening for Monday" in text
    corn = read_session("1900F-0745,0830-1320:23456")
    assert corn
    assert [(part.from_ - 1440, part.to - 1440) for part in corn if part.day == 1] == [
        (1140 - 1440, 465), (510, 800),
    ]


def test_weekend_bars_inside_hours_without_weekdays_are_named() -> None:
    rows = "".join(
        f"2025-01-{day:02}T{hour}:30:00Z,50,52,49,51,7\n" for day in range(6, 20)
        for hour in range(14, 21)
    )
    facts = {"timezone": "America/New_York", "session": "0930-1600"}
    report = check_file("time,open,high,low,close,volume\n" + rows, facts=facts)
    outside = [item for item in report["findings"] if item["kind"] == "outside_hours"]
    assert [item["count"] for item in outside] == [28]


def test_backtest_session_options_match_the_checked_market() -> None:
    text = BACKTEST.read_text(encoding="utf-8")
    command = re.findall(r"```bash\npineforge-backtest (.*?)```", text, re.DOTALL)[0]
    (options,) = re.findall(r"`([^`\n]*--session [^`\n]+)`", text)
    arguments = shlex.split(command.replace("\\\n", " ")) + shlex.split(options)
    args = build_parser().parse_args(arguments)
    facts = json.loads((EXAMPLE / "facts.json").read_bytes())
    assert args.timezone == facts["timezone"]
    assert args.session == facts["session"] + ":23456"


def test_commands_and_printed_example(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = GUIDE.read_text(encoding="utf-8")
    commands = re.findall(r"^pineforge-check .*", text, re.MULTILINE)
    assert commands
    original = (EXAMPLE / "file.csv").read_bytes()
    wanted = json.loads((EXAMPLE / "report.json").read_bytes())
    wanted["facts"]["session"] += ":23456"
    (facts,) = re.findall(r"```json\n(.*?)```", text, re.DOTALL)
    monkeypatch.chdir(tmp_path)
    Path("prices.csv").write_bytes(original)
    Path("facts.json").write_text(facts, encoding="utf-8")
    for command in commands:
        args = shlex.split(command)[1:]
        if args[0] == "-":
            with Path("prices.csv").open(encoding="utf-8") as stream:
                monkeypatch.setattr("sys.stdin", stream)
                assert main(args) == 0
        else:
            assert main(args) == 0
        out, err = capsys.readouterr()
        assert not err
        market = "--timezone" in args or "--facts" in args
        expected = wanted if market else check_file(original)
        if "--json" in args:
            assert json.loads(out) == expected
        else:
            assert out == report_text(expected) + "\n"
            if market:
                assert f"```text\n{out}```" in text
    assert Path("prices.csv").read_bytes() == original


def test_python_example_prints_the_same_report(tmp_path: Path) -> None:
    text = GUIDE.read_text(encoding="utf-8")
    (example,) = re.findall(r"```python\n(.*?)```", text, re.DOTALL)
    original = (EXAMPLE / "file.csv").read_bytes()
    path = tmp_path / "prices.csv"
    path.write_bytes(original)
    result = subprocess.run(
        [sys.executable, "-"],
        cwd=tmp_path,
        input=example,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stderr == ""
    assert result.stdout == report_text(json.loads((EXAMPLE / "report.json").read_bytes())) + "\n"
    assert path.read_bytes() == original


def test_the_guide_shows_a_clean_report_and_what_it_cannot_know() -> None:
    text = GUIDE.read_text(encoding="utf-8")
    clean = EXAMPLE.with_name("clean-summer-time")
    facts = json.loads((clean / "facts.json").read_bytes())
    facts["session"] += ":23456"
    report = check_file((clean / "file.csv").read_bytes(), facts=facts)
    assert report["verdict"] == "clean"
    words = report_text(report)
    assert "They can't know whether a price is right" in words
    assert f"```text\n{words}\n```" in text


def test_the_guide_tells_programs_to_pass_over_what_they_do_not_know() -> None:
    text = " ".join(GUIDE.read_text(encoding="utf-8").split())
    assert "Later releases may add kinds and fields to `price-check/1`" in text


def test_every_kind_has_one_entry_in_the_guide() -> None:
    text = GUIDE.read_text(encoding="utf-8")
    entries = re.findall(r"^\| `([a-z_]+)` \| `([a-z]+)` \|", text, re.MULTILINE)
    assert sorted(entries) == sorted((kind, info["grade"]) for kind, info in KINDS.items())
