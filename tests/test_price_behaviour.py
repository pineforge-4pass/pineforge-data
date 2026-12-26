"""How market hours, bar values and reader faults affect a price report."""

from __future__ import annotations

import json
import math
import re
import struct
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal, TypedDict

import pytest

from pineforge_data.price_check import KINDS, Facts, Finding, PriceCheck, Report, report_text

MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
START = 1_736_121_600_000
TIME_2100 = 4_102_444_800_000
ALWAYS: Facts = {"timezone": "Etc/UTC", "session": "24x7"}
FINE: Facts = {**ALWAYS, "mintick": 1e-9}
NEW_YORK: Facts = {"timezone": "America/New_York", "session": "0930-1600"}
CHICAGO: Facts = {"timezone": "America/Chicago", "session": "1700-1600"}
TAIPEI: Facts = {"timezone": "Asia/Taipei", "session": "1500-0500,0845-1345"}
PROFILE: Facts = {
    "timezone": "Asia/Taipei",
    "session": "1500F-0500,0845-1345E0845-1346:3456|1500F3-0500F2,0845-1345E0845-1346:2",
}
NEW_YORK_ALL_DAY: Facts = {**NEW_YORK, "session": "24x7"}
CASES = Path(__file__).with_name("price_check") / "cases"


class Bar(TypedDict):
    open: float
    high: float
    low: float
    close: float
    volume: float | None


def _ms(instant: str) -> int:
    moment = datetime.fromisoformat(instant)
    assert moment.tzinfo is not None
    return int(moment.timestamp() * 1000)


def _weekdays(first: str, count: int) -> list[str]:
    current = date.fromisoformat(first)
    dates = []
    while len(dates) < count:
        if current.weekday() < 5:
            dates.append(current.isoformat())
        current += timedelta(days=1)
    return dates


def _session(
    dates: Sequence[str], offset: str, start: str, end: str, minutes: int
) -> list[int]:
    times = []
    for day in dates:
        first = _ms(f"{day}T{start}:00{offset}")
        stop = _ms(f"{day}T{end}:00{offset}")
        if stop <= first:
            stop += DAY
        times.extend(range(first, stop, minutes * MINUTE))
    return times


def _taipei(dates: Sequence[str], minutes: int) -> list[int]:
    return sorted(
        _session(dates, "+08:00", "08:45", "13:45", minutes)
        + _session(dates, "+08:00", "15:00", "05:00", minutes)
    )


def _omit(times: Sequence[int], *absent: str) -> list[int]:
    remove = {_ms(instant) for instant in absent}
    return [stamp for stamp in times if stamp not in remove]


def _place(
    line: int | None, start: str, end: str | None = None, count: int = 1
) -> dict[str, Any]:
    def utc(text: str) -> str:
        return datetime.fromisoformat(text).astimezone(UTC).isoformat().replace("+00:00", "Z")

    return {"line": line, "from": utc(start), "to": utc(end or start), "count": count}


def _bar(index: int) -> Bar:
    opening = 100 + (index * 37 % 11) / 10
    closing = 100 + ((index + 1) * 37 % 11) / 10
    return {
        "open": opening,
        "high": max(opening, closing) + 0.1,
        "low": min(opening, closing) - 0.1,
        "close": closing,
        "volume": 1000 + index % 50,
    }


def _check(
    times: Sequence[int],
    facts: Facts | None,
    size: str | None = None,
    *,
    bars: Sequence[Bar] | None = None,
    gaps: Literal["no_trade"] | None = None,
    prices: Literal["proven"] | None = None,
) -> Report:
    if facts and facts.get("session"):
        facts = {"mintick": 0.1, **facts}
    check = PriceCheck(facts=facts, bar=size, gaps=gaps, prices=prices)
    for index, stamp in enumerate(times):
        values = _bar(index) if bars is None else bars[index]
        check.row({"line": index + 2, "time": stamp, **values})
    return check.end()


def _kinds(report: Report) -> list[str]:
    return [item["kind"] for item in report["findings"]]


def _finding(report: Report, kind: str) -> Finding:
    for item in report["findings"]:
        if item["kind"] == kind:
            return item
    raise AssertionError(f"Expected {kind} among {_kinds(report)}")


def _expect(actual: Any, **fields: Any) -> None:
    """Compare selected fields, including the length and order of any list of objects."""
    for name, wanted in fields.items():
        value = actual[name]
        if isinstance(wanted, dict):
            _expect(value, **wanted)
        elif isinstance(wanted, list) and wanted and isinstance(wanted[0], dict):
            assert len(value) == len(wanted), name
            for item, expected in zip(value, wanted, strict=True):
                _expect(item, **expected)
        elif isinstance(wanted, bool):
            assert value is wanted, name
        else:
            assert value == wanted, name


WINTER = _weekdays("2025-01-06", 10)
EVENINGS = [
    "2025-01-05", "2025-01-06", "2025-01-07", "2025-01-08", "2025-01-09",
    "2025-01-12", "2025-01-13",
]
SPRING = ["2025-03-08", "2025-03-09", "2025-03-10"]
WEEK = WINTER[:6]
HOURLY = _session(_weekdays("2025-03-03", 3), "-05:00", "09:30", "16:00", 60)


@pytest.mark.parametrize(
    ("facts", "times"),
    [
        pytest.param(
            NEW_YORK,
            _session(["2025-03-06", "2025-03-07"], "-05:00", "09:30", "16:00", 15)
            + _session(["2025-03-10", "2025-03-11"], "-04:00", "09:30", "16:00", 15),
            id="a stock, over the change to summer time",
        ),
        pytest.param(
            NEW_YORK,
            sorted(
                _session(WINTER, "-05:00", "09:30", "10:00", 60)
                + _session(WINTER, "-05:00", "10:00", "16:00", 60)
            ),
            id="hours of a stock that are cut at full hours",
        ),
        pytest.param(
            NEW_YORK,
            _session(WINTER, "-05:00", "09:00", "16:00", 60),
            id="hours that open before the market and reach into its day",
        ),
        pytest.param(
            {"timezone": "Asia/Tokyo", "session": "0900-1130,1230-1530"},
            sorted(
                _session(WINTER, "+09:00", "09:00", "11:30", 30)
                + _session(WINTER, "+09:00", "12:30", "15:30", 30)
            ),
            id="a break at noon",
        ),
        pytest.param(TAIPEI, _taipei(WINTER, 15), id="a night part"),
        pytest.param(
            {**TAIPEI, "session": "1500-0500,0845-1345:23456"},
            _taipei(WINTER, 15),
            id="a night part, the days behind its last part",
        ),
        pytest.param(
            PROFILE,
            sorted(_taipei(WINTER, 15) + _session(WINTER, "+08:00", "13:45", "14:00", 15)),
            id="a profile's full text, with a bar of late trading a day",
        ),
        pytest.param(
            CHICAGO,
            _session(EVENINGS, "-06:00", "17:00", "16:00", 30),
            id="a day that begins on the evening before",
        ),
        pytest.param(
            {**NEW_YORK, "session": "1700-1700:23456"},
            _session(EVENINGS, "-05:00", "17:00", "17:00", 60),
            id="five days without a break",
        ),
        pytest.param(
            NEW_YORK_ALL_DAY,
            _session(SPRING, "Z", "00:00", "00:00", 60),
            id="round the clock on a clock with summer time",
        ),
        pytest.param(
            NEW_YORK_ALL_DAY,
            _session(SPRING, "Z", "00:00", "00:00", 240),
            id="four hours counted in UTC on another clock",
        ),
        pytest.param(
            {**NEW_YORK, "session": "0130-0600:1234567"},
            _session(["2025-11-01"], "-04:00", "01:30", "06:00", 30)
            + _session(["2025-11-02"], "Z", "05:30", "11:00", 30)
            + _session(["2025-11-03"], "-05:00", "01:30", "06:00", 30),
            id=(
                "hours that open in an hour which the clocks go through twice: "
                "they count from the first time"
            ),
        ),
        pytest.param(
            {**ALWAYS, "session": "0900-1700:23456|1000-1200:7"},
            sorted(
                _session(WEEK, "Z", "09:00", "17:00", 60)
                + _session(["2025-01-11"], "Z", "10:00", "12:00", 60)
            ),
            id="hours of its own on a Saturday",
        ),
        pytest.param(ALWAYS, [START + index * 30_000 for index in range(500)], id="half minutes"),
    ],
)
def test_expected_openings(facts: Facts, times: list[int]) -> None:
    report = _check(times, facts)
    assert report["findings"] == []
    assert report["not_checked"] == []
    assert report["verdict"] == "clean"
    assert report["data"]["rows"] == len(times)


def test_gap_spanning_close() -> None:
    """a gap over the end of a day is one place, told with the line behind it"""
    times = _omit(HOURLY, "2025-03-03T15:30:00-05:00", "2025-03-04T09:30:00-05:00")
    result = _check(times, NEW_YORK)
    assert _kinds(result) == ["missing_bars"]
    _expect(
        _finding(result, "missing_bars"),
        count=2,
        of=21,
        values={"longest": 2},
        places=[_place(8, "2025-03-03T20:30:00Z", "2025-03-04T14:30:00Z", 2)],
    )


def test_partial_sessions_at_edges() -> None:
    """only what lies between the first bar and the last one is waited for"""
    assert _kinds(_check(HOURLY[3:-3], NEW_YORK)) == []


def test_gap_place_limit() -> None:
    """more than twenty places are counted, and twenty are listed"""
    dates = _weekdays("2025-01-06", 26)
    times = _session(dates, "-05:00", "09:30", "16:00", 60)
    del times[3::7]
    item = _finding(_check(times, NEW_YORK), "missing_bars")
    _expect(item, count=26, of=26 * 7, more_places=6)
    assert len(item["places"]) == 20


def test_declared_day_off() -> None:
    """a day off that was given isn't counted, and a bar on it lies outside the hours"""
    facts = {**NEW_YORK, "session_holidays": [20250304]}
    _expect(_check(HOURLY[:7] + HOURLY[14:], facts), findings=[], facts={"session_holidays": 1})
    _expect(
        _finding(_check(HOURLY, facts), "outside_hours"),
        count=7,
        of=21,
        places=[_place(9, "2025-03-04T14:30:00Z", "2025-03-04T20:30:00Z", 7)],
    )


def _closed(start: str, end: str) -> list[int]:
    first, stop = _ms(start + "+08:00"), _ms(end + "+08:00")
    times = _taipei(_weekdays("2025-03-10", 5), 60)
    return [stamp for stamp in times if not first <= stamp < stop]


@pytest.mark.parametrize(
    "facts", [TAIPEI, PROFILE],
    ids=[
        f"a day without any bar is one day, whichever day its night counts to: {session}"
        for session in (TAIPEI["session"], PROFILE["session"])
    ],
)
def test_empty_trading_day(facts: Facts) -> None:
    report = _check(_closed("2025-03-12T08:00:00", "2025-03-13T08:00:00"), facts)
    assert _kinds(report) == ["empty_days"]
    _expect(
        _finding(report, "empty_days"),
        count=1,
        places=[_place(40, "2025-03-12T00:45:00Z", "2025-03-12T20:00:00Z")],
    )


@pytest.mark.parametrize(
    "facts", [TAIPEI, PROFILE],
    ids=[
        f"a day part alone that lacks is a hole: {session}"
        for session in (TAIPEI["session"], PROFILE["session"])
    ],
)
def test_absent_day_session(facts: Facts) -> None:
    report = _check(_closed("2025-03-12T08:00:00", "2025-03-12T14:00:00"), facts)
    _expect(
        _finding(report, "missing_bars"),
        count=5,
        places=[_place(40, "2025-03-12T00:45:00Z", "2025-03-12T04:45:00Z", 5)],
    )


@pytest.mark.parametrize(
    "facts", [TAIPEI, PROFILE],
    ids=[
        f"nobody waits for the nights beside a day off, and nobody minds them: {session}"
        for session in (TAIPEI["session"], PROFILE["session"])
    ],
)
def test_nights_around_holiday(facts: Facts) -> None:
    holiday = {**facts, "session_holidays": [20250312]}
    for start, end in [
        ("2025-03-12T08:00:00", "2025-03-13T08:00:00"),
        ("2025-03-11T14:00:00", "2025-03-13T08:00:00"),
        ("2025-03-12T08:00:00", "2025-03-12T14:00:00"),
    ]:
        assert _check(_closed(start, end), holiday)["findings"] == [], (start, end)


def test_distances_without_session() -> None:
    """without the hours only the distances tell something"""
    times = _omit(HOURLY, "2025-03-03T12:30:00-05:00")
    report = _check(times, {"timezone": "America/New_York"})
    _expect(
        _finding(report, "long_gaps"),
        grade="note",
        count=3,
        of=None,
        values={"longest": 17},
        places=[
            _place(5, "2025-03-03T17:30:00Z"),
            _place(8, "2025-03-03T21:30:00Z", "2025-03-04T13:30:00Z", 17),
            _place(15, "2025-03-04T21:30:00Z", "2025-03-05T13:30:00Z", 17),
        ],
    )
    assert [item["needs"] for item in report["not_checked"]] == [["session"], ["mintick"]]


def _thin_session() -> list[int]:
    full = _session(WINTER, "-05:00", "09:30", "16:00", 15)
    return [
        stamp for index, stamp in enumerate(full)
        if index % 11 != 5 and not 3 * 26 <= index < 4 * 26
    ]


def _except(report: Report, *kinds: str) -> list[Finding]:
    return [item for item in report["findings"] if item["kind"] not in kinds]


def test_no_trade_gaps() -> None:
    """are counted as ever, but nobody has to look at them"""
    times = _thin_session()
    strict = _check(times, NEW_YORK)
    vouched = _check(times, NEW_YORK, gaps="no_trade")
    assert [strict["verdict"], vouched["verdict"]] == ["look", "clean"]
    assert _kinds(strict) == ["missing_bars", "empty_days"]
    expected = []
    for item in strict["findings"]:
        prefix = re.split(r"\. Either |: a day off ", item["text"], maxsplit=1)[0]
        expected.append({
            **item,
            "grade": "note",
            "values": {**item["values"], "reason": "no_trade"},
            "text": prefix + ", because nobody traded.",
        })
    assert vouched["findings"] == expected


def test_no_trade_independent_findings() -> None:
    (
        "hide nothing else: not another clock, nor a bar that is there twice, "
        "nor a price beside its step"
    )
    times = _thin_session()
    bars = [_bar(index) for index in range(len(times))]
    late = [stamp + HOUR for stamp in times]
    off = bars.copy()
    off[30] = _bar(30)
    off[30]["high"] += 0.03
    off[30]["close"] += 0.03
    gap_kinds = ("missing_bars", "empty_days")

    def gaps(report: Report) -> list[dict[str, Any]]:
        fields = ("kind", "count", "of", "places", "more_places")
        return [
            {field: item[field] for field in fields}
            for item in report["findings"] if item["kind"] in gap_kinds
        ]

    for expected, values, stamps in [
        (["other_time_zone", "outside_hours"], bars, late),
        (["doubles"], bars[:50] + bars[49:], times[:50] + times[49:]),
        (["off_step"], off, times),
        (
            ["doubles", "other_time_zone", "outside_hours", "off_step"],
            off[:50] + off[49:],
            late[:50] + late[49:],
        ),
    ]:
        strict = _check(stamps, NEW_YORK, bars=values)
        vouched = _check(stamps, NEW_YORK, bars=values, gaps="no_trade")
        others = _except(strict, *gap_kinds)
        assert [item["kind"] for item in others] == expected
        assert _except(vouched, *gap_kinds) == others
        assert gaps(vouched) == gaps(strict)
        assert len(gaps(vouched)) == 2
        assert vouched["verdict"] == ("clean" if strict["verdict"] == "look" else strict["verdict"])
        assert vouched["not_checked"] == strict["not_checked"]


def test_minute_closings() -> None:
    """closing times show in minutes, too, where only one bar a day lies outside"""
    result = _check(_session(WEEK, "-05:00", "09:31", "16:01", 1), NEW_YORK)
    assert _kinds(result) == ["closing_times", "missing_bars", "outside_hours"]
    _expect(
        _finding(result, "closing_times"),
        grade="wrong",
        count=2340,
        of=2340,
        values={"inside_now": 99.7, "inside_moved": 100},
    )


def test_four_days_of_quarter_hour_closings() -> None:
    times = _session(WEEK[:4], "-05:00", "09:45", "16:15", 15)
    result = _check(times, NEW_YORK)
    assert result["data"]["bar"] == "15"
    assert _kinds(result) == ["closing_times", "missing_bars", "outside_hours"]
    clock = _finding(result, "closing_times")
    _expect(clock, grade="wrong", count=104, of=104, values={"inside_moved": 100})
    assert clock["values"]["either_way"] is True
    assert "no_rule" not in clock
    _expect(
        _finding(result, "missing_bars"),
        count=3,
        places=[
            _place(28, "2025-01-07T14:30:00Z"),
            _place(54, "2025-01-08T14:30:00Z"),
            _place(80, "2025-01-09T14:30:00Z"),
        ],
    )
    _expect(_finding(result, "outside_hours"), count=4, of=104)


@pytest.mark.parametrize("length", [120, 150, 180])
def test_only_a_short_corrected_last_bar_blocks_the_clock_move(length: int) -> None:
    days = _weekdays("2025-01-06", 9)
    times = []
    for day in days:
        start = _ms(f"{day}T09:00Z")
        end = length if day == days[2] else 240
        times.extend(start + minute * MINUTE for minute in range(60, end, 60))
        times.append(start + end * MINUTE)
    close = (datetime(2025, 1, 8, 9) + timedelta(minutes=length)).strftime("%H%M")
    facts: Facts = {
        "timezone": "UTC", "session": "0900-1300",
        "session_corrections": [(20250108, "0900-" + close), (20250217, "0900-1130")],
    }
    item = _finding(_check(times, facts, "60"), "closing_times")
    if length % 60:
        assert item.get("no_rule") is True
    else:
        assert "no_rule" not in item


@pytest.mark.parametrize("distance", [30, 60, 61])
def test_spring_shift_must_leave_openings_in_order(distance: int) -> None:
    dates = _weekdays("2025-02-17", 30)
    times = _session(dates, "-05:00", "09:30", "16:00", 30)
    change = _ms("2025-03-09T07:00Z")
    report = _check(sorted([*times, change - distance * MINUTE, change]), NEW_YORK, "30")
    item = _finding(report, "no_summer_time")
    if distance <= 60:
        assert item.get("no_rule") is True
    else:
        assert "no_rule" not in item


def test_short_rest() -> None:
    """an hour too late shows where the market rests for an hour a day only"""
    result = _check(_session(EVENINGS, "-06:00", "18:00", "17:00", 30), CHICAGO)
    clock = _finding(result, "other_time_zone")
    assert clock["values"] == {
        "move_minutes": -60, "inside_now": 95.6, "inside_moved": 100,
        "openings_now": 308, "openings_moved": 322,
    }
    assert clock["text"] == (
        "308 of 322 bars open when the market does. One hour earlier all 322 would, "
        "and nothing would be missing."
    )


def test_local_time_as_utc() -> None:
    """the market's own clock written as UTC shows over the change of the clocks as well"""
    days = _weekdays("2025-01-06", 125)
    report = _check(_session(days, "Z", "09:30", "16:00", 15), NEW_YORK)
    _expect(
        _finding(report, "other_time_zone"),
        count=125 * 26,
        of=125 * 26,
        values={"move_minutes": 300, "move_minutes_summer": 240, "inside_moved": 100,
                "openings_moved": 125 * 26},
    )
    assert "no_summer_time" not in _kinds(report)


def test_split_session_clock() -> None:
    """where a day has two breaks a wrong clock shows in one of them"""
    times = _taipei(WINTER, 15)
    for facts in (TAIPEI, PROFILE):
        closing = _check([stamp + 15 * MINUTE for stamp in times], facts)
        assert _kinds(closing) == ["closing_times", "missing_bars", "outside_hours"], facts
        shifted = _check([stamp + 8 * HOUR for stamp in times], facts)
        _expect(_finding(shifted, "other_time_zone")["values"], move_minutes=-480, inside_moved=100)


def test_unchanged_autumn_clock() -> None:
    (
        "a clock that isn't set in autumn is right in summer, and nothing is said "
        "of another time zone"
    )
    days = _weekdays("2025-10-13", 30)
    result = _check(_session(days, "-04:00", "09:30", "16:00", 30), NEW_YORK)
    assert _kinds(result) == ["no_summer_time", "missing_bars", "outside_hours"]
    _expect(
        _finding(result, "no_summer_time"),
        count=15 * 13,
        of=30 * 13,
        places=[_place(15 * 13 + 2, "2025-11-03T13:30:00Z", "2025-11-21T19:30:00Z", 15 * 13)],
    )
    long_bars = _session(days, "-04:00", "09:30", "13:31", 240)
    assert _kinds(_check(long_bars, NEW_YORK)) == ["no_summer_time"]


def test_separate_summers() -> None:
    """each summer is a place of its own"""
    starts = ("2024-01-08", "2024-07-08", "2025-01-06", "2025-07-07")
    days = [day for start in starts for day in _weekdays(start, 5)]
    result = _check(_session(days, "-05:00", "09:30", "16:00", 30), NEW_YORK)
    places = _finding(result, "no_summer_time")["places"]
    assert [(part["from"], part["count"]) for part in places] == [
        ("2024-07-08T14:30:00Z", 65), ("2025-07-07T14:30:00Z", 65)
    ]


def test_partial_clock_evidence() -> None:
    (
        "nothing is said of a clock where only the opening moves with the year, "
        "or where the market never rests"
    )
    winter = _session(_weekdays("2025-03-17", 10), "+01:00", "01:10", "22:00", 10)
    summer = _session(_weekdays("2025-03-31", 10), "+02:00", "02:10", "22:00", 10)
    berlin = {"timezone": "Europe/Berlin", "session": "0110-2200"}
    assert _kinds(_check(winter + summer, berlin)) == ["missing_bars"]
    paused = _session(_weekdays("2025-02-24", 20), "Z", "01:00", "00:00", 60)
    assert _kinds(_check(paused, NEW_YORK_ALL_DAY)) == ["missing_bars", "empty_days"]


@pytest.mark.parametrize(
    ("facts", "times", "size", "expected"),
    [
        pytest.param(
            NEW_YORK, _session(WEEK, "-05:00", "09:30", "16:01", 1), None, ["outside_hours"],
            id="says nothing of an auction behind the close on every day",
        ),
        pytest.param(
            NEW_YORK,
            sorted(
                _session(WEEK, "-05:00", "11:07", "15:00", 23)
                + _session(WEEK, "-05:00", "16:00", "16:01", 1)
            ),
            "1", ["missing_bars", "outside_hours"],
            id=(
                "says nothing of a thin share: its close, but not its opening, "
                "has a trade every day"
            ),
        ),
        pytest.param(
            NEW_YORK, _session(WEEK, "-05:00", "04:00", "20:00", 15), None, ["outside_hours"],
            id="says nothing of early and late trading that the hours don't name",
        ),
        pytest.param(
            NEW_YORK, _session(WEEK, "-05:00", "11:00", "14:00", 15), None, ["missing_bars"],
            id="says nothing of a set inside the hours, which another clock would fit as well",
        ),
        pytest.param(
            {**TAIPEI, "session": "24x7"}, _session(WEEK, "Z", "03:00", "09:00", 60), None,
            ["missing_bars", "empty_days"],
            id="says nothing of a market without a night",
        ),
    ],
)
def test_no_clock_warning(
    facts: Facts, times: list[int], size: str | None, expected: list[str]
) -> None:
    assert _kinds(_check(times, facts, size)) == expected


def test_daily_dates() -> None:
    """a day is told by its date, whether it stands at the opening or at midnight"""
    for offset in ("Z", "-05:00"):
        times = [_ms(f"{day}T00:00:00{offset}") for day in _weekdays("2025-03-03", 10)]
        _expect(_check(times, NEW_YORK), findings=[], data={"bar": "D"})
        missing = f"2025-03-05T00:00:00{offset}"
        result = _check(_omit(times, missing), NEW_YORK)
        _expect(_finding(result, "empty_days"), count=1, of=10, places=[_place(4, missing)])


def test_closed_day() -> None:
    """a day on which nobody trades lies outside"""
    dates = [*_weekdays("2025-03-03", 10), "2025-03-16"]
    report = _check([_ms(day + "T00:00:00Z") for day in dates], NEW_YORK)
    _expect(
        _finding(report, "outside_hours"),
        count=1, of=11, places=[_place(12, "2025-03-16T00:00:00Z")],
    )


def test_weekly_and_monthly_gaps() -> None:
    """weeks and months count by their distance"""
    weeks = [START + index * 7 * DAY for index in range(12)]
    _expect(_check(weeks, NEW_YORK), findings=[], data={"bar": "W"})
    absent = "2025-01-27T00:00:00Z"
    _expect(
        _finding(_check(_omit(weeks, absent), NEW_YORK), "missing_bars"),
        count=1, of=12, places=[_place(5, absent)],
    )
    months = [_ms(f"2023-{month:02d}-01T00:00:00Z") for month in range(1, 13)]
    _expect(_check(months, NEW_YORK), findings=[], data={"bar": "M"})
    june, july = "2023-06-01T00:00:00Z", "2023-07-01T00:00:00Z"
    _expect(
        _finding(_check(_omit(months, june, july), NEW_YORK), "missing_bars"),
        count=2, of=12, places=[_place(7, june, july, 2)],
    )


def test_ambiguous_bar_size() -> None:
    """is asked for where the file doesn't show it, and what hangs on it isn't checked"""
    times = _session(WINTER[:5], "-05:00", "09:30", "16:00", 195)
    report = _check(times, NEW_YORK)
    assert report["data"]["bar"] is None
    assert _kinds(report) == ["bar_size_unclear"]
    assert report["not_checked"] == [{
        "kinds": ["missing_bars", "closing_times"],
        "needs": ["bar"],
        "text": (
            "Which bars are missing: the file doesn't show how long a bar is, "
            "and it wasn't given (bar)."
        ),
    }]
    _expect(_check(times, NEW_YORK, "195"), data={"bar": "195"}, findings=[], not_checked=[])


def _stretches(*parts: tuple[int, int]) -> list[int]:
    start = START
    times = []
    for count, minutes in parts:
        end = start + count * minutes * MINUTE
        times.extend(range(start, end, minutes * MINUTE))
        start = end
    return times


def test_changed_bar_sizes() -> None:
    (
        "that changes is told with every stretch that isn't like the beginning, "
        "from its first bar to its last"
    )
    def change(*parts: tuple[int, int]) -> Finding:
        return _finding(_check(_stretches(*parts), ALWAYS), "bar_size_changes")

    _expect(
        change((310, 60), (290, 15)), count=290, of=600,
        values={"before": "60", "after": "15"}, places=[{"line": 312, "count": 290}],
    )
    _expect(
        change((333, 1), (150, 5), (217, 1)), count=150, of=700,
        values={"before": "1", "after": "5"}, places=[{"line": 335, "count": 150}],
    )
    _expect(
        change((200, 5), (200, 15), (200, 60), (200, 5)), count=400,
        values={"before": "5", "after": "15"},
        places=[{"line": 202, "count": 200}, {"line": 402, "count": 200}],
    )


def test_stable_bar_size() -> None:
    (
        "doesn't change where trading gets thin, where days are off, "
        "or where the last bar of a day is shorter"
    )
    times = _stretches((300, 1))
    times.extend(
        START + 6 * HOUR + (2 * index + int(index % 10 == 0)) * MINUTE for index in range(300)
    )
    assert _kinds(_check(times, ALWAYS)) == ["missing_bars"]
    short = []
    for day in _weekdays("2025-01-06", 60):
        short.extend(_session([day], "Z", "09:00", "15:00", 120))
        short.extend([_ms(day + "T15:00:00Z"), _ms(day + "T15:30:00Z")])
    assert _kinds(_check(short, {**ALWAYS, "session": "0900-1600"})) == []


def test_days_then_hours() -> None:
    """days before hours: nothing is held against the hours, for a bar of a day lies in none"""
    days = [_ms(day + "T00:00:00Z") for day in _weekdays("2024-09-02", 90)]
    hourly = _session(_weekdays("2025-01-06", 20), "-05:00", "09:30", "16:00", 60)
    report = _check(days + hourly, NEW_YORK)
    assert _kinds(report) == ["bar_size_changes"]
    assert _finding(report, "bar_size_changes")["text"] == (
        "The bars change their size: 1 day at first, 60 minutes later."
    )
    assert report["not_checked"] == [{
        "kinds": [
            "missing_bars", "empty_days", "outside_hours", "odd_hour", "closing_times",
            "other_time_zone", "no_summer_time",
        ],
        "needs": ["readable_file"],
        "text": (
            "Which bars should be there, and whether the clock is right: "
            "that shows only once all bars have one size."
        ),
    }]


def test_bar_spelling() -> None:
    """is taken as it is given, in one spelling"""
    times = [_ms(day + "T14:30:00Z") for day in WINTER[:3]]
    for given, expected in [
        ("D", "D"), ("1D", "D"), ("1440", "1440"), ("60S", "1"), ("7D", "W"),
        ("3M", "3M"), ("15m", "D"), ("", "D"),
    ]:
        assert _check(times, None, given)["data"]["bar"] == expected, given


def _bars(count: int = 300) -> list[Bar]:
    return [_bar(index) for index in range(count)]


def _minutes(count: int) -> list[int]:
    return list(range(START, START + count * MINUTE, MINUTE))


def _series(bars: Sequence[Bar], *, reverse: bool = False) -> Report:
    times = _minutes(len(bars))
    if reverse:
        return _check(times[::-1], FINE, bars=bars[::-1])
    return _check(times, FINE, bars=bars)


def _scale(index: int, factor: float) -> Bar:
    bar = _bar(index)
    bar["open"] *= factor
    bar["high"] *= factor
    bar["low"] *= factor
    bar["close"] *= factor
    return bar


def _flat(price: float = 100, volume: float | None = 0) -> Bar:
    return {"open": price, "high": price, "low": price, "close": price, "volume": volume}


def _locations(report: Report, kind: str) -> list[list[Any]]:
    return [
        [place[key] for key in ("line", "count", "percent", "ratio") if key in place]
        for item in report["findings"] if item["kind"] == kind
        for place in item["places"]
    ]


def test_jumps() -> None:
    (
        "a wrong price is a jump, whether it is the whole bar, its close alone or its low alone, "
        "for one bar or for two"
    )
    bars = _bars()
    bars[40] = _scale(40, 1.38)
    assert _locations(_series(bars), "jumps") == [[42, 1, 38.7]]
    bars[40] = {**_bar(40), "high": 140, "close": 139}
    assert _locations(_series(bars), "jumps") == [[42, 1, 39.2]]
    bars[40] = {**_bar(40), "low": 1}
    assert _locations(_series(bars), "jumps") == [[42, 1, -99]]
    bars[40:42] = [_scale(40, 0.1), _scale(41, 0.1)]
    bars[200] = _scale(200, 10)
    assert _locations(_series(bars), "jumps") == [[42, 2, -90], [202, 1, 901]]


def test_one_jump() -> None:
    """says one as one"""
    bars = _bars()
    bars[40] = _scale(40, 1.38)
    report = _series(bars)
    words = "1 bar moves more than 10 times as far as usual and the next one takes it back."
    assert _finding(report, "jumps")["text"] == words
    assert report_text(report).split("\n")[1:] == [
        "look: " + words,
        "  line 42: 6 January 2025 00:40 UTC, 1 bar, 38.7 percent",
        "This market never closes, so these checks can't see a clock that runs hours off.",
    ]


def test_proven_prices_and_no_trade() -> None:
    (
        "whoever made the file may vouch for its prices: its jumps are counted as ever, "
        "but nobody has to look at them"
    )
    bars = _bars()
    bars.extend(_scale(index, 0.5) for index in range(300, 600))
    for index in (40, 90):
        bars[index] = _scale(index, 1.38)
    bars[200]["close"] += 0.03
    bars[200]["high"] += 0.03
    times = _minutes(610)
    del times[500:510]
    facts = {**ALWAYS, "mintick": 0.05}
    strict = _check(times, facts, bars=bars)
    proven = _check(times, facts, bars=bars, prices="proven")
    quiet = _check(times, facts, bars=bars, gaps="no_trade")
    both = _check(times, facts, bars=bars, prices="proven", gaps="no_trade")
    assert {"missing_bars", "jumps", "splits", "off_step"} <= set(_kinds(strict))
    assert _finding(proven, "jumps") == {
        **_finding(strict, "jumps"),
        "grade": "note",
        "values": {"times": 10, "reason": "proven"},
        "text": (
            "2 bars move more than 10 times as far as usual and the next ones take it back. "
            "The market really did that: every price is proven."
        ),
    }
    assert _except(proven, "jumps") == _except(strict, "jumps")
    assert _finding(quiet, "jumps") == _finding(strict, "jumps")
    assert _finding(quiet, "missing_bars")["values"]["reason"] == "no_trade"
    assert _finding(both, "jumps") == _finding(proven, "jumps")
    assert _finding(both, "missing_bars") == _finding(quiet, "missing_bars")
    assert _except(both, "jumps", "missing_bars") == _except(strict, "jumps", "missing_bars")


def test_single_proven_jump() -> None:
    """a proven jump alone leaves nothing to look at, and is one where it is one"""
    bars = _bars()
    bars[40] = _scale(40, 1.38)
    report = _check(_minutes(300), FINE, bars=bars, prices="proven")
    assert report["verdict"] == "clean"
    assert _finding(report, "jumps")["text"] == (
        "1 bar moves more than 10 times as far as usual and the next one takes it back. "
        "The market really did that: every price is proven."
    )


def test_wick_threshold() -> None:
    """a high or a low alone has to go twice as far: such trades are made"""
    for high, close, expected in [
        (109, 108, ["jumps"]), (109, None, []), (112, None, ["jumps"]), (104, 104, [])
    ]:
        bars = _bars()
        bars[40]["high"] = high
        if close is not None:
            bars[40]["close"] = close
        assert _kinds(_series(bars)) == expected, (high, close)


def test_sustained_moves() -> None:
    """a price that travels there and back is none, and neither is one that stays away"""
    bars = _bars()
    bars[40].update(high=139, close=138)
    bars[41].update(open=138, high=138.5)
    assert _kinds(_series(bars)) == []
    shifted = _bars(150)
    shifted.extend(_scale(index, 1.38) for index in range(150, 300))
    assert _kinds(_series(shifted)) == []
    bars = _bars()
    bars[40]["low"] = 80
    assert _kinds(_series(bars)) == ["jumps"]
    bars[42]["high"] = 109
    assert _kinds(_series(bars)) == []


def test_overnight_moves() -> None:
    """the first bar behind a night is held against the others behind a night"""
    times = _session(_weekdays("2025-01-06", 12), "-05:00", "09:30", "16:00", 60)
    bars = [
        Bar(open=100, high=110 if index % 7 == 0 else 100.1, low=99.9,
            close=100 if index % 2 == 0 else 100.1, volume=1)
        for index in range(len(times))
    ]
    assert _kinds(_check(times, NEW_YORK, bars=bars)) == []
    bars[49].update(open=10, high=11, low=9.9, close=10)
    assert _locations(_check(times, NEW_YORK, bars=bars), "jumps") == [[51, 1, -90.1]]


def test_quiet_hours() -> None:
    """some quiet hours don't make jumps of the moves behind them"""
    bars = _bars(6000)
    for index in range(0, 6000, 97):
        bars[index]["high"] = 103
    for index in range(5200, 5800):
        bars[index] = Bar(open=100, high=100.001, low=100, close=100, volume=1)
    assert _kinds(_series(bars)) == []


def test_wilder_days() -> None:
    """neither do wilder days: some hundred bars on, their moves are the usual ones"""
    bars = _bars(7000)
    for index in range(6000):
        high = 100 + (index * 7 % 5) / 100
        bars[index] = Bar(open=100, high=high, low=99.95, close=100, volume=1)
    for index in range(6401, 7000):
        if index % 97 == 0:
            bars[index]["high"] = 107
    assert _kinds(_series(bars)) == []


def test_jumps_at_edges() -> None:
    """looks at the first bars and the last ones as well, as far as there is one on each side"""
    for index in (1, 2, 298):
        bars = _bars()
        bars[index] = _scale(index, 1.38)
        for reverse, expected in [(False, index + 2), (True, 301 - index)]:
            places = _locations(_series(bars, reverse=reverse), "jumps")
            assert [place[0] for place in places] == [expected], (index, reverse)
    for index in (0, 299):
        bars = _bars()
        bars[index] = _scale(index, 1.38)
        assert _kinds(_series(bars)) == [], index


def test_split_ratios() -> None:
    (
        "a whole ratio is a split where the price keeps to it, one way or the other, "
        "and three wrong bars are two"
    )
    def rescaled(factor: float, stop: int = 300) -> Report:
        bars = _bars()
        bars[100:stop] = [_scale(index, factor) for index in range(100, stop)]
        return _series(bars)

    assert _locations(rescaled(0.25), "splits") == [[102, 1, -75, "4:1"]]
    assert _locations(rescaled(20), "splits") == [[102, 1, 1900, "1:20"]]
    assert _locations(rescaled(10, 103), "splits") == [
        [102, 1, 900, "1:10"], [105, 1, -90, "10:1"]
    ]
    for factor in (21, 30, 37, 50, 100, 1000):
        assert _locations(rescaled(factor), "splits") == [
            [102, 1, (factor - 1) * 100, f"1:{factor}"]
        ]
        assert _locations(rescaled(1 / factor), "splits")[0][3] == f"{factor}:1"
    for factor in (0.7, 0.53, 0.47, 1.5):
        assert _kinds(rescaled(factor)) == [], factor


def _without_lines(item: Finding) -> list[dict[str, Any]]:
    return [
        {key: value for key, value in place.items() if key != "line"}
        for place in item["places"]
    ]


def test_reversed_moves() -> None:
    """the same is told of a file with the newest bar first"""
    bars = _bars(200)
    bars.extend(_scale(index, 0.5) for index in range(200, 300))
    bars[40] = _scale(40, 1.38)
    bars[100:112] = [_flat() for _ in range(12)]
    forward = _series(bars)
    reverse = _series(bars, reverse=True)
    kinds = ["jumps", "splits", "still"]
    assert _kinds(forward) == [*kinds, "zero_volume"]
    assert _kinds(reverse) == ["times_back", *kinds, "zero_volume"]
    for kind in kinds:
        assert _without_lines(_finding(reverse, kind)) == _without_lines(_finding(forward, kind))
    assert [_finding(reverse, kind)["places"][0]["line"] for kind in kinds] == [261, 101, 201]


def test_spread_around_zero() -> None:
    """prices around zero and below it say nothing about how far one goes"""
    bars = _bars()
    for bar in bars:
        for key in ("open", "high", "low", "close"):
            bar[key] = round(bar[key] - 100.5, 1)
    assert _kinds(_check(_minutes(300), ALWAYS, bars=bars)) == []


def test_crossing_zero() -> None:
    """neither does the way through zero, down or up, first to last or last to first"""
    for direction in (-1, 1):
        bars = []
        for index in range(600):
            opening = direction * (index - 300)
            closing = opening + direction
            bars.append(Bar(
                open=opening / 100, high=(max(opening, closing) + 2) / 100,
                low=(min(opening, closing) - 2) / 100, close=closing / 100, volume=1,
            ))
        assert _kinds(_series(bars)) == []
        assert _kinds(_series(bars, reverse=True)) == ["times_back"]


def test_steps_near_zero() -> None:
    """near zero a step like all others is a large part of the price, and no jump"""
    bars = []
    for index in range(700):
        price = max(15, 500 - math.floor(index * 1.1)) / 100
        low = price - (0.1 if index % 8 < 5 else 0.002)
        bars.append(Bar(open=price, high=price, low=low, close=price, volume=1))
    assert _kinds(_series(bars)) == []


def test_small_relative_moves() -> None:
    """a price that has only fallen by half is still held against its own small moves"""
    bars = []
    for index in range(480):
        price = (200 - index / 5) * (1.13 if index == 460 else 1)
        bars.append(Bar(open=price, high=price * 1.01, low=price * 0.995, close=price, volume=1))
    assert _locations(_series(bars), "jumps") == [[462, 1, 13.9]]


def test_zero_prices() -> None:
    """is told as what it is, in any bar of the file and to its last one"""
    bars = _bars()
    for index in (40, 41, 42, *range(290, 300)):
        bars[index] = _flat(0)
    bars[100]["low"] = 0
    forward = _series(bars)
    assert _kinds(forward) == ["zero_price", "zero_volume"]
    _expect(
        _finding(forward, "zero_price"), grade="wrong", count=14, of=300,
        text="14 of 300 bars have a price of zero. A run would take it for a real price.",
    )
    assert _locations(forward, "zero_price") == [[42, 3], [102, 1], [292, 10]]
    reverse = _series(bars, reverse=True)
    assert _kinds(reverse) == ["times_back", "zero_price", "zero_volume"]
    assert _locations(reverse, "zero_price") == [[2, 10], [201, 1], [259, 3]]

    bars = _bars()
    bars[7]["low"] = 0
    assert [item["text"] for item in _series(bars)["findings"]] == [
        "1 of 300 bars has a price of zero. A run would take it for a real price."
    ]
    for bar in bars:
        bar["low"] = 0
    assert [(item["kind"], item["count"]) for item in _series(bars)["findings"]] == [
        ("zero_price", 300)
    ]
    bars = _bars()
    bars[7]["close"] = 0
    assert _kinds(_series(bars)) == ["impossible_bar", "zero_price"]


def test_zero_does_not_break_price_history() -> None:
    """touches nothing else: the price goes on from the bar before it to the bar behind it"""
    times = [stamp + index // 50 * HOUR for index, stamp in enumerate(_minutes(600))]
    bars = _bars(400)
    bars.extend(_scale(index, 0.25) for index in range(400, 600))
    for index in (100, 122):
        bars[index] = _scale(index, 1.38)
    bars[200:230] = [_flat() for _ in range(30)]
    absent = {120, 125, 170, 205, 206, 270, 399}
    for index in absent:
        bars[index] = _flat(0)
    kept = [index for index in range(600) if index not in absent]
    for direction in (1, -1):
        included = _check(times[::direction], ALWAYS, bars=bars[::direction])
        omitted = _check(
            [times[index] for index in kept[::direction]], ALWAYS,
            bars=[bars[index] for index in kept[::direction]],
        )
        for kind in ("jumps", "splits", "still", "off_step"):
            left, right = _finding(included, kind), _finding(omitted, kind)
            for field in ("kind", "grade", "count", "values", "more_places"):
                assert left[field] == right[field], (direction, kind, field)
            assert _without_lines(left) == _without_lines(right)
        assert _finding(included, "zero_price")["count"] == 7
        assert _finding(included, "jumps")["count"] == 2
        assert _finding(included, "off_step")["of"] == 4 * 593
        assert _finding(included, "still")["values"]["longest"] == 28


def test_negative_price_at_end() -> None:
    (
        "is a price like any other in a file that goes below it, "
        "though only the last bar shows that"
    )
    bars = _bars()
    bars[40:45] = [_flat(0) for _ in range(5)]
    last = bars.copy()
    last[299] = {**_bar(299), "low": -40, "close": -38}
    result = _series(last)
    assert _locations(result, "jumps") == [[42, 5, -100]]
    assert _kinds(result) == ["jumps", "zero_volume"]
    bars[200] = _flat(-999)
    assert _locations(_series(bars), "jumps") == [[42, 5, -100], [202, 1, -1091.1]]
    assert _locations(_series(bars, reverse=True), "jumps") == [
        [261, 5, -100], [101, 1, -1091.1]
    ]


def test_many_zero_prices() -> None:
    (
        "is told there where most of the file has it, too, and beside other jumps: "
        "the first twenty places of the file"
    )
    thin = _bars()
    for index in range(300):
        if index % 3:
            thin[index] = _flat(-999 if index == 1 else 0)
    mixed = _bars(1200)
    for index in range(20, 1200, 40):
        mixed[index] = _scale(index, 1.38)
    for index in range(40, 1200, 40):
        mixed[index] = _flat(-999 if index == 40 else 0)
    for bars, count, more, lines in [
        (thin, 198, 79, [(3, 60), (63, 6)]),
        (mixed, 59, 39, [(22, 402), (401, 21)]),
    ]:
        jumps = [_finding(_series(bars, reverse=flag), "jumps") for flag in (False, True)]
        assert [(item["count"], item["more_places"]) for item in jumps] == [(count, more)] * 2
        assert [
            (item["places"][0]["line"], item["places"][-1]["line"]) for item in jumps
        ] == lines


def test_negative_closes() -> None:
    (
        "is none of them where the price really goes below it: "
        "two bars that close there may be wrong, three are a market"
    )
    for positions, expected in [([50, 150], ["jumps"]), ([50, 150, 250], [])]:
        bars = _bars()
        for index in positions:
            bars[index] = {**_bar(0), "low": -40, "close": -38}
        assert _kinds(_series(bars)) == expected, positions


def test_ten_flat_bars() -> None:
    """is told from ten bars on, without volume or with always the same"""
    for volume in (0, None, 700):
        for count, expected in [(10, [[52, 10]]), (9, [])]:
            bars = _bars()
            bars[50:50 + count] = [_flat(volume=volume) for _ in range(count)]
            report = _check(_minutes(300), ALWAYS, bars=bars)
            assert _locations(report, "still") == expected, (count, volume)


def test_flat_bars_with_trades() -> None:
    """isn't told where trading goes on, at a daily limit for example"""
    bars = _bars()
    bars[50:250] = [_flat(volume=100 + index % 7) for index in range(200)]
    assert _kinds(_check(_minutes(300), ALWAYS, bars=bars)) == []


def test_frequent_flat_stretches() -> None:
    """is nothing special where nobody trades for minutes all the time, but a day of it is"""
    lengths = (3, 8, 12, 5, 15, 9)
    bars = []
    index = 0
    while len(bars) < 6000:
        trade = _bar(index)
        bars.append(trade)
        bars.extend(_flat(trade["close"]) for _ in range(lengths[index % len(lengths)]))
        index += 1
    assert _kinds(_check(_minutes(len(bars)), ALWAYS, bars=bars)) == ["zero_volume"]
    bars[3000:3000] = [_flat() for _ in range(1440)]
    still = _finding(_check(_minutes(len(bars)), ALWAYS, bars=bars), "still")
    assert still["count"] == 1
    assert still["values"]["longest"] >= 1440
    assert re.fullmatch(
        r"In 1 stretch the price doesn't move at all, 1,4[0-9]{2} bars at most\.", still["text"]
    )


def _adjusted(positions: Iterable[int]) -> Finding:
    bars = _bars(1200)
    for index in positions:
        bars[index] = _scale(index, 0.9871)
    return _finding(_check(_minutes(1200), ALWAYS, bars=bars), "off_step")


def test_wrong_step() -> None:
    """isn't the market's where prices lie beside it from the beginning to the end"""
    _expect(
        _adjusted(range(1200)), grade="wrong", count=4800, of=4800,
        places=[
            {"column": "open", "count": 1200}, {"column": "high"},
            {"column": "low"}, {"column": "close"},
        ],
    )


def test_partial_adjustments() -> None:
    (
        "is right where old prices are adjusted or a few are made between the steps: "
        "that is good to know"
    )
    _expect(_adjusted(range(900)), grade="note", count=3600, of=4800)
    _expect(_adjusted(range(300, 1200)), grade="note", count=3600)
    _expect(
        _adjusted(range(0, 1200, 10)), grade="note", count=480,
        text="480 of 4,800 prices are not a whole multiple of the market's smallest price step.",
    )


def test_single_precision() -> None:
    """is that of a source that keeps its prices in single precision and writes all their digits"""
    def single(price: float) -> float:
        return struct.unpack("f", struct.pack("f", price))[0]

    def found(convert: Callable[[float], float]) -> list[str]:
        prices = [convert((18_700 + index * 37 % 90) / 100) for index in range(61)]
        bars = [
            Bar(open=prices[index], high=convert(188), low=convert(186),
                close=prices[index + 1], volume=1)
            for index in range(60)
        ]
        return _kinds(_check(_minutes(60), {**ALWAYS, "mintick": 0.01}, bars=bars))

    assert str(single(187.15)) == "187.14999389648438"
    assert found(single) == []
    assert found(lambda price: single(price + 0.005)) == ["off_step"]
    assert found(lambda price: price + 0.005) == ["off_step"]


def test_last_digits() -> None:
    """isn't missed by the last digits of a number in a computer"""
    bars = [
        Bar(open=opening, high=max(high, close), low=low, close=close, volume=1)
        for opening, high, low, close in [
            (0.1 + 0.2, 0.30000000000000004, 0.1, 0.7),
            (1.1 * 3, 1.1 * 3, 0.3, 2.3),
            (0.7, 0.8, 0.6, 0.7),
        ]
    ]
    assert _kinds(_check(_minutes(3), ALWAYS, bars=bars)) == []
    prices = [(4_321_987 + index * 7919 % 1000) / 1e8 for index in range(61)]
    coin = [
        Bar(open=first, high=max(first, last), low=min(first, last), close=last, volume=1)
        for first, last in pairwise(prices)
    ]
    facts = {**ALWAYS, "mintick": 1e-8}
    assert _kinds(_check(_minutes(60), facts, bars=coin)) == []
    coin[0]["open"] += 4e-9
    _expect(
        _finding(_check(_minutes(60), facts, bars=coin), "off_step"), count=1,
        text="1 of 240 prices is not a whole multiple of the market's smallest price step.",
    )


def test_backwards_gap() -> None:
    """a file that runs backwards is read from its end: the line behind a gap is the older bar's"""
    times = _omit(HOURLY[:14], "2025-03-04T11:30:00-05:00")
    report = _check(times[::-1], NEW_YORK)
    assert _kinds(report) == ["times_back", "missing_bars"]
    _expect(
        _finding(report, "times_back"), count=12, of=13,
        places=[_place(3, "2025-03-04T19:30:00Z", "2025-03-03T14:30:00Z", 12)],
    )
    assert _finding(report, "missing_bars")["places"] == [_place(6, "2025-03-04T16:30:00Z")]
    assert report["not_checked"] == []


def test_disordered_hours() -> None:
    """in a broken order nothing is said about missing bars, but about the hours"""
    times = [*HOURLY[7:14], *HOURLY[:7], _ms("2025-03-04T19:30:00-05:00")]
    report = _check(times, NEW_YORK)
    assert _kinds(report) == ["times_back", "outside_hours"]
    assert [(item["kinds"], item["needs"]) for item in report["not_checked"]] == [
        (["bar_size_changes", "missing_bars", "empty_days", "jumps", "splits", "volume_unit",
          "still"],
         ["readable_file"])
    ]


def test_doubled_times() -> None:
    """each bar twice side by side is one double each"""
    times = [stamp for stamp in HOURLY[:14] for _ in range(2)]
    doubles = _finding(_check(times, NEW_YORK), "doubles")
    _expect(doubles, count=14, of=28, values={"same": 0, "different": 14})
    assert doubles["places"][0] == _place(3, "2025-03-03T14:30:00Z")


def test_duplicate_identity() -> None:
    (
        "the same bar once more is told from another one by any of its values, "
        "an unknown volume as well"
    )
    row = {"time": HOURLY[0], "open": 1, "high": 3, "low": 0, "close": 2, "volume": 5}
    for changes, same in [
        ({}, 1), ({"open": 1.5}, 0), ({"high": 3.5}, 0), ({"low": -0.0}, 1),
        ({"close": 2.5}, 0), ({"volume": 6}, 0), ({"volume": None}, 0),
    ]:
        check = PriceCheck()
        check.row({"line": 2, **row})
        check.row({"line": 3, **row, **changes})
        values = _finding(check.end(), "doubles")["values"]
        assert values == {"same": same, "different": 1 - same}, changes


def _faults(*faults: dict[str, Any]) -> Report:
    check = PriceCheck(facts=NEW_YORK)
    for fault in faults:
        check.fault({"kind": "number", "line": 2, "column": "close", **fault})
    return check.end()


def test_consecutive_faults() -> None:
    """lines that follow each other are one place, each column by itself"""
    result = _faults(
        {"line": 5}, {"line": 5, "column": "open"}, {"line": 6},
        {"line": 7}, {"line": 9}, {"line": 6, "column": "open"},
    )
    item = _finding(result, "number")
    _expect(item, count=6, of=None, more_places=0)
    assert item["places"] == [
        {"line": 5, "from": None, "to": None, "count": 3, "column": "close"},
        {"line": 5, "from": None, "to": None, "count": 2, "column": "open"},
        {"line": 9, "from": None, "to": None, "count": 1, "column": "close"},
    ]


def test_engine_message() -> None:
    (
        "the engine's words stand on the finding at which it stops, "
        "and nowhere where they aren't known"
    )
    report = _faults(
        {"kind": "time_form", "line": 3, "column": "time", "engine": "line 3: not a number"},
        {"line": 4, "engine": "line 4: not a number"},
    )
    assert _kinds(report) == ["number", "time_form"]
    assert "engine" not in report["findings"][0]
    assert report["findings"][1]["engine"] == "line 3: not a number"
    unknown = _faults(
        {"line": 3}, {"kind": "time_form", "line": 4, "engine": "line 4: not a number"}
    )
    assert all("engine" not in item for item in unknown["findings"])


def test_reader_stops() -> None:
    (
        "stops the file, also where the engine would read it by itself: "
        "it gets no file but by the reader"
    )
    for kind in ("quote", "time_range", "number"):
        _expect(
            _faults({"kind": kind, "engine": None}),
            verdict="stop", findings=[{"kind": kind, "grade": "stop"}],
        )


def test_questions() -> None:
    (
        "a question of the file is told by the argument that settles it, "
        "and is all that the report says of it"
    )
    volume = {"ask": "column", "role": "volume", "columns": ["6", "8"]}
    for values, text in [
        (
            {"ask": "clock"},
            "The times don't say which clock they follow: the market's own, UTC or another one "
            "(clock).",
        ),
        (
            {"ask": "day_first"},
            "The dates don't show whether the day or the month comes first (day_first).",
        ),
        (
            {"ask": "decimal"},
            "The comma in the numbers can mean thousands or decimals (decimal).",
        ),
        (volume, "More than one column could be the volume: number 6, number 8 (columns)."),
        (
            {"ask": "columns"},
            "The columns have no names that are known, and their order alone doesn't tell "
            "what they hold (columns).",
        ),
    ]:
        report = _faults({"kind": "question", "column": None, "values": values})
        _expect(
            report, verdict="stop",
            summary="The file leaves a question open. It can be read once that is answered.",
            findings=[{"kind": "question", "grade": "stop", "values": values, "text": text}],
        )
    pair = _faults({}, {"kind": "question", "line": 3, "values": {"ask": "clock"}})
    assert pair["summary"] == (
        "No bar could be read. The file can't be run as it is: 2 things have to be repaired first."
    )
    check = PriceCheck(facts=NEW_YORK)
    check.row({"line": 2, "time": 0, **_bar(0)})
    check.fault({"kind": "question", "line": 3, "column": None, "values": volume})
    result = check.end()
    assert _kinds(result) == ["question"]
    assert [(item["needs"], item["text"]) for item in result["not_checked"]] == [
        (
            ["readable_file"],
            "The bars themselves: the file isn't read any further than its question.",
        )
    ]


def test_reader_notes() -> None:
    """what it tells beside the rows stops nothing"""
    check = PriceCheck(facts=ALWAYS)
    for index in range(5):
        check.row({"line": 2 + 2 * index, "time": index * MINUTE, **_bar(index)})
    for line in (3, 5, 6):
        check.fault({"kind": "lines_skipped", "line": line, "column": None})
    check.fault({"kind": "closings_moved", "line": None, "column": None, "values": {"bar": "1"}})
    report = check.end()
    assert report["verdict"] == "clean"
    _expect(
        _finding(report, "lines_skipped"), grade="note", count=3,
        places=[{"line": 3, "count": 1}, {"line": 5, "count": 2}],
        text="3 lines give no bar, because there is no price in them.",
    )
    _expect(
        _finding(report, "closings_moved"), grade="note", count=5, of=5,
        places=[_place(2, "1970-01-01T00:00:00Z", "1970-01-01T00:04:00Z", 5)],
        text=(
            "The times were said to be those at which the bars end: "
            "each bar was moved to its opening, 1 minute earlier."
        ),
    )


ORDER_ERROR = "timestamp must be strictly increasing"
VOLUME_ERROR = "volume must be non-negative finite or NaN (unavailable)"


def _read_five(
    faults: dict[int, list[str]], changes: dict[int, dict[str, float]] | None = None
) -> Report:
    check = PriceCheck()
    for index in range(5):
        line = index + 2
        row = {"line": line, "time": (index + 1) * MINUTE, **_bar(index)}
        if changes and index in changes:
            row.update(changes[index])
        if index not in faults:
            check.row(row)
            continue
        for kind in faults[index]:
            column = "open" if kind == "number" else "time"
            check.fault({"kind": kind, "line": line, "column": column, "engine": None})
        check.read(row)
    return check.end()


def _stops(report: Report) -> list[tuple[str, str]]:
    return [
        (item["kind"], item["engine"]) for item in report["findings"] if "engine" in item
    ]


def test_engine_counts_lines() -> None:
    """such lines count, once each"""
    negative = {4: {"volume": -1}}
    expected = [("volume_negative", f"bar[4].{VOLUME_ERROR}")]
    assert _stops(_read_five({}, negative)) == expected
    assert _stops(_read_five({1: ["number", "number"], 3: ["number"]}, negative)) == expected
    report = _read_five({1: ["number"], 3: ["time_range"]}, {3: {"time": 4 * MINUTE}})
    assert _stops(report) == []


def test_engine_invalid_numbers() -> None:
    """a number that no bar can have"""
    for values, words in [
        ({"close": math.nan}, "close must be finite"),
        ({"open": math.inf, "close": math.nan}, "open must be finite"),
        ({"volume": math.inf}, VOLUME_ERROR),
        ({"low": 200, "high": 300}, "low must not exceed open or close"),
        ({"high": 1}, "high must not be below open or close"),
    ]:
        report = _read_five({1: ["number"]}, {1: values})
        assert _stops(report) == [("number", f"bar[1].{words}")]
    report = _read_five({1: ["number", "time_range"]}, {1: {"close": math.nan, "time": -1}})
    assert _stops(report) == [("number", "bar[1].close must be finite")]


def test_engine_order() -> None:
    """a time that breaks the order, on its own line or on the next"""
    for kind, stamp, position in [
        ("time_range", -MINUTE, 1), ("time_range", TIME_2100, 2), ("number", 3 * MINUTE, 2)
    ]:
        report = _read_five({1: [kind]}, {1: {"time": stamp}})
        assert _stops(report) == [(kind, f"bar[{position}].{ORDER_ERROR}")]
    assert _stops(_read_five({4: ["time_range"]}, {4: {"time": TIME_2100}})) == []


def test_engine_selects_fault() -> None:
    """of several faults on a line the one that its words speak of, and none of a line before"""
    late = _read_five({2: ["number", "time_range"]}, {2: {"time": MINUTE}})
    assert _stops(late) == [("time_range", f"bar[2].{ORDER_ERROR}")]
    invalid = _read_five({2: ["time_range", "number"]}, {2: {"close": math.nan}})
    assert _stops(invalid) == [("number", "bar[2].close must be finite")]
    check = PriceCheck()
    check.row({"line": 2, "time": 5 * MINUTE, **_bar(0)})
    check.fault({"kind": "time_form", "line": 3, "column": "time", "engine": None})
    check.fault({"kind": "time_range", "line": 4, "column": "time", "engine": None})
    check.read({"line": 4, "time": MINUTE, **_bar(1)})
    assert _stops(check.end()) == [("time_range", f"bar[1].{ORDER_ERROR}")]


def test_engine_calendar() -> None:
    (
        "a first or a last time beyond its calendar, "
        "which its programs say each in words of their own"
    )
    for index, stamp in [(4, 1e18), (0, -1e15)]:
        report = _read_five({index: ["time_range"]}, {index: {"time": stamp}})
        assert _kinds(report) == ["time_range"]
        assert report["findings"][0]["grade"] == "stop"
        assert "engine" not in report["findings"][0]


def test_invalid_rows_without_reader() -> None:
    """a time or a price that no bar can have is a fault, whoever gives it"""
    check = PriceCheck()
    for index, stamp in enumerate((-1, TIME_2100, math.nan)):
        check.row({"line": index + 2, "time": stamp, **_bar(index)})
    check.row({"line": 5, "time": 0, **_bar(3), "high": math.inf})
    check.row({"line": 6, "time": MINUTE, **_bar(4), "volume": math.inf})
    result = check.end()
    _expect(_finding(result, "time_range"), grade="stop", count=3, engine=f"bar[2].{ORDER_ERROR}")
    _expect(
        _finding(result, "number"), count=2,
        places=[{"line": 5, "column": "high"}, {"line": 6, "column": "volume"}],
    )


def test_no_readable_rows() -> None:
    """without a single bar the rest isn't checked, whatever else is missing"""
    _expect(
        _faults({}),
        data={"rows": 0, "bar": None, "first": None, "last": None, "volume": False},
        not_checked=[{"needs": ["readable_file"]}],
    )


def test_invalid_facts() -> None:
    """that can't be read are asked for"""
    for facts, needs, words in [
        (
            {**NEW_YORK, "timezone": "Mars/Olympus"}, ["timezone"],
            "a time zone (timezone) that is known wasn't given.",
        ),
        (
            {**NEW_YORK, "session": "9:30-16:00"}, ["session"],
            "trading hours (session) that can be read weren't given.",
        ),
        (
            {"timezone": "", "session": "0930-1200:23456,1300-1600:23456"},
            ["timezone", "session"],
            "the time zone (timezone) and trading hours (session) that can be read weren't given.",
        ),
    ]:
        missing = _check(HOURLY[:7], facts)["not_checked"][0]
        assert missing["needs"] == needs
        prefix = "Which bars should be there, and whether the clock is right: "
        assert missing["text"] == prefix + words


def test_reported_facts() -> None:
    """stand in the report as they were given, the days off by their number"""
    times = HOURLY[:7]
    facts = {**NEW_YORK, "mintick": 0.05, "session_holidays": [20250101, 20250120]}
    assert _check(times, facts)["facts"] == {**NEW_YORK, "mintick": 0.05, "session_holidays": 2}
    omitted = PriceCheck()
    for index, stamp in enumerate(times):
        omitted.row({"line": index + 2, "time": stamp, **_bar(index)})
    for report in (_check(times, None), omitted.end(), _check(times, {})):
        assert report["facts"] == {
            "timezone": None, "session": None, "mintick": None, "session_holidays": None
        }
    assert _check(times, {"mintick": 0})["facts"]["mintick"] is None


def _sentences(count: int) -> dict[str, str]:
    check = PriceCheck()
    invalid = Bar(open=5, high=4, low=3, close=5, volume=-1)
    for index in range(count):
        for kind in (
            "number", "time_form", "time_mixed", "time_rounded", "time_day_number",
            "time_zone_letters", "time_skipped", "time_range", "lines_skipped",
        ):
            check.fault({"kind": kind, "line": 100 + 2 * index, "column": None})
        check.row({"line": index + 2, "time": (10 - index) * DAY, **invalid})
    check.row({"line": 50, "time": 10 * DAY, **invalid})
    return {item["kind"]: item["text"] for item in check.end()["findings"]}


def test_singular_and_plural() -> None:
    """say one as one and many as many"""
    _expect(
        _sentences(1),
        number="1 cell that should hold a number doesn't.",
        time_form="1 time can't be read.",
        time_mixed="1 time is written in another form than the first one.",
        time_rounded=(
            "1 time was rounded by a spreadsheet, so the real one is lost. "
            "Take the file as it was downloaded."
        ),
        time_day_number=(
            "1 time is a spreadsheet's day number, like 45292.5. Write it as a date and a time."
        ),
        time_zone_letters=(
            "1 time names its zone by letters that mean more than one zone. "
            "Write UTC, or an offset from it."
        ),
        time_skipped=(
            "1 time doesn't exist on the clock that was given, because it skips an hour there: "
            "the file most likely follows another clock."
        ),
        time_range="1 time lies before 1970 or behind 2099.",
        lines_skipped="1 line gives no bar, because there is no price in it.",
        doubles="1 bar has a time that was there before: it is the same bar once more.",
    )
    _expect(
        _sentences(3),
        number="3 cells that should hold a number don't.",
        time_form="3 times can't be read.",
        time_mixed="3 times are written in another form than the first one.",
        time_rounded=(
            "3 times were rounded by a spreadsheet, so the real ones are lost. "
            "Take the file as it was downloaded."
        ),
        time_day_number=(
            "3 times are a spreadsheet's day numbers, like 45292.5. "
            "Write them as a date and a time."
        ),
        time_zone_letters=(
            "3 times name their zone by letters that mean more than one zone. "
            "Write UTC, or an offset from it."
        ),
        time_skipped=(
            "3 times don't exist on the clock that was given, because it skips an hour there: "
            "the file most likely follows another clock."
        ),
        time_range="3 times lie before 1970 or behind 2099.",
        times_back="2 bars stand behind a bar that is later than they are.",
        impossible_bar="4 bars can't be: their high or low doesn't hold their open and close.",
        volume_negative="4 bars have a volume below zero.",
    )


def test_thousands() -> None:
    """write thousands with a comma"""
    report = _check([index * MINUTE for index in range(1234)], ALWAYS)
    assert report["summary"] == (
        "1,234 bars of 1 minute, from 1 January 1970 00:00 to 1 January 1970 20:33 UTC. "
        "Nothing was found."
    )


@pytest.fixture(scope="module")
def examples() -> dict[str, Report]:
    return {
        case.name: json.loads((case / "report.json").read_bytes())
        for case in sorted(CASES.iterdir())
    }


SHARED_KINDS = (
    "not_text", "packed", "separator", "columns", "question", "empty", "quote", "line_too_long",
    "number", "time_form", "time_mixed", "time_rounded", "time_day_number", "time_zone_letters",
    "time_skipped", "time_range", "doubles", "times_back", "impossible_bar", "volume_negative",
    "dates_only", "days_moved", "day_unclear", "last_bar", "closings_moved", "lines_skipped",
    "decimal_point", "cut_short",
    "bar_size_unclear", "bar_size_changes", "missing_bars", "empty_days", "long_gaps",
    "outside_hours", "odd_hour", "closing_times", "other_time_zone", "no_summer_time",
    "zero_price", "jumps", "splits", "volume_unit", "still", "off_step", "no_volume", "zero_volume",
)


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _count(value: Any, minimum: int = 0) -> bool:
    return _number(value) and value >= minimum and int(value) == value


def _instant(value: Any) -> bool:
    pattern = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{3})?Z"
    return value is None or (isinstance(value, str) and re.fullmatch(pattern, value) is not None)


def _names(value: Any, allowed: tuple[str, ...]) -> bool:
    return (
        isinstance(value, list) and bool(value)
        and all(name in allowed for name in value) and len(value) == len(set(value))
    )


def _sentence(value: Any) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 400


def _valid_values(values: Any, kind: str) -> bool:
    if not isinstance(values, dict):
        return False
    reasons = {"missing_bars": "no_trade", "empty_days": "no_trade", "jumps": "proven"}
    for name, value in values.items():
        if name == "reason":
            if kind not in reasons or value != reasons[kind]:
                return False
        elif name == "either_way":
            clocks = ("closing_times", "other_time_zone", "no_summer_time")
            if kind not in clocks or value is not True:
                return False
        elif not _number(value):
            items = value if isinstance(value, list) else [value]
            if len(items) > 20 or any(
                not isinstance(part, str) or len(part) > 80 for part in items
            ):
                return False
    return True


def _schema_faults(report: Any) -> list[str]:
    """Validate a shared price-check/1 example independently of the producer's types."""
    errors: list[str] = []

    def record(path: str, value: Any, required: str, optional: str = "") -> bool:
        if not isinstance(value, dict):
            errors.append(f"{path}: expected an object")
            return False
        keys = set(required.split())
        for name in sorted(value.keys() - keys - set(optional.split())):
            errors.append(f"{path}: has {name}, which it doesn't know")
        missing = keys - value.keys()
        if missing:
            errors.append(f"{path}: missing {sorted(missing)}")
        return not missing

    def require(path: str, valid: bool) -> None:
        if not valid:
            errors.append(f"{path}: invalid value")

    def array(path: str, value: Any) -> list[Any]:
        if isinstance(value, list):
            return value
        errors.append(f"{path}: expected an array")
        return []

    if not record("$", report, "report verdict summary data facts findings not_checked"):
        return errors
    require("report", report["report"] == "price-check/1")
    require("verdict", report["verdict"] in ("stop", "wrong", "look", "clean"))
    require("summary", _sentence(report["summary"]))
    data = report["data"]
    if record("data", data, "rows bar first last volume"):
        require("data.rows", _count(data["rows"]))
        bar = data["bar"]
        pattern = r"[1-9][0-9]{0,3}|[1-9][0-9]?S|(?:[2-9]|[1-9][0-9]{1,2})?[DWM]"
        valid_bar = isinstance(bar, str) and bool(re.fullmatch(pattern, bar))
        require("data.bar", bar is None or valid_bar)
        require("data.first", _instant(data["first"]))
        require("data.last", _instant(data["last"]))
        require("data.volume", isinstance(data["volume"], bool))
    facts = report["facts"]
    if record("facts", facts, "timezone session mintick session_holidays"):
        for key, length in [("timezone", 64), ("session", 200)]:
            value = facts[key]
            valid_text = isinstance(value, str) and len(value) <= length
            require(f"facts.{key}", value is None or valid_text)
        tick = facts["mintick"]
        require("facts.mintick", tick is None or (_number(tick) and tick > 0))
        holidays = facts["session_holidays"]
        require("facts.session_holidays", holidays is None or _count(holidays))
    for index, entry in enumerate(array("not_checked", report["not_checked"])):
        path = f"not_checked[{index}]"
        if record(path, entry, "kinds needs text"):
            needs = ("timezone", "session", "mintick", "bar", "readable_file")
            require(path + ".kinds", _names(entry["kinds"], SHARED_KINDS))
            require(path + ".needs", _names(entry["needs"], needs))
            require(path + ".text", _sentence(entry["text"]))
    for index, item in enumerate(array("findings", report["findings"])):
        path = f"findings[{index}]"
        fields = "kind grade count of places more_places values text"
        if not record(path, item, fields, "engine no_rule"):
            continue
        if "no_rule" in item:
            require(path + ".no_rule", item["no_rule"] is True)
        require(path + ".kind", item["kind"] in SHARED_KINDS)
        require(path + ".grade", item["grade"] in ("stop", "wrong", "look", "note"))
        require(path + ".count", _count(item["count"]))
        require(path + ".of", item["of"] is None or _count(item["of"]))
        require(path + ".more_places", _count(item["more_places"]))
        require(path + ".values", _valid_values(item["values"], item["kind"]))
        require(path + ".text", _sentence(item["text"]))
        if "engine" in item:
            message = item["engine"]
            require(path + ".engine", isinstance(message, str) and len(message) <= 300)
        places = array(path + ".places", item["places"])
        require(path + ".places", len(places) <= 20)
        for number, place in enumerate(places):
            where = f"{path}.places[{number}]"
            required = "line from to count"
            if item["kind"] == "volume_unit":
                required += " ratio measured"
            if not record(where, place, required, "column percent ratio no_rule"):
                continue
            if "no_rule" in place:
                require(where + ".no_rule", item["kind"] == "splits" and place["no_rule"] is True)
            if "measured" in place:
                require(where + ".measured", _count(place["measured"], 20))
            require(where + ".line", place["line"] is None or _count(place["line"], 1))
            require(where + ".from", _instant(place["from"]))
            require(where + ".to", _instant(place["to"]))
            require(where + ".count", _count(place["count"], 1))
            if "column" in place:
                names = ("timestamp", "time", "date", "open", "high", "low", "close", "volume")
                require(where + ".column", place["column"] in names)
            if "percent" in place:
                require(where + ".percent", _number(place["percent"]))
            if "ratio" in place:
                ratio = place["ratio"]
                valid = isinstance(ratio, str) and bool(
                    re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*", ratio)
                )
                require(where + ".ratio", valid)
    return errors


def test_report_schema(examples: dict[str, Report]) -> None:
    """has the form of the schema, and the schema's test finds what hasn't"""
    for name, sample in examples.items():
        assert _schema_faults(sample) == [], name
    report = examples["missing-bars"]
    assert _schema_faults({**report, "price": 1}) == ["$: has price, which it doesn't know"]
    item = report["findings"][0]
    for flag in (False, 1, "true", None):
        changed = {**report, "findings": [{**item, "no_rule": flag}]}
        assert _schema_faults(changed) == ["findings[0].no_rule: invalid value"]
    place = {**item["places"][0], "from": "yesterday"}
    assert len(_schema_faults({**report, "findings": [{**item, "places": [place]}]})) == 1

    def errors(kind: str, reason: str) -> list[str]:
        finding = {**item, "kind": kind, "values": {"reason": reason}}
        return _schema_faults({**report, "findings": [finding]})

    for kind in ("missing_bars", "empty_days"):
        assert errors(kind, "no_trade") == [], kind
    for kind in ("outside_hours", "jumps", "doubles"):
        assert len(errors(kind, "no_trade")) == 1, kind
    assert errors("jumps", "proven") == []
    for kind in ("missing_bars", "empty_days", "splits", "zero_price"):
        assert len(errors(kind, "proven")) == 1, kind
    assert len(errors("missing_bars", "holiday")) == 1
    assert len(errors("jumps", "news")) == 1


def test_report_kinds(examples: dict[str, Report]) -> None:
    (
        "names every kind that the schema knows once at least, "
        "and the schema knows those of the check, in their order"
    )
    seen = {kind for report in examples.values() for kind in _kinds(report)}
    assert sorted(seen) == sorted(SHARED_KINDS)
    assert list(KINDS) == list(SHARED_KINDS)


def test_report_values(examples: dict[str, Report]) -> None:
    """has no value that the list of kinds doesn't name, and each of them is in a report"""
    extra = PriceCheck(bar="D", asked={"from": START - 20 * DAY})
    for index in range(20):
        bar = _bar(index)
        bar["volume"] = 1 if index < 10 else 1000
        extra.row({"line": index + 2, "time": START + index * DAY, **bar})
    seen: dict[str, set[str]] = {}
    for report in (*examples.values(), extra.end()):
        for item in report["findings"]:
            seen.setdefault(item["kind"], set()).update(item["values"])
    assert seen.keys() == KINDS.keys()
    for kind, info in KINDS.items():
        expected = list(info["values"])
        if kind in ("missing_bars", "empty_days", "jumps"):
            expected.append("reason")
        assert sorted(seen[kind]) == sorted(expected), kind
    assert sorted(KINDS["cut_short"]["values"]) == ["bars", "side"]
    assert sorted(KINDS["volume_unit"]["values"]) == ["larger", "times"]


def test_report_prices(examples: dict[str, Report]) -> None:
    """holds no price of its file"""
    for name, report in examples.items():
        raw = (CASES / name / "file.csv").read_bytes().decode("utf-8", errors="replace")
        prices = {
            cell for line in raw.split("\n")[1:] for cell in line.split(",")[1:5]
            if re.fullmatch(r"[0-9]+\.[0-9]+", cell)
        }
        data = json.dumps({**report, "facts": None}, ensure_ascii=False, separators=(",", ":"))
        text = data + "\n" + report_text(report)
        for price in prices:
            assert price not in text, (name, price)


def test_report_text(examples: dict[str, Report]) -> None:
    """can be read as text: what was found, up to three places of each, and what wasn't checked"""
    assert report_text(examples["closing-times"]) == "\n".join([
        "28 bars of 120 minutes, from 3 February 2025 16:30 to 11 February 2025 21:00 UTC. "
        "The file can be run, but its results would most likely be false: 1 thing is wrong.",
        "wrong: The times look like those at which the bars end: one bar earlier 100 percent "
        "of the bars would lie inside the hours, now 75 percent do.",
        "  line 2: 3 February 2025 16:30 to 11 February 2025 21:00 UTC, 28 bars",
        "look: Inside the trading hours 6 of 27 bars aren't there. "
        "Either nobody traded or the file has a hole.",
        "  line 6: 4 February 2025 14:30 UTC, 1 bar",
        "  line 10: 5 February 2025 14:30 UTC, 1 bar",
        "  line 14: 6 February 2025 14:30 UTC, 1 bar, and 3 more places",
        "look: 7 of 28 bars open outside the trading hours.",
        "  line 5: 3 February 2025 21:00 UTC, 1 bar",
        "  line 9: 4 February 2025 21:00 UTC, 1 bar",
        "  line 13: 5 February 2025 21:00 UTC, 1 bar, and 4 more places",
        "If the file is right, the time zone or the trading hours that you gave are wrong: "
        "those of another market look the same.",
    ])
    assert report_text(examples["time-form"]).split("\n")[1:] == [
        "stop: 2 times can't be read.", "  line 8, time, and the next line"
    ]
    assert report_text(examples["dates-only-without-hours"]).split("\n")[-1] == (
        "not checked: Which bars should be there, and whether the clock is right: "
        "the trading hours (session) weren't given."
    )


def test_report_length(examples: dict[str, Report]) -> None:
    """is never longer than forty lines, and leaves out places before it leaves out a finding"""
    report = examples["closing-times"]
    for count in (5, 9, 12, 19, 31):
        findings = [
            {**report["findings"][2], "text": f"Finding {index}."}
            for index in range(1, count + 1)
        ]
        lines = report_text({**report, "findings": findings}).split("\n")
        assert len(lines) <= 40, count
        assert sum(line.startswith("look: Finding") for line in lines) == count


def test_without_line_numbers() -> None:
    """takes bars that don't come from a file, too: their places have no line"""
    check = PriceCheck(facts=ALWAYS)
    for hour in (0, 1, 2, 3, 6, 7):
        check.row({"line": None, "time": hour * HOUR, **_bar(hour)})
    report = check.end()
    missing = next(item for item in report["findings"] if item["kind"] == "missing_bars")
    assert missing["places"] == [
        {"line": None, "from": "1970-01-01T04:00:00Z", "to": "1970-01-01T05:00:00Z", "count": 2}
    ]
    assert report_text(report).split("\n")[2] == (
        "  1 January 1970 04:00 to 1 January 1970 05:00 UTC, 2 bars"
    )
