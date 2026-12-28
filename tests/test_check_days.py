"""Which end of its day does a bar's time mark? The file says it by its form, or leaves it open."""

from __future__ import annotations

import io
import json
import shlex
import sys
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pineforge_data.cli.check import main
from pineforge_data.price_check import Facts, check_file

OURS = "timestamp,open,high,low,close,volume"
OTHER = "time,open,high,low,close,volume"
COIN = [datetime(2025, 1, 6, tzinfo=UTC) + timedelta(n) for n in range(30)]
READ_AS_BEGINNING = (
    "Each time was read as the beginning of its day, as pineforge-fetch writes it. If this file "
    "comes from elsewhere and its times mark the end of the day, add --day-stamp end."
)
MIDNIGHT = "Each daily bar in this file has a midnight as its time. Does that midnight begin the "
Run = Callable[[str, int], tuple[str, str]]


@pytest.fixture
def run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Run:
    monkeypatch.chdir(tmp_path)

    def invoke(command: str, status: int) -> tuple[str, str]:
        program, *args = shlex.split(command)
        assert program == "pineforge-check"
        code = main(args)
        out, err = capsys.readouterr()
        assert code == status, (command, out, err)
        return out, err

    return invoke


def _ms(at: datetime) -> str:
    return str(int(at.timestamp()) * 1000)


def _iso(at: datetime) -> str:
    return at.isoformat()


def _text(
    times: Iterable[datetime], header: str = OURS, written: Callable[[datetime], str] = _ms,
    more: str = "",
) -> str:
    return header + "\n" + "".join(
        f"{written(at)},{100 + n},{103 + n},{98 + n},{101 + n},{5 + n}{more}\n"
        for n, at in enumerate(times)
    )


def test_the_downloader_s_own_days_need_no_answer(run: Run) -> None:
    Path("btc.csv").write_text(_text(COIN))
    out, err = run("pineforge-check btc.csv", 0)
    assert out.startswith("30 bars of 1 day, from 6 January 2025 00:00 to 4 February 2025 00:00")
    assert out.splitlines()[-1] == READ_AS_BEGINNING and "day_stamp" not in out and not err
    out, err = run("pineforge-check btc.csv --json", 0)
    assert json.loads(out) == check_file(_text(COIN), told={"dayStamp": "beginning"})
    assert err == f"pineforge-check: {READ_AS_BEGINNING}\n"


def test_an_answer_wins_over_the_form(run: Run) -> None:
    Path("btc.csv").write_text(_text(COIN))
    out, _ = run("pineforge-check btc.csv --day-stamp end", 0)
    assert "from 5 January 2025 00:00 to 3 February 2025 00:00" in out
    assert READ_AS_BEGINNING not in out
    out, _ = run("pineforge-check btc.csv --day-stamp unknown", 0)
    assert "does not tell whether each day stands at its beginning" in out
    assert READ_AS_BEGINNING not in out


def test_the_weekdays_win_over_the_form(run: Run) -> None:
    ends = [at + timedelta(1) for at in COIN if at.weekday() < 5]
    Path("share.csv").write_text(_text(ends))
    out, _ = run("pineforge-check share.csv", 0)
    assert "from 6 January 2025 00:00 to 4 February 2025 00:00" in out
    assert READ_AS_BEGINNING not in out


def test_hours_in_the_downloader_s_form_have_no_such_line(run: Run) -> None:
    Path("btc.csv").write_text(_text(COIN[0] + timedelta(hours=n) for n in range(60)))
    assert READ_AS_BEGINNING not in run("pineforge-check btc.csv", 0)[0]


@pytest.mark.parametrize("facts", [None, {"timezone": "America/Chicago", "session": "1700-1600"}])
def test_an_evening_that_opens_the_next_day_needs_no_answer(facts: Facts | None) -> None:
    evenings = [datetime(2025, 1, day, 22, tzinfo=UTC) for day in (6, 7, 8, 9, 13)]
    report = check_file(_text(evenings), facts=facts)
    assert report == check_file(_text(evenings), facts=facts, told={"dayStamp": "beginning"})
    assert not [found for found in report["findings"] if found["kind"] == "question"]


@pytest.mark.parametrize("text", [
    _text(COIN, OTHER),
    _text(COIN, OURS.replace("close,volume", "volume,close")),
    _text(COIN, OURS.upper()),
    _text(COIN, OURS + ",trades", more=",7"),
    _text(COIN, OURS, _iso),
    _text(COIN, OURS, lambda at: _ms(at)[:-3]),
    _text(COIN, OURS, lambda at: _ms(at) + "000"),
    _text(COIN, OURS, lambda at: "+" + _ms(at)),
    _text(COIN, OURS, lambda at: _ms(at) + ".0"),
], ids=["another name", "another order", "capitals", "more columns", "written dates", "seconds",
        "microseconds", "a sign", "a fraction"])
def test_every_other_form_still_leaves_it_open(text: str) -> None:
    asked = [found for found in check_file(text)["findings"] if found["kind"] == "question"]
    assert [found["values"] for found in asked] == [{"ask": "day_stamp"}]


def test_an_open_question_stops_nothing_else(run: Run) -> None:
    Path("a coin.csv").write_text(_text(COIN, OTHER))
    out, err = run("pineforge-check 'a coin.csv' --mintick 1", 0)
    lines = out.splitlines()
    assert lines[0].startswith(MIDNIGHT) and not err
    known, _ = run("pineforge-check 'a coin.csv' --mintick 1 --day-stamp unknown", 0)
    assert out.endswith(known) and out.count(MIDNIGHT) == 1
    commands = [line.strip() for line in lines if line.startswith("  pineforge-check")]
    assert [command.split()[-2:] for command in commands] == [
        ["--day-stamp", "beginning"], ["--day-stamp", "end"]]
    for command, first in zip(commands, ("6 January", "5 January"), strict=True):
        answered, _ = run(command, 0)
        assert f"30 bars of 1 day, from {first} 2025" in answered
        assert MIDNIGHT not in answered


def test_an_evening_isn_t_called_a_midnight(run: Run) -> None:
    evenings = [datetime(2025, 1, day, 22, tzinfo=UTC) for day in (6, 7, 8, 9, 13)]
    Path("coin.csv").write_text(_text(evenings, OTHER))
    out, _ = run("pineforge-check coin.csv --timezone America/Chicago --session 1700-1600", 0)
    assert out.startswith("Does the time on each daily bar mark the beginning or the end of that ")
    assert "midnight" not in out.splitlines()[0] and "\n5 bars of 1 day, " in out


def test_what_is_wrong_is_found_behind_the_open_question(run: Run) -> None:
    rows = _text(COIN, OTHER).splitlines()
    rows[9] = rows[9].replace(",111,", ",1,", 1)  # A high below everything else.
    Path("coin.csv").write_text("\n".join(rows) + "\n")
    out, _ = run("pineforge-check coin.csv", 1)
    assert out.startswith(MIDNIGHT) and "\nstop: 1 bar can't be" in out


def test_the_question_can_come_through_a_pipe(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(_text(COIN, OTHER).encode())))
    out, _ = run("pineforge-check -", 0)
    assert out.startswith(MIDNIGHT) and "\n30 bars of 1 day, " in out


def test_a_program_still_gets_the_question(run: Run) -> None:
    Path("coin.csv").write_text(_text(COIN, OTHER))
    out, err = run("pineforge-check coin.csv --json", 1)
    asked = [finding for finding in json.loads(out)["findings"] if finding["kind"] == "question"]
    assert [finding["values"] for finding in asked] == [{"ask": "day_stamp"}] and not err


def test_a_program_answers_by_the_name_it_is_asked_by() -> None:
    text = _text(COIN)
    end = check_file(text, told={"dayStamp": "end"})
    assert check_file(text, told={"day_stamp": "end"}) == end != check_file(text)


@pytest.mark.parametrize("told,words", [
    ({"daystamp": "end"}, "told has no 'daystamp'. It can have clock, closing, columns, "
                          "day_first, day_stamp, decimal and market"),
    ({"day_stamp": "ending"}, "day_stamp is 'beginning', 'end' or 'unknown', not 'ending'"),
    ({"decimal": "comma"}, "decimal is ',' or '.', not 'comma'"),
    ({"day_first": "no"}, "day_first is True or False, not 'no'"),
    ({"day_stamp": "end", "dayStamp": "beginning"}, "told has two answers to day_stamp"),
    ({"dayFirst": True, "day_first": False}, "told has two answers to day_first"),
])
def test_a_slip_in_an_answer_isn_t_taken_for_no_answer(
    told: dict[str, object], words: str
) -> None:
    with pytest.raises(ValueError) as caught:
        check_file(_text(COIN), told=told)
    assert str(caught.value) == words


def test_a_program_counts_columns_from_zero_as_the_page_says(run: Run) -> None:
    text = _text(COIN, "timestamp,open,high,low,Settle,volume")
    Path("coin.csv").write_text(text)
    out, _ = run("pineforge-check coin.csv --json --column close=5 --day-stamp end", 0)
    assert json.loads(out) == check_file(text, told={"columns": {"close": 4}, "day_stamp": "end"})


def test_a_question_that_nothing_can_be_read_without_still_stops(run: Run) -> None:
    Path("coin.csv").write_text(_text(COIN[:12], "date,open,high,low,close,volume",
                                      lambda at: f"{at.day - 5:02}/02/2025"))
    out, _ = run("pineforge-check coin.csv", 1)
    assert "(day_first)" in out and "Say it with --day-first or --month-first." in out
