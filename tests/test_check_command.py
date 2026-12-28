"""Run the price check as a reader of the guide would."""

from __future__ import annotations

import io
import json
import re
import shlex
import sys
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest

from pineforge_data.cli.check import main
from pineforge_data.price_check import Facts, Report, check_file, report_text

HEADER = "time,open,high,low,close,volume\n"
FIRST = "2025-01-02T14:30:00Z,27,29,26,28,5\n"
PRICES = (
    HEADER + FIRST + "2025-01-02T14:45:00Z,28,30,27,29,7\n"
    "2025-01-02T15:00:00Z,29,30,27,28,6\n"
).encode()
MARKET: Facts = {
    "timezone": "America/New_York",
    "session": "0930-1600",
    "mintick": 0.01,
    "session_holidays": [20250704, 20251225],
}
Run = Callable[[str, int], str]


@pytest.fixture
def run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Run:
    monkeypatch.chdir(tmp_path)
    Path("prices.csv").write_bytes(PRICES)

    def invoke(command: str, status: int) -> str:
        program, *args = shlex.split(command)
        assert program == "pineforge-check"
        code: int | str | None
        try:
            code = main(args)
        except SystemExit as exc:
            code = exc.code
        out, err = capsys.readouterr()
        assert code == status, (command, out, err)
        if status == 2:
            assert not out
            assert "pineforge-check" in err and "Traceback" not in err
            return err
        assert not err
        return out

    return invoke


HINTS = {
    "bar_size_unclear": "If you know how long a bar is, name it with --bar, "
                        "for example --bar 240 for four hours.\n",
    "not_text": "Save the file as UTF-8. In Excel that is the file type \"CSV UTF-8\".\n",
}


def _printed(report: Report) -> str:
    hints = "".join(HINTS.get(finding["kind"], "") for finding in report["findings"])
    return report_text(report) + "\n" + hints


@pytest.mark.parametrize(
    ("data", "verdict", "status"),
    [
        (PRICES, "clean", 0),
        ((HEADER + FIRST).encode(), "look", 0),
        (PRICES.replace(b",26,", b",0,"), "wrong", 1),
        (PRICES.replace(b",29,26,", b",24,26,"), "stop", 1),
        (b"", "stop", 1),
        (b"\xff\xfa\x80", "stop", 1),
        (b"x" * 65_537, "stop", 1),
    ],
)
def test_report_in_words_and_json_without_changing_file(
    run: Run, data: bytes, verdict: str, status: int
) -> None:
    path = Path("prices.csv")
    path.write_bytes(data)
    before = path.stat().st_mtime_ns
    report = check_file(data)
    assert report["verdict"] == verdict
    assert run("pineforge-check prices.csv", status) == _printed(report)
    output = run("pineforge-check prices.csv --json", status)
    assert json.loads(output) == report
    assert json.loads(output)["report"] == "price-check/1"
    assert path.read_bytes() == data and path.stat().st_mtime_ns == before


def test_standard_input_uses_bytes_and_stays_open(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Pipe(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            assert size is not None and size > 0
            return super().read(min(size, 7))

    data = PRICES.decode().encode("utf-16")
    stream = io.TextIOWrapper(Pipe(data), encoding="ascii")
    monkeypatch.setattr(sys, "stdin", stream)
    assert run("pineforge-check -", 0) == report_text(check_file(PRICES)) + "\n"
    assert not stream.closed
    monkeypatch.setattr(sys, "stdin", io.StringIO(PRICES.decode()))
    assert json.loads(run("pineforge-check - --json", 0)) == check_file(PRICES)


def test_market_options_and_facts_file(run: Run) -> None:
    path = Path("facts.json")
    original = json.dumps(MARKET).encode()
    path.write_bytes(original)
    words = report_text(check_file(PRICES, facts=MARKET)) + "\n"
    assert run("pineforge-check prices.csv --facts facts.json", 0) == words
    assert run(
        "pineforge-check prices.csv --timezone America/New_York --session 0930-1600 "
        "--mintick 0.01 --holidays 20250704,20251225 --bar 15", 0
    ) == words
    assert json.loads(run("pineforge-check prices.csv --facts facts.json --json", 0)) == (
        check_file(PRICES, facts=MARKET)
    )
    assert path.read_bytes() == original


def test_guide_report_for_missing_bars(run: Run) -> None:
    case = Path(__file__).with_name("price_check") / "cases" / "missing-bars"
    Path("prices.csv").write_bytes((case / "file.csv").read_bytes())
    Path("facts.json").write_bytes((case / "facts.json").read_bytes())
    report = json.loads((case / "report.json").read_bytes())
    words = report_text(report) + "\n"
    assert run("pineforge-check prices.csv --facts facts.json", 0) == words
    assert run(
        "pineforge-check prices.csv --timezone America/New_York --session 0930-1600 --mintick 0.01",
        0,
    ) == words
    assert json.loads(run("pineforge-check prices.csv --facts facts.json --json", 0)) == report


def test_short_hours_in_market_facts_count_only_the_corrected_openings(run: Run) -> None:
    case = Path(__file__).with_name("price_check") / "cases" / "cut-short-holiday"
    Path("prices.csv").write_bytes((case / "file.csv").read_bytes())
    Path("facts.json").write_bytes((case / "facts.json").read_bytes())
    output = run(
        "pineforge-check prices.csv --facts facts.json --bar 60 --json "
        "--asked-from 1735722000000 --asked-to 1736283600000", 1,
    )
    assert json.loads(output) == json.loads((case / "report.json").read_bytes())


@pytest.mark.parametrize("correction", [False, [1], [20250230, "0900-1100"], [20250701, "bad"]])
def test_invalid_corrections_are_not_ignored(run: Run, correction: object) -> None:
    data = json.dumps({**MARKET, "session_corrections": [correction]})
    Path("facts.json").write_text(data, encoding="utf-8")
    assert "--facts" in run("pineforge-check prices.csv --facts facts.json", 2)


def test_named_column_and_closing_clock(run: Run) -> None:
    data = "time,open,high,low,close,Last\n2025-01-02 10:00,27,29,26,81,28\n"
    Path("prices.csv").write_text(data, encoding="utf-8")
    output = run(
        "pineforge-check prices.csv --clock Asia/Taipei --column close=Last "
        "--closing 60 --bar 60 --json", 0
    )
    report = json.loads(output)
    assert report["data"]["first"] == "2025-01-02T01:00:00Z"
    assert report["data"]["bar"] == "60"
    assert "closings_moved" in [item["kind"] for item in report["findings"]]


def test_assurances_apply_to_the_right_findings(run: Run) -> None:
    rows = []
    for minute in range(30, 45):
        if minute != 32:
            price = 700 if minute == 37 else 27
            rows.append(f"2025-01-02T14:{minute}:00Z,{price},{price + 1},{price - 1},{price},5\n")
    Path("prices.csv").write_text(HEADER + "".join(rows), encoding="utf-8")
    output = run(
        "pineforge-check prices.csv --timezone UTC --session 24x7 "
        "--gaps no-trade --prices proven --json", 0
    )
    findings = json.loads(output)["findings"]
    assert {item["kind"]: item["values"]["reason"] for item in findings} == {
        "missing_bars": "no_trade", "jumps": "proven"
    }
    assert all(item["grade"] == "note" for item in findings)


@pytest.mark.parametrize(
    ("options", "side", "count"),
    [
        ("--asked-from 2025-01-02T06:30:00-05:00", "beginning", 12),
        ("--asked-to 1735840800000", "end", 11),
        ("--asked-from 1735817400000 --asked-to 2025-01-02T18:00:00Z", "both", 23),
        ("--asked-to 2025-01-02T17:45:00Z", None, 0),
        ("--asked-to 2025-01-02T17:45:00.001Z", "end", 11),
    ],
)
def test_requested_time_limits(run: Run, options: str, side: str | None, count: int) -> None:
    command = f"pineforge-check prices.csv --timezone UTC --session 24x7 {options} --json"
    output = run(command, 1 if side else 0)
    findings = json.loads(output)["findings"]
    if side:
        assert findings[0]["kind"] == "cut_short"
        assert findings[0]["values"] == {"bars": count, "side": side}
    else:
        assert not findings


@pytest.mark.parametrize(
    ("ask", "data", "choices"),
    [
        ("clock", HEADER + FIRST.replace("Z", ""),
         ["--clock UTC", "--clock America/New_York", "--clock America/New_York+7"]),
        ("day_first", HEADER + FIRST.replace("2025-01-02", "03/04/2025"),
         ["--day-first", "--month-first"]),
        ("decimal", "time;open;high;low;close\n2025-01-02T14:30Z;27,100;29,100;26,100;28,100\n",
         ["--decimal comma", "--decimal point"]),  # PowerShell refuses a bare comma.
        ("column", "time,open,high,low,close,close\n" + FIRST.replace(",5\n", ",27\n"),
         ["--column close=5", "--column close=6"]),
        ("column", HEADER.rstrip() + ",volume,volume\n" + FIRST.rstrip() + ",7,9\n",
         ["--column volume=6", "--column volume=7", "--column volume=8"]),
        ("columns", "when,one,two,three,four,five\n" + FIRST,
         ["--column time=1 --column open=2 --column high=3 --column low=4 "
          "--column close=5 --column volume=6"]),
    ],
)
def test_each_printed_answer_reads_the_file(
    run: Run, ask: str, data: str, choices: list[str]
) -> None:
    Path("prices.csv").write_bytes(data.encode())
    report = check_file(data)
    assert report["findings"][0]["values"]["ask"] == ask
    assert json.loads(run("pineforge-check prices.csv --json", 1)) == report
    words = run("pineforge-check prices.csv", 1)
    hint = words.splitlines()[-1]
    assert words == report_text(report) + "\n" + hint + "\n"
    answers = re.findall(
        r"--clock [A-Za-z_/]+(?:\+[0-9]+)?|--(?:day|month)-first|--decimal [a-z]+|"
        r"--column [a-z]+=[0-9]+(?: --column [a-z]+=[0-9]+)*", hint
    )
    assert answers == choices
    for answer in answers:
        command = "pineforge-check prices.csv " + answer
        answered = run(command, 0)
        result = json.loads(run(command + " --json", 0))
        assert result["data"]["rows"] == 1
        assert not any(item["kind"] == "question" for item in result["findings"])
        assert answered.startswith(_printed(result))
        columns = "The columns were read like this: time = when, open = one, "
        assert (columns in answered) == (ask == "columns")
        if ask == "day_first":
            day = "2025-04-03" if answer == "--day-first" else "2025-03-04"
            assert result["data"]["first"] == day + "T14:30:00Z"
    assert Path("prices.csv").read_bytes() == data.encode()


def test_unclear_bar_size_names_the_option(run: Run) -> None:
    rows = "".join(
        f"2025-01-0{day}T{hour}:30:00Z,27,29,26,28,5\n" for day in (6, 7, 8, 9) for hour in (14, 18)
    )
    Path("prices.csv").write_text(HEADER + rows, encoding="utf-8")
    report = check_file(HEADER + rows)
    words = run("pineforge-check prices.csv", 0)
    assert words == _printed(report) and "--bar 240" in words
    assert json.loads(run("pineforge-check prices.csv --json", 0)) == report
    answered = run("pineforge-check prices.csv --bar 240", 0)
    assert "8 bars of 240 minutes" in answered and "--bar" not in answered


def test_day_stamp_question_and_printed_answers(run: Run) -> None:
    cases = Path(__file__).with_name("price_check") / "cases"
    question = cases / "question-day-stamp"
    data = (question / "file.csv").read_bytes()
    Path("prices.csv").write_bytes(data)
    Path("facts.json").write_bytes((question / "facts.json").read_bytes())
    command = "pineforge-check prices.csv --facts facts.json"
    report = json.loads((question / "report.json").read_bytes())
    assert json.loads(run(command + " --json", 1)) == report
    words = run(command, 0).splitlines()
    assert words[1:3] == [f"  {command} --day-stamp beginning", f"  {command} --day-stamp end"]
    unknown = json.loads((cases / "day-stamp-unknown" / "report.json").read_bytes())
    assert "\n".join(words[4:]) == report_text(unknown)
    for answer in ("--day-stamp beginning", "--day-stamp end", "--day-stamp unknown"):
        case = cases / ("day-stamp-" + answer.split()[1])
        expected = json.loads((case / "report.json").read_bytes())
        assert run(f"{command} {answer}", 0) == report_text(expected) + "\n"
        assert json.loads(run(f"{command} {answer} --json", 0)) == expected
    assert Path("prices.csv").read_bytes() == data


@pytest.mark.parametrize("stamp", [None, "beginning", "end", "unknown"])
def test_day_stamp_forwarding(run: Run, stamp: str | None) -> None:
    option = "" if stamp is None else f" --day-stamp {stamp}"
    with patch("pineforge_data.cli.check.check_file", wraps=check_file) as check:
        run("pineforge-check prices.csv" + option, 0)
    assert check.call_args.kwargs["told"] == ({} if stamp is None else {"dayStamp": stamp})


def test_help_names_the_weekdays_in_every_example_of_hours(run: Run) -> None:
    help_text = run("pineforge-check --help", 0)
    hours = re.findall(r"\b[0-9]{4}-[0-9]{4}(?::[0-9]+)?", help_text)
    assert hours
    for example in hours:
        assert re.fullmatch(r"[0-9]{4}-[0-9]{4}:[1-7]+", example), example


def test_help_can_be_piped_like_any_answer(run: Run) -> None:
    help_text = run("pineforge-check --help", 0)
    assert "standard input" in help_text
    assert "--day-stamp {beginning,end,unknown}" in help_text
    for option in (
        "--json", "--timezone", "--session", "--mintick", "--holidays", "--facts", "--bar",
        "--clock", "--day-first", "--month-first", "--decimal", "--column", "--closing",
        "--gaps", "--prices", "--asked-from", "--asked-to",
    ):
        assert option in help_text


def test_missing_path_is_not_a_report(run: Run) -> None:
    assert "missing.csv" in run("pineforge-check missing.csv --json", 2)
    assert not Path("missing.csv").exists()
    assert "facts.json" in run("pineforge-check prices.csv --facts facts.json", 2)
    run("pineforge-check .", 2)
    run("pineforge-check", 2)


@pytest.mark.parametrize(
    "options",
    [
        "--unknown", "--timez UTC", "--timezone Nowhere/Here", "--session 0930-2460",
        "--mintick 0", "--mintick -1", "--mintick NaN", "--mintick inf", "--mintick 1_2",
        "--holidays 20250229", "--holidays 20250101,", "--bar 0", "--bar 1441", "--bar 13M",
        "--clock Mars/Crater", "--clock UTC+25", "--day-first --month-first", "--decimal :",
        "--day-stamp", "--day-stamp middle",
        "--column close", "--column close=", "--column other=Last", "--column volume=0",
        "--column close=-1", "--column high=3 --column high=4", "--closing 0", "--closing 1441",
        "--prices maybe", "--gaps yes", "--asked-from 2025-01-02T14:00:00", "--asked-to -1",
        "--asked-from 2025-02-29T14:00Z", "--asked-to 99999999999999999999999",
        "--asked-from 1735817400000 --asked-to 1735817400000",
        "--asked-from 1735817400001 --asked-to 1735817400000",
    ],
)
def test_bad_option_is_a_command_error(run: Run, options: str) -> None:
    assert options.split()[0] in run(f"pineforge-check prices.csv {options}", 2)
    assert Path("prices.csv").read_bytes() == PRICES


@pytest.mark.parametrize("option", ["--asked-from", "--asked-to"])
@pytest.mark.parametrize("number", ["1735817400", "20250102", "0", "17358174000"])
def test_seconds_are_not_taken_for_milliseconds(run: Run, option: str, number: str) -> None:
    said = run(f"pineforge-check prices.csv {option} {number}", 2)
    assert option in said and "13 digits" in said
    assert "add 000" in said and "2025-01-01T00:00:00Z" in said


def test_early_times_in_milliseconds_are_taken(run: Run) -> None:
    assert "2 bars" not in run("pineforge-check prices.csv --asked-to 999999999999", 0)
    assert "add 000" not in run("pineforge-check prices.csv --asked-from 999999999999", 1)


@pytest.mark.parametrize(
    "data",
    [
        b"\xff", b"{", b"[]", b"null", b"{\"syminfo\": []}", b"{\"timezone\": 2}",
        b"{\"session\": \"invalid\"}", b"{\"mintick\": true}", b"{\"mintick\": -1}",
        b"{\"mintick\": NaN}", b"{\"session_holidays\": 20250101}",
        b"{\"session_holidays\": [20250431]}", b"{\"session_holidays\": [\"20250101\"]}",
    ],
)
def test_bad_facts_are_not_silently_ignored(run: Run, data: bytes) -> None:
    path = Path("facts.json")
    path.write_bytes(data)
    assert "--facts" in run("pineforge-check prices.csv --facts facts.json --json", 2)
    assert path.read_bytes() == data


@pytest.mark.parametrize(
    "tick",
    ["NaN", "Infinity", "-Infinity", "1e999", "9" * 350, str(int(sys.float_info.max) + 1)],
    ids=["nan", "infinity", "negative-infinity", "exponent", "350-digits", "above-max"],
)
def test_facts_price_step_must_fit_a_float(run: Run, tick: str) -> None:
    path = Path("facts.json")
    original = ("{\"mintick\": " + tick + "}").encode()
    path.write_bytes(original)
    error = run("pineforge-check prices.csv --facts facts.json --json", 2)
    assert "--facts" in error and "mintick" in error
    assert path.read_bytes() == original


def test_largest_finite_step_is_valid(run: Run) -> None:
    tick = int(sys.float_info.max)
    Path("facts.json").write_text(json.dumps({"mintick": tick}), encoding="utf-8")
    output = run("pineforge-check prices.csv --facts facts.json --json", 0)
    assert json.loads(output)["facts"]["mintick"] == tick
