"""Trading hours at clock changes and the openings behind a finding."""

from datetime import datetime

import pytest

from pineforge_data.price_check import Facts, PriceCheck, check_file


def _ms(utc: str) -> int:
    return int(datetime.fromisoformat(utc + "Z").timestamp() * 1000)


def _day(date: str) -> int:
    return _ms(date + "T00:00") // 86_400_000


@pytest.mark.parametrize("descending", [False, True])
@pytest.mark.parametrize("time, unfinished", [("11:00", True), ("12:30", False)])
def test_last_daily_close_uses_the_end_of_the_final_session(
    time: str, unfinished: bool, descending: bool,
) -> None:
    facts: Facts = {
        "timezone": "UTC", "session": "0900-1300",
        "session_corrections": [(20250108, "0900-1100,1200-1230")],
    }
    stamps = ["2025-01-06T13:00", "2025-01-07T13:00", "2025-01-08T" + time]
    if descending:
        stamps.reverse()
    data = "timestamp,open,high,low,close,volume\n" + "".join(
        f"{stamp}:00Z,11,14,9,12,2\n" for stamp in stamps
    )
    report = check_file(data, facts=facts, bar="D")
    assert report["data"]["last"] == "2025-01-08T09:00:00Z"
    assert any(item["kind"] == "last_bar" for item in report["findings"]) == unfinished


def _bars(facts: Facts, bar: str, *stamps: str) -> PriceCheck:
    check = PriceCheck(facts=facts, bar=bar)
    for line, stamp in enumerate(stamps, 2):
        check.row({
            "line": line, "time": _ms(stamp), "open": 8, "high": 10, "low": 7, "close": 9,
            "volume": 1,
        })
    return check


@pytest.mark.parametrize(
    ("middle", "before", "after", "missing"),
    [
        ("0230-0300", "05:30", "08:00", []),
        ("0230-0300", "05:00", "08:00", ["05:30"]),
        ("0200-0300", "05:30", "08:30", ["08:00"]),
    ],
)
def test_skipped_session_cannot_change_a_neighbouring_gap(
    middle: str, before: str, after: str, missing: list[str]
) -> None:
    """New York jumps from 01:59 to 03:00. Only 00:00-01:00 and 04:00-05:00 trade."""
    facts: Facts = {
        "timezone": "America/New_York", "session": f"0000-0100,{middle},0400-0500:1234567",
    }
    day = "2025-03-09T"
    check = _bars(facts, "30", day + before, day + after)
    report = check.end()
    assert list(check.where("missing_bars")["at"]) == [_ms(day + hour) for hour in missing]
    if not missing:
        assert report["findings"] == []
        return
    assert [item["kind"] for item in report["findings"]] == ["missing_bars"]
    gap = report["findings"][0]
    assert (gap["count"], gap["of"], gap["values"]) == (1, 3, {"longest": 1})
    opening = day + missing[0] + ":00Z"
    assert gap["places"] == [{"line": 3, "from": opening, "to": opening, "count": 1}]


def test_partial_sessions_remain_distinct_from_a_whole_day_without_bars() -> None:
    facts: Facts = {"timezone": "UTC", "session": "0900-1100,1300-1500"}
    check = _bars(facts, "60", "2025-01-06T09:00", "2025-01-08T14:00")
    report = check.end()
    empty = next(item for item in report["findings"] if item["kind"] == "empty_days")
    assert empty["count"] == 1
    assert empty["places"][0]["from"] == "2025-01-06T13:00:00Z"
    assert empty["places"][0]["to"] == "2025-01-08T10:00:00Z"
    assert list(check.where("missing_bars")["at"]) == [
        _ms("2025-01-06T10:00"), _ms("2025-01-08T13:00"),
    ]
    assert list(check.where("empty_days")["day"]) == [_day("2025-01-07")] * 4


def test_empty_day_does_not_include_traded_days_on_either_side() -> None:
    """Monday traded in the morning and Wednesday in the afternoon. Only Tuesday was empty."""
    facts: Facts = {"timezone": "UTC", "session": "0900-1000,1300-1400"}
    check = _bars(facts, "60", "2025-01-06T09:00", "2025-01-08T13:00")
    report = check.end()
    empty = next(item for item in report["findings"] if item["kind"] == "empty_days")
    assert (empty["count"], empty["of"]) == (1, 3)
    places = check.where("empty_days")
    tuesday = _day("2025-01-07")
    assert list(places["day"]) == [tuesday, tuesday]
    assert list(places["at"]) == [_ms("2025-01-07T09:00"), _ms("2025-01-07T13:00")]


def test_one_empty_day_by_opening_date_has_one_day_to_select() -> None:
    """Only Tuesday has no bars in either session starting on that date."""
    facts: Facts = {"timezone": "UTC", "session": "2200F-0200,0900-1000"}
    check = _bars(facts, "60", "2025-01-07T01:00", "2025-01-08T09:00")
    report = check.end()
    assert [(item["kind"], item["count"]) for item in report["findings"]] == [("empty_days", 1)]
    places = check.where("empty_days")
    assert list(places["at"]) == [
        _ms("2025-01-07T09:00"), _ms("2025-01-07T22:00"), _ms("2025-01-07T23:00"),
        _ms("2025-01-08T00:00"), _ms("2025-01-08T01:00"),
    ]
    assert list(places["day"]) == [_day("2025-01-07")] * 5


@pytest.mark.parametrize(
    ("facts", "bar", "before", "after", "opening", "trading_day"),
    [
        (
            {"timezone": "America/Chicago", "session": "1700-1600"}, "W",
            "2025-01-05T23:00", "2025-01-19T23:00", "2025-01-12T23:00", "2025-01-13",
        ),
        (
            {"timezone": "UTC", "session": "2200-0200:1234567"}, "M",
            "2025-01-31T22:00", "2025-03-31T22:00", "2025-02-28T22:00", "2025-03-01",
        ),
    ],
)
def test_missing_week_or_month_opens_on_the_evening_before_its_trading_day(
    facts: Facts, bar: str, before: str, after: str, opening: str, trading_day: str
) -> None:
    check = _bars(facts, bar, before, after)
    report = check.end()
    assert [(item["kind"], item["count"]) for item in report["findings"]] == [("missing_bars", 1)]
    gap = check.where("missing_bars")
    assert list(gap["at"]) == [_ms(opening)]
    assert list(gap["day"]) == [_day(trading_day)]


@pytest.mark.parametrize(
    ("date", "first", "last", "close", "stray", "missing"),
    [
        ("2025-03-09", "06:00", "07:30", "08:00", "08:01", ["06:30", "07:00"]),
        (
            "2025-11-02", "05:00", "08:30", "09:00", "09:01",
            ["05:30", "06:00", "06:30", "07:00", "07:30", "08:00"],
        ),
    ],
)
def test_thin_night_keeps_the_closing_print_but_not_the_next_minute(
    date: str, first: str, last: str, close: str, stray: str, missing: list[str]
) -> None:
    """01:00 to 03:30 on the local clock crosses the skipped or repeated hour."""
    facts: Facts = {"timezone": "America/New_York", "session": "2200-0400:1234567"}
    stamps = [date + "T" + hour for hour in (first, last, close, stray)]
    check = _bars(facts, "30", *stamps)
    report = check.end()
    assert [(item["kind"], item["count"]) for item in report["findings"]] == [
        ("missing_bars", len(missing)), ("outside_hours", 2),
    ]
    gap = check.where("missing_bars")
    assert list(gap["at"]) == [_ms(date + "T" + hour) for hour in missing]
    assert list(gap["day"]) == [_day(date)] * len(missing)
    outside = check.where("outside_hours")
    assert outside["kept"] == 1
    assert list(outside["at"]) == [_ms(date + "T" + stray)]


def test_utc_midnight_does_not_change_the_day_of_one_after_hours_minute() -> None:
    """After the Monday close, 18:59, 19:00 and 19:01 are all Monday in New York."""
    facts: Facts = {"timezone": "America/New_York", "session": "0930-1600"}
    evening = ["2025-01-06T23:59", "2025-01-07T00:00", "2025-01-07T00:01"]
    check = _bars(facts, "1", "2025-01-06T21:00", *evening)
    report = check.end()
    assert [(item["kind"], item["count"]) for item in report["findings"]] == [("outside_hours", 4)]
    outside = check.where("outside_hours")
    assert outside["kept"] == 1
    assert list(outside["at"]) == [_ms(stamp) for stamp in evening]
    assert list(outside["day"]) == [_day("2025-01-06")] * 3


def test_the_market_opening_moves_with_its_clock_even_from_midnight_utc() -> None:
    facts: Facts = {"timezone": "America/Chicago", "session": "1800-1700"}
    data = "date,open,high,low,close\n2025-03-06,8,9,7,8\n2025-03-07,8,9,6,7\n"
    report = check_file(data, facts=facts, bar="D", asked={"to": _ms("2025-03-27T00:00")})
    short = next(item for item in report["findings"] if item["kind"] == "cut_short")
    assert short["count"] == 14
    assert short["places"] == [{
        "line": None, "from": "2025-03-09T23:00:00Z", "to": "2025-03-26T23:00:00Z", "count": 14,
    }]
    check = _bars(facts, "D", "2025-03-07T00:00", "2025-03-10T23:00")
    check.end()
    assert list(check.where("empty_days")["at"]) == [_ms("2025-03-09T23:00")]


def test_corrected_short_day_keeps_its_bars_and_its_closing_print() -> None:
    facts: Facts = {
        "timezone": "UTC", "session": "0900-1600", "session_holidays": [20250107],
        "session_corrections": [(20250107, "0900-1100")],
    }
    check = _bars(facts, "60", "2025-01-07T09:00", "2025-01-07T10:00",
                  "2025-01-07T11:00", "2025-01-08T09:00")
    report = check.end()
    assert [item["kind"] for item in report["findings"]] == ["outside_hours"]
    assert report["findings"][0]["count"] == 1
    assert check.where("outside_hours")["kept"] == 1
    assert not check.where("outside_hours")["at"]


def test_openings_use_the_same_facts_as_the_most_recent_report() -> None:
    check = _bars({}, "60", "2025-01-06T09:00", "2025-01-06T11:00")
    facts: Facts = {"timezone": "UTC", "session": "0900-1200"}
    assert check.end(facts)["findings"][0]["kind"] == "missing_bars"
    assert list(check.where("missing_bars")["at"]) == [_ms("2025-01-06T10:00")]
    assert not check.where("missing_bars", None)["at"]
    check.end()
    assert not check.where("missing_bars")["at"]
