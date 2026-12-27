"""No answer that was given is passed over: where the file says something else, the command says so.

One made-up file for each option of which the check could also decide by itself.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from pineforge_data.cli.check import main

NEW_YORK = ZoneInfo("America/New_York")
MARKET = "--timezone America/New_York --session 0930-1600:23456 --mintick 0.01"
HEADER = "time,open,high,low,close"
Run = Callable[[str, int], str]


@pytest.fixture
def run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Run:
    """Everything that a person sees, the errors too."""
    monkeypatch.chdir(tmp_path)

    def invoke(options: str, status: int) -> str:
        code: int | str | None
        try:
            code = main(["prices.csv", *shlex.split(options)])
        except SystemExit as exc:
            code = exc.code
        out, err = capsys.readouterr()
        assert code == status, (options, out, err)
        return out + err

    return invoke


def _share(minutes: int, *, late: int = 0) -> list[datetime]:
    """Openings of a share in New York on eight days from 6 January 2025."""
    days = [datetime(2025, 1, 6, 9, 30, tzinfo=NEW_YORK) + timedelta(n) for n in range(10)]
    return [
        day + timedelta(minutes=minute + late)
        for day in days if day.weekday() < 5 for minute in range(0, 390, minutes)
    ]


def _days(*, stamped_at_the_end: bool, count: int = 60) -> list[datetime]:
    """The days from Monday to Friday, each at the midnight that begins or ends it."""
    first = datetime(2025, 1, 6, tzinfo=UTC)
    return [
        first + timedelta(n + stamped_at_the_end) for n in range(count)
        if (first + timedelta(n)).weekday() < 5
    ]


def _write(
    times: Iterable[datetime],
    form: Callable[[datetime], str],
    *,
    header: str = HEADER,
    separator: str = ",",
    number: Callable[[float], str] = "{:.2f}".format,
) -> None:
    rows = [header.replace(",", separator)]
    for n, at in enumerate(times):
        opening, close = (100 + (step * 7 % 13) * 0.25 for step in (n, n + 1))
        cells = (opening, max(opening, close) + 0.5, min(opening, close) - 0.5, close)
        rows.append(separator.join([form(at), *(number(cell) for cell in cells)]))
    Path("prices.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")


def _zoned(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seconds(at: datetime) -> str:
    return str(int(at.timestamp()))


def test_a_decimal_sign_is_taken_at_its_word(run: Run) -> None:
    def german(value: float) -> str:
        return f"{value:.2f}".replace(".", ",")

    _write(_share(60), _zoned, separator=";", number=german)
    run(f"{MARKET} --decimal comma", 0)
    said = run(f"{MARKET} --decimal point", 1)
    assert "224 cells that should hold a number don't." in said
    assert "line 2, open" in said
    assert "leave out --decimal point" in said

    _write(_share(60), _zoned, number=lambda value: f'"{value * 200:,.1f}"')
    run("--decimal point", 0)
    said = run("--decimal comma", 1)
    assert "line 2, open" in said and "leave out --decimal comma" in said


@pytest.mark.parametrize(("form", "right", "wrong"), [
    ("%d/%m/%Y %H:%M", "--day-first", "--month-first"),
    ("%m/%d/%Y %H:%M", "--month-first", "--day-first"),
])
def test_the_order_of_day_and_month_is_taken_at_its_word(
    run: Run, form: str, right: str, wrong: str
) -> None:
    _write(_share(60), lambda at: at.strftime(form))
    clock = f"{MARKET} --clock America/New_York"
    assert "56 bars" in run(f"{clock} {right}", 0)
    said = run(f"{clock} {wrong}", 1)
    assert "21 times are written in another form than the first one." in said
    assert "line 37" in said  # The 13th of January is the first day that no month can be.
    assert f"leave out {wrong}" in said


def _in_utc(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M")


@pytest.mark.parametrize(("form", "header"), [
    (_zoned, HEADER), (_seconds, HEADER), (_in_utc, HEADER.replace("time", "time (UTC)")),
], ids=["with a Z", "seconds", "UTC in the header"])
def test_a_clock_that_the_times_do_not_need_is_named(
    run: Run, form: Callable[[datetime], str], header: str
) -> None:
    _write(_share(60), form, header=header)
    words = "--clock America/New_York wasn't used: the times in this file"
    assert words in run(f"{MARKET} --clock America/New_York", 0)
    assert "wasn't used" not in run(MARKET, 0)


def test_a_clock_that_the_times_need_is_used(run: Run) -> None:
    _write(_share(60), lambda at: at.strftime("%Y-%m-%d %H:%M"))
    assert "wasn't used" not in run(f"{MARKET} --clock America/New_York", 0)


@pytest.mark.parametrize("option", ["--bar", "--closing"])
def test_bars_cannot_be_longer_than_the_way_to_the_next_one(run: Run, option: str) -> None:
    _write(_share(15, late=15 if option == "--closing" else 0), _zoned)
    for market in ("", MARKET):
        said = run(f"{market} {option} 60", 2)
        assert f"{option} 60: the bars in this file begin 15 minutes apart" in said
        run(f"{market} {option} 15", 0)


@pytest.mark.parametrize("option", ["--bar 1", "--bar 60", "--closing 60"])
def test_a_shorter_bar_may_belong_to_a_thin_market(run: Run, option: str) -> None:
    _write(_share(60, late=60 if "closing" in option else 0), _zoned)
    assert "apart" not in run(option, 0)


def test_a_file_with_every_bar_twice_is_told_that_and_nothing_else(run: Run) -> None:
    _write([at for at in _share(60) for _ in range(2)], _zoned)
    for option in ("--bar 60", "--closing 60"):
        assert "56 bars" in run(option, 1) or "apart" not in run(option, 1)


@pytest.mark.parametrize("days", [1, 2, 3, 5, 8])
@pytest.mark.parametrize("times", [((9, 30), (12, 0)), ((9, 30), (13, 30))])
def test_the_true_size_of_a_share_s_four_hours_is_never_refused(
    run: Run, days: int, times: tuple[tuple[int, int], ...]
) -> None:
    """The first bar of a day, or its last one, can be cut short by the hours."""
    bars = [
        day.replace(hour=hour, minute=minute)
        for day in _share(390)[:days] for hour, minute in times
    ]
    _write(bars, _zoned)
    assert f"{2 * days} bars of 240 minutes" in run(f"{MARKET} --bar 240", 0)
    _write([at + timedelta(hours=4) for at in bars], _zoned)
    run(f"{MARKET} --closing 240 --bar 240", 0)


def test_a_size_that_the_file_leaves_open_is_believed_and_named(run: Run) -> None:
    bars = [day.replace(hour=hour, minute=minute)
            for day in _share(390)[:5] for hour, minute in ((9, 30), (12, 0))]
    _write(bars, _zoned)
    assert "Most bars in this file begin 150 minutes apart, which is less than --bar 240." in run(
        "--bar 240", 0)
    assert "Most bars" not in run("--bar 150", 0)


@pytest.mark.parametrize(("size", "own"), [("W", "1 day"), ("D", "60 minutes")])
def test_days_and_weeks_are_held_against_the_file_too(run: Run, size: str, own: str) -> None:
    times = _days(stamped_at_the_end=False) if size == "W" else _share(60)
    _write(times, _zoned)
    assert f"--bar {size}: the bars in this file begin {own} apart" in run(f"--bar {size}", 2)


@pytest.mark.parametrize("market", ["", MARKET])
def test_a_day_stamp_that_the_weekdays_disprove_is_named(run: Run, market: str) -> None:
    _write(_days(stamped_at_the_end=True), _zoned)
    said = run(f"{market} --day-stamp beginning", 0)
    assert "--day-stamp beginning wasn't followed: by the weekdays" in said
    assert "ends its day" in said
    assert "--day-stamp" not in run(f"{market} --day-stamp end", 0)

    _write(_days(stamped_at_the_end=False), _zoned)
    said = run(f"{market} --day-stamp end", 0)
    assert "--day-stamp end wasn't followed: by the weekdays" in said
    assert "begins its day" in said
    assert "--day-stamp" not in run(f"{market} --day-stamp beginning", 0)


def test_midnights_without_a_zone_are_midnights_too(run: Run) -> None:
    _write(_days(stamped_at_the_end=False), lambda at: at.strftime("%Y-%m-%d %H:%M"))
    said = run(f"{MARKET} --day-stamp end", 0)
    assert "--day-stamp end wasn't followed: by the weekdays" in said
    assert "--day-stamp" not in run(f"{MARKET} --day-stamp beginning", 0)


def test_a_day_stamp_that_the_column_s_name_disproves_is_named(run: Run) -> None:
    every = [datetime(2025, 1, 6, tzinfo=UTC) + timedelta(n) for n in range(30)]
    _write(every, _zoned, header=HEADER.replace("time", "open_time"))
    said = run("--day-stamp end", 0)
    assert "--day-stamp end wasn't followed: the column is called open_time" in said


@pytest.mark.parametrize("times", [
    _share(60), [day.replace(hour=16, minute=0) for day in _share(390)],
    [datetime(2025, 1, 6, tzinfo=UTC) + timedelta(7 * n) for n in range(20)],
], ids=["hours", "days at the close", "weeks"])
def test_a_day_stamp_without_midnights_is_named(run: Run, times: list[datetime]) -> None:
    _write(times, _zoned)
    words = "--day-stamp end wasn't used: it is for bars of one day that stand at a midnight."
    assert words in run("--day-stamp end", 0)


def test_a_day_stamp_that_the_file_leaves_open_is_followed(run: Run) -> None:
    every = [datetime(2025, 1, 6, tzinfo=UTC) + timedelta(n) for n in range(30)]
    _write(every, _zoned)
    for answer in ("beginning", "end", "unknown"):
        said = run(f"--timezone UTC --session 24x7 --day-stamp {answer}", 0)
        assert "--day-stamp" not in said


@pytest.mark.parametrize("length", ["D", "W", "1440"])
def test_a_closing_of_days_is_refused_with_the_option_for_it(run: Run, length: str) -> None:
    _write(_days(stamped_at_the_end=True), _zoned)
    said = run(f"--closing {length}", 2)
    assert f"--closing {length}: this option is for bars that are shorter than a day" in said
    assert "--day-stamp end" in said


def test_a_wrong_closing_is_doubted_before_the_market(run: Run) -> None:
    """Other hours would make the report clean, and every bar would open an hour early."""
    _write(_share(60), _zoned)
    last = run(f"{MARKET} --closing 60", 1).splitlines()[-1]
    assert last.startswith("If the file is right, look first at the closing times that you named")
    assert "60 minutes" in last and "the times in the file may be openings already" in last

    _write(_share(60), lambda at: at.strftime("%Y-%m-%d %H:%M"))
    last = run(f"{MARKET} --clock America/New_York --closing 60", 1).splitlines()[-1]
    assert last.startswith("If the file is right, look first at the closing times that you named")


@pytest.mark.parametrize("form", [_zoned, lambda at: f"{at:%Y-%m-%d}"], ids=["midnights", "dates"])
def test_a_closing_of_minutes_beside_days_is_refused(
    run: Run, form: Callable[[datetime], str]
) -> None:
    _write(_days(stamped_at_the_end=True), form)
    said = run("--closing 60", 2)
    assert "--closing 60: the bars in this file begin 1 day apart" in said
    assert "--day-stamp end" in said


def test_an_hour_a_day_can_be_named_as_what_it_is(run: Run) -> None:
    """A thin market with one hourly bar each day looks like days."""
    _write([day.replace(hour=16) for day in _share(390)], _zoned)
    assert "If each bar is only 60 minutes long, say --bar 60 as well" in run("--closing 60", 2)
    said = run("--bar 60 --closing 60", 0)
    assert "from 6 January 2025 20:30" in said and "apart" not in said


def test_a_point_that_may_group_thousands_names_its_option(run: Run) -> None:
    _write(_share(60), _zoned, separator=";", number="{:.3f}".format)
    words = "If a point stands between thousands here, say --decimal comma."
    assert words in run(MARKET, 0).splitlines()
    assert words not in run(f"{MARKET} --decimal point", 0)


def test_a_file_that_holds_more_than_was_asked_for_is_told(run: Run) -> None:
    _write(_share(60), _zoned)
    words = "The file has bars outside the period that you named"
    inside = "--asked-from 2025-01-06T14:30:00Z --asked-to 2025-01-15T21:30:00Z"
    assert words not in run(f"{MARKET} {inside}", 0)
    assert words in run(f"{MARKET} --asked-from 2025-01-08T14:30:00Z", 0)
    assert words in run(f"{MARKET} --asked-to 2025-01-10T00:00:00Z", 0)


def test_a_name_that_two_columns_have_is_refused(run: Run) -> None:
    rows = "".join(f"2025-01-06T{hour:02}:30:00Z,10,13,9,12,7,11\n" for hour in range(9, 20))
    Path("prices.csv").write_text("time,open,high,low,close,volume,close\n" + rows)
    said = run("--column close=close", 2)
    assert "--column close=close: columns 5 and 7 have this name; say the number" in said
    run("--column close=5", 0)
    run("--column close=7", 0)


def test_a_column_is_taken_at_its_word_and_shown(run: Run) -> None:
    _write(_share(60), _zoned)
    assert "close = open" in run("--column close=2", 0)


def test_a_program_that_reads_the_json_learns_of_it_on_the_error_stream(
    run: Run, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(_share(60), _zoned)
    assert main(["prices.csv", "--json", "--clock", "America/New_York"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["data"]["rows"] == 56
    assert "--clock America/New_York wasn't used" in err


def test_two_price_steps_in_one_market_file_have_to_agree(run: Run) -> None:
    _write(_share(60), _zoned)
    market: dict[str, object] = {"mintick": 0.01, "pricescale": 100, "minmove": 1}
    Path("market.json").write_text(json.dumps(market), encoding="utf-8")
    run("--facts market.json", 0)
    Path("market.json").write_text(json.dumps(market | {"pricescale": 4}), encoding="utf-8")
    assert "mintick is 0.01, but minmove / pricescale is 0.25" in run("--facts market.json", 2)


NUMBERS = "--column time=1 --column open=2 --column high=3 --column low=4 --column close=5"


@pytest.mark.parametrize("answer", [
    "", "--column open=open", "--column time=close_time", "--column time=1", NUMBERS,
])
def test_times_at_the_end_of_each_bar_are_not_taken_for_openings(run: Run, answer: str) -> None:
    """The file says it in its heading. Naming its columns doesn't change that."""
    ends = [at + timedelta(minutes=15) for at in _share(15)]
    _write(ends, _zoned)
    Path("prices.csv").write_text(Path("prices.csv").read_text().replace("time", "close_time", 1))
    hint = ("The column close_time gives the end of each bar. Say how long a bar is. "
            "Here the ends are 15 minutes apart: --closing 15.")
    assert hint in run(answer, 1).splitlines()
    assert "from 6 January 2025 14:30 " in run(f"{answer} --closing 15", 0)
    assert "--closing 60: the bars in this file begin 15 minutes apart" in run(
        f"{answer} --closing 60", 2)


def test_the_closing_column_beside_the_opening_one_is_no_opening_either(run: Run) -> None:
    rows = "".join(
        f"2025-01-06T{hour:02}:00:00Z,10,13,9,12,7,2025-01-06T{hour:02}:59:59Z\n"
        for hour in range(9, 20)
    )
    Path("prices.csv").write_text("open_time,open,high,low,close,volume,close_time\n" + rows)
    assert "from 6 January 2025 09:00 " in run("", 0)
    assert "from 6 January 2025 09:00 " in run("--column volume=volume", 0)
    assert "The column close_time gives the end of each bar." in run("--column time=7", 1)
