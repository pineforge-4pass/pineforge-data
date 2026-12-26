"""What the command says to somebody who has never seen it: answers, columns, options and doubts."""

from __future__ import annotations

import io
import json
import re
import shlex
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from pineforge_data.cli.check import main
from pineforge_data.price_check import Facts, check_file, report_text

CASES = Path(__file__).with_name("price_check") / "cases"
NEW_YORK = ZoneInfo("America/New_York")
SHARES: Facts = {
    "timezone": "America/New_York", "session": "0930-1600:23456", "mintick": 0.01,
}
MARKET = "--timezone America/New_York --session 0930-1600:23456 --mintick 0.01"
Run = Callable[[str, int], tuple[str, str]]


@pytest.fixture
def run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Run:
    monkeypatch.chdir(tmp_path)

    def invoke(command: str, status: int) -> tuple[str, str]:
        code: int | str | None
        try:
            code = main(shlex.split(command))
        except SystemExit as exc:
            code = exc.code
        out, err = capsys.readouterr()
        assert code == status, (command, out, err)
        return out, err

    return invoke


def _rows(days: int = 15, *, late: int = 0, step: float = 0.01) -> list[tuple[datetime, str]]:
    """Hourly bars of a share in New York, all inside the hours unless they come late."""
    rows = []
    price = 5000
    day = datetime(2025, 1, 6, 9, 30, tzinfo=NEW_YORK)
    for number in range(days):
        if (day + timedelta(number)).weekday() > 4:
            continue
        for hour in range(7):
            last, price = price, price + (number * 7 + hour * 5) % 13 - 6
            prices = (last, max(last, price) + 2, min(last, price) - 2, price)
            opens = day + timedelta(number, hours=hour + late)
            rows.append((opens.astimezone(UTC), ",".join(f"{part * step:.4f}" for part in prices)))
    return rows


def _file(rows: list[tuple[datetime, str]], header: str = "time,open,high,low,close") -> str:
    return header + "\n" + "".join(f"{at:%Y-%m-%dT%H:%M:%SZ},{prices}\n" for at, prices in rows)


@pytest.mark.parametrize("choice", [
    "close=9", "volume=Umsatz", "date=7", "open=Close*", "time=9 --column date=1",
])
def test_a_column_that_is_not_there_is_refused(run: Run, choice: str) -> None:
    Path("prices.csv").write_text(_file(_rows()), encoding="utf-8")
    out, err = run(f"prices.csv --column {choice}", 2)
    assert not out
    assert f"--column {choice.split()[0]}" in err and "no such column" in err
    assert "1 time, 2 open, 3 high, 4 low, 5 close" in err


def test_a_column_that_is_there_is_taken_by_number_and_by_name(run: Run) -> None:
    text = _file(_rows(), "time,open,high,low,close").replace("close", "close,Settle", 1)
    text = "\n".join(line if n == 0 else line + ",50" for n, line in enumerate(text.splitlines()))
    Path("prices.csv").write_text(text + "\n", encoding="utf-8")
    for choice in ("close=5", "close=close", "close=Close"):
        assert run(f"prices.csv --column {choice} {MARKET}", 0)[0].startswith("77 bars")


def test_a_missing_column_of_a_file_without_names_is_refused(run: Run) -> None:
    text = _file(_rows()).split("\n", 1)[1]
    Path("prices.csv").write_text(text, encoding="utf-8")
    _, err = run("prices.csv --column close=6", 2)
    assert "--column close=6" in err and "has 5 columns" in err


@pytest.mark.parametrize("name", ["comma", ","])
def test_the_decimal_sign_can_be_named(run: Run, name: str) -> None:
    text = "time;open;high;low;close\n2025-01-02T14:30Z;27,100;29,100;26,100;28,100\n"
    Path("prices.csv").write_text(text, encoding="utf-8")
    comma = check_file(text, facts={"mintick": 1}, told={"decimal": ","})
    point = check_file(text, facts={"mintick": 1}, told={"decimal": "."})
    assert comma != point
    command = "prices.csv --mintick 1 --json --decimal"
    assert json.loads(run(f'{command} "{name}"', 1)[0]) == comma
    assert json.loads(run(f"{command} point", 0)[0]) == point


def test_commas_that_may_mean_thousands_are_asked_about(run: Run) -> None:
    rows = ['Date,Open,High,Low,Close,Volume']
    for number in range(40):
        day = datetime(2025, 3, 3, tzinfo=UTC) + timedelta(number)
        price = 23_300 + number * 7 % 60
        prices = (price, price + 80, price - 70, price + 11)
        if day.weekday() < 5:
            rows.append(f"{day:%Y/%m/%d}," + ",".join(f'"{part:,}"' for part in prices) + ",8070")
    Path("prices.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    market = "--timezone Asia/Taipei --session 0845-1345:23456 --mintick 1"
    for facts in ("", market):
        out, _ = run(f"prices.csv {facts}", 1)
        assert "The comma in the numbers can mean thousands or decimals" in out
        assert out.splitlines()[-1] == "Say it with --decimal comma or --decimal point."
    assert "Nothing was found" in run(f"prices.csv {market} --decimal point", 0)[0]
    assert "120 of 120 prices" in run(f"prices.csv {market} --decimal comma", 1)[0]


@pytest.mark.parametrize(("header", "words"), [
    ("time,open,high,low,close", None),
    ("Date,Open,High,Low,Close", None),
    ("open_time,open,high,low,close",
     "time = open_time, open = open, high = high, low = low, close = close"),
    ("Date,Open,High,Low,Price", "time = Date, open = Open, high = High, low = Low, close = Price"),
])
def test_columns_with_other_names_are_shown(run: Run, header: str, words: str | None) -> None:
    text = _file(_rows(), header)
    Path("prices.csv").write_text(text, encoding="utf-8")
    out, _ = run(f"prices.csv {MARKET}", 0)
    wanted = report_text(check_file(text, facts=SHARES)) + "\n"
    if words is not None:
        wanted += f"The columns were read like this: {words}.\n"
    assert out == wanted


def test_columns_without_names_are_shown_by_number(run: Run) -> None:
    text = _file(_rows()).split("\n", 1)[1].replace("T", ",")
    Path("prices.csv").write_text(text, encoding="utf-8")
    out, _ = run(f"prices.csv {MARKET}", 0)
    assert out.endswith(
        "The columns have no names. They were read like this: "
        "date = 1, time = 2, open = 3, high = 4, low = 5, close = 6.\n"
    )


def test_names_that_a_console_cannot_write_do_not_stop_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    text = _file(_rows(), "日期,開盤價,最高價,最低價,收盤價")
    Path("prices.csv").write_text(text, encoding="utf-8")
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    assert main(shlex.split(f"prices.csv {MARKET}")) == 0
    sys.stdout.flush()
    said = raw.getvalue().decode("cp1252")
    assert said.startswith("77 bars") and "close = \\u6536" in said


@pytest.mark.parametrize("late", [1, -1])
def test_a_wrong_clock_may_be_a_wrong_fact(run: Run, late: int) -> None:
    text = _file(_rows(30, late=late))
    Path("prices.csv").write_text(text, encoding="utf-8")
    report = check_file(text, facts=SHARES)
    assert report["findings"][0]["kind"] == "other_time_zone"
    words = report_text(report)
    doubt = (
        "If the file is right, the time zone or the trading hours that you gave are wrong: "
        "those of another market look the same."
    )
    assert words.splitlines()[-1] == doubt
    assert run(f"prices.csv {MARKET}", 1)[0] == words + "\n"


def _local_file() -> str:
    """The same bars with the times of New York and no zone behind them."""
    return "time,open,high,low,close\n" + "".join(
        f"{at.astimezone(NEW_YORK):%Y-%m-%d %H:%M},{prices}\n" for at, prices in _rows(30)
    )


def test_a_clock_that_was_named_is_doubted_first(run: Run) -> None:
    Path("prices.csv").write_text(_local_file(), encoding="utf-8")
    out, _ = run(f"prices.csv {MARKET} --clock UTC", 1)
    assert out.splitlines()[-1] == (
        "If the file is right, look first at the clock that you named for its times, UTC. "
        "Times without a zone are often on the market's own, America/New_York. A time zone or "
        "trading hours of another market look the same."
    )
    assert "Nothing was found" in run(f"prices.csv {MARKET} --clock America/New_York", 0)[0]
    report = check_file(_local_file(), facts=SHARES, told={"clock": "UTC"})
    assert report_text(report, told={"clock": "UTC"}) + "\n" == out
    assert "the clock that you named" not in report_text(report)


def test_the_market_s_own_clock_is_not_advised_again(run: Run) -> None:
    rows = [(at + timedelta(hours=1), prices) for at, prices in _rows(30)]
    text = "time,open,high,low,close\n" + "".join(
        f"{at.astimezone(NEW_YORK):%Y-%m-%d %H:%M},{prices}\n" for at, prices in rows
    )
    Path("prices.csv").write_text(text, encoding="utf-8")
    out, _ = run(f"prices.csv {MARKET} --clock America/New_York", 1)
    assert out.splitlines()[-1] == (
        "If the file is right, look first at the clock that you named for its times, "
        "America/New_York. A time zone or trading hours of another market look the same."
    )


def test_nobody_is_asked_for_something_that_cannot_be_said() -> None:
    case = CASES / "hour-closes"
    report = json.loads((case / "report.json").read_bytes())
    assert "If so, say that the clock is right." in report["findings"][0]["text"]
    words = report_text(report)
    assert "Or the clock is right, and the last bar of each day is from after the close.\n" in words
    assert "say that the clock is right" not in words


def test_a_market_that_never_closes_says_so_beside_a_finding_too() -> None:
    rows = "".join(
        f"{datetime(2025, 1, 6, tzinfo=UTC) + timedelta(hours=n):%Y-%m-%dT%H:%M:%SZ},"
        f"{50 + n % 7},{58 + n % 7},{48 + n % 7},{51 + n % 7}\n" for n in range(200) if n != 77
    )
    facts: Facts = {"timezone": "UTC", "session": "24x7", "mintick": 1}
    report = check_file("time,open,high,low,close\n" + rows, facts=facts)
    assert report["verdict"] == "look"
    assert report_text(report).splitlines()[-1] == (
        "This market never closes, so these checks can't see a clock that runs hours off."
    )
    share = report_text(check_file(_file(_rows()[:30] + _rows()[33:]), facts=SHARES))
    assert "never closes" not in share


def test_adjusted_prices_lie_between_the_steps_too(run: Run) -> None:
    text = _file(_rows(step=0.00937))
    Path("prices.csv").write_text(text, encoding="utf-8")
    report = check_file(text, facts=SHARES)
    assert [item["kind"] for item in report["findings"] if item["grade"] != "note"] == ["off_step"]
    assert report["verdict"] == "wrong"
    assert report_text(report).splitlines()[-1] == (
        "Prices that were adjusted for dividends or splits lie between the steps, too. "
        "If yours are, leave out the price step (mintick)."
    )
    assert "adjusted" not in run(f"prices.csv {MARKET.partition(' --mintick')[0]}", 0)[0]


def test_a_market_that_never_closes_does_not_show_its_clock() -> None:
    rows = "".join(
        f"{datetime(2025, 1, 6, tzinfo=UTC) + timedelta(hours=n):%Y-%m-%dT%H:%M:%SZ},"
        f"{50 + n % 7},{58 + n % 7},{48 + n % 7},{51 + n % 7}\n" for n in range(200)
    )
    for session in ("24x7", "0000-2400:1234567"):
        facts: Facts = {"timezone": "UTC", "session": session, "mintick": 1}
        report = check_file("time,open,high,low,close\n" + rows, facts=facts)
        assert report["verdict"] == "clean" and not report["not_checked"]
        last = report_text(report).splitlines()[-1]
        assert "times that run hours off" not in last
        assert "This market never closes, so they can't see a clock that runs hours off" in last
    share = report_text(check_file(_file(_rows()), facts=SHARES)).splitlines()[-1]
    assert "times that run hours off" in share and "never closes" not in share


def test_a_clean_report_does_not_claim_to_see_every_jump() -> None:
    last = report_text(check_file(_file(_rows()), facts=SHARES)).splitlines()[-1]
    assert "single prices far from their neighbours" in last and "jumps" not in last


def test_closing_times_name_the_option_that_reads_them(run: Run) -> None:
    rows = [(at + timedelta(minutes=30 if at.astimezone(NEW_YORK).hour == 15 else 60), prices)
            for at, prices in _rows(30)]
    Path("prices.csv").write_text(_file(rows), encoding="utf-8")
    out, _ = run(f"prices.csv {MARKET}", 1)
    assert "The times look like those at which the bars end" in out
    assert out.splitlines()[-1] == (
        "If these are the times at which the bars end, read the file with --closing 60."
    )
    # Other hours would make the file look right, and every bar would stay one bar late.
    assert "If the file is right" not in out
    assert "If the file is right" not in run(f"prices.csv {MARKET} --clock UTC", 1)[0]
    assert "Nothing was found" in run(f"prices.csv {MARKET} --closing 60", 0)[0].replace(
        "Nothing was found that needs a look", "Nothing was found"
    )


@pytest.mark.parametrize("form", [
    "2025-03-03 09:30", "03/13/2025 09:30:00", "20250303 093000", "1740994200", "1740994200000",
])
def test_the_named_forms_of_a_time_are_read(run: Run, form: str) -> None:
    Path("prices.csv").write_text(f"time,open,high,low,close\n{form},5,7,4,6\n", encoding="utf-8")
    assert run("prices.csv --clock America/New_York", 0)[0].startswith("1 bar, ")


def test_a_time_that_cannot_be_read_names_forms_that_can(run: Run) -> None:
    Path("prices.csv").write_text(
        "time,open,high,low,close\n03-Mar-25,5,7,4,6\n04-Mar-25,5,7,4,6\n", encoding="utf-8"
    )
    out, _ = run("prices.csv", 1)
    assert "2 times can't be read" in out
    assert out.splitlines()[-1] == (
        "Times can be written like 2025-03-03 09:30, 03/13/2025 09:30:00 or 20250303 093000, "
        "or as seconds or milliseconds since 1970."
    )


def test_a_file_in_another_encoding_says_how_to_save_it(run: Run) -> None:
    Path("prices.csv").write_bytes("Größe;Zeit\n".encode("cp1252"))
    out, _ = run("prices.csv", 1)
    assert "Save the file as UTF-8. In Excel that is the file type \"CSV UTF-8\"." in out


def test_unknown_columns_name_two_columns_for_date_and_time(run: Run) -> None:
    Path("prices.csv").write_text(
        "when,one,two,three,four,five\n2025-01-02T14:30:00Z,27,29,26,28,5\n", encoding="utf-8"
    )
    out, _ = run("prices.csv", 1)
    assert out.endswith("If date and time stand in two columns, name both, as date and as time.\n")


def test_missing_columns_say_how_to_name_them(run: Run) -> None:
    """Prices such as 203 look like times of day, so nothing here looks like a row of prices."""
    rows = "".join(f"{day:02}.01.2026,203,201,203,200\n" for day in range(12, 24))
    Path("prices.csv").write_text("Datum,Zuletzt,Beginn,Hoch,Tief\n" + rows, encoding="utf-8")
    out, _ = run("prices.csv", 1)
    assert "stop: " in out and "--column time=1 --column open=2" in out.splitlines()[-1]
    named = "--column time=1 --column open=3 --column high=4 --column low=5 --column close=2"
    assert run(f"prices.csv {named}", 0)[0].startswith("12 bars")


def test_the_market_file_of_the_lessons_is_taken(run: Run) -> None:
    text = _file(_rows())
    Path("prices.csv").write_text(text, encoding="utf-8")
    market = {
        "type": "stock", "currency": "USD", "mintick": 0.01, "pointvalue": 1, "mincontract": 1,
        "session": "0930-1600:23456", "timezone": "America/New_York",
    }
    wanted = check_file(text, facts=SHARES)
    for value in (market, {"syminfo": market}):
        Path("market.json").write_text(json.dumps(value), encoding="utf-8")
        out, err = run("prices.csv --facts market.json --json", 0)
        assert json.loads(out) == wanted and not err


def test_a_step_can_be_given_as_a_scale(run: Run) -> None:
    text = _file(_rows())
    Path("prices.csv").write_text(text, encoding="utf-8")
    market = {**SHARES, "mintick": None, "pricescale": 100, "minmove": 25}
    Path("market.json").write_text(json.dumps(market), encoding="utf-8")
    out, err = run("prices.csv --facts market.json --json", 1)
    assert json.loads(out) == check_file(text, facts={**SHARES, "mintick": 0.25}) and not err
    for bad in ({"pricescale": 0, "minmove": 1}, {"pricescale": "100", "minmove": 1}):
        Path("market.json").write_text(json.dumps({**SHARES, "mintick": None, **bad}))
        assert "pricescale" in run("prices.csv --facts market.json", 2)[1]


def test_a_table_of_steps_leaves_the_step_unchecked_and_says_why(run: Run) -> None:
    Path("prices.csv").write_text(_file(_rows()), encoding="utf-8")
    market = {**SHARES, "mintick": 0.5, "variable_tick_size": "0.01 10 0.05 50 0.1 100 0.5"}
    Path("market.json").write_text(json.dumps(market), encoding="utf-8")
    why = (
        "Whether the prices lie on the market's price steps: here the step changes with the "
        "price (variable_tick_size)."
    )
    out, _ = run("prices.csv --facts market.json", 0)
    assert f"not checked: {why}\n" in out
    assert "wasn't given" not in out and "whole multiple" not in out
    report = json.loads(run("prices.csv --facts market.json --json", 0)[0])
    assert [item["text"] for item in report["not_checked"]] == [why]


def test_facts_that_a_check_has_no_use_for_are_named_and_passed_over(run: Run) -> None:
    text = _file(_rows())
    Path("prices.csv").write_text(text, encoding="utf-8")
    market = {**SHARES, "sector": "Energy", "sesion": "24x7", "currency": "USD"}
    Path("market.json").write_text(json.dumps(market), encoding="utf-8")
    said = "pineforge-check: passed over in market.json: sector, sesion\n"
    out, err = run("prices.csv --facts market.json", 0)
    assert out == report_text(check_file(text, facts=SHARES)) + "\n" and err == said
    out, err = run("prices.csv --facts market.json --json", 0)
    assert json.loads(out) == check_file(text, facts=SHARES) and err == said


def test_the_question_for_a_clock_names_metatrader_s(run: Run) -> None:
    rows = "2025.03.03 01:00,1.05,1.06,1.04,1.05\n2025.03.03 02:00,1.05,1.06,1.04,1.05\n"
    Path("prices.csv").write_text("time,open,high,low,close\n" + rows, encoding="utf-8")
    assert run("prices.csv", 1)[0].splitlines()[-1] == (
        "Say it with --clock, for example --clock UTC or --clock America/New_York. "
        "MetaTrader's times are often --clock America/New_York+7."
    )


@pytest.mark.parametrize("option", [True, False])
def test_hours_joined_by_a_u_are_refused_with_the_way_to_write_them(
    run: Run, option: bool
) -> None:
    Path("prices.csv").write_text(_file(_rows()), encoding="utf-8")
    hours = "1900-0745U0830-1320:23456"
    Path("market.json").write_text(json.dumps({"syminfo": {
        "timezone": "America/Chicago", "session": hours,
    }}), encoding="utf-8")
    told = f"--timezone America/Chicago --session {hours}" if option else "--facts market.json"
    out, err = run(f"prices.csv {told}", 2)
    assert not out
    assert "write a comma in place of the U" in err
    assert "1900F-0745,0830-1320:23456" in err


def test_a_week_that_was_counted_from_monday_is_named(run: Run) -> None:
    Path("prices.csv").write_text(_file(_rows(), "time,open,high,low,close"), encoding="utf-8")
    words = "In trading hours 1 is Sunday: Monday to Friday is :23456, not :12345."
    market = MARKET.replace(":23456", ":12345")
    assert words in run(f"prices.csv {market}", 0)[0].splitlines()
    assert words not in run(f"prices.csv {MARKET}", 0)[0]


def test_the_guide_s_early_close_is_taken(run: Run) -> None:
    guide = Path(__file__).resolve().parents[1] / "docs" / "price-check.md"
    named = re.search(r'`"session_corrections": (\[\[.*?\]\])`', guide.read_text(encoding="utf-8"))
    assert named and json.loads(named[1]) == [[20241129, "0930-1300"]]
    rows = []
    for number in range(12):
        day = datetime(2024, 11, 25, 9, 30, tzinfo=NEW_YORK) + timedelta(number)
        if day.weekday() < 5 and number != 3:
            opens = [day + timedelta(minutes=30 * bar) for bar in range(7 if number == 4 else 13)]
            rows += [(at.astimezone(UTC), "50,51,49,50" if at.minute else "50,52,49,51")
                     for at in opens]
    Path("prices.csv").write_text(_file(rows), encoding="utf-8")
    market = {"timezone": "America/New_York", "session": "0930-1600:23456", "mintick": 0.01,
              "session_holidays": [20241128]}
    Path("before.json").write_text(json.dumps(market), encoding="utf-8")
    market["session_corrections"] = json.loads(named[1])
    Path("market.json").write_text(json.dumps(market), encoding="utf-8")
    assert "6 of 117 bars aren't there" in run("prices.csv --facts before.json", 0)[0]
    assert "Nothing was found" in run("prices.csv --facts market.json", 0)[0]


def test_the_clock_of_a_broker_can_be_named(run: Run) -> None:
    rows = [(at.astimezone(NEW_YORK) + timedelta(hours=7), prices) for at, prices in _rows(100)]
    text = "time,open,high,low,close\n" + "".join(
        f"{at:%Y.%m.%d %H:%M},{prices}\n" for at, prices in rows
    )
    Path("prices.csv").write_text(text, encoding="utf-8")
    out, _ = run(f"prices.csv {MARKET} --clock America/New_York+7", 0)
    assert "Nothing was found that needs a look; 1 note." in out
    assert "from 6 January 2025 14:30 to 15 April 2025 19:30 UTC" in out
