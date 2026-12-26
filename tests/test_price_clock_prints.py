"""A single price at the New York close can be a print on an otherwise correct clock."""

from datetime import datetime

import pytest

from pineforge_data.price_check import PriceCheck, Report

PRINT = (11, 11, 11, 11)
TRADED = (10, 12, 9, 11)
Prices = tuple[int, int, int, int]


def _check(stamps: list[str], minutes: int, closes: dict[int, Prices]) -> Report:
    check = PriceCheck(
        facts={"timezone": "America/New_York", "session": "0930-1600", "mintick": 1},
        bar=str(minutes),
    )
    for line, stamp in enumerate(stamps, 2):
        instant = datetime.fromisoformat(stamp)
        prices = closes[instant.day] if instant.hour == 21 else TRADED
        opening, high, low, closing = prices
        check.row({
            "line": line, "time": int(instant.timestamp()) * 1000,
            "open": opening, "high": high, "low": low, "close": closing, "volume": 3,
        })
    report = check.end()
    assert report["data"]["rows"] == len(stamps)
    assert report["data"]["first"] == stamps[0]
    assert report["data"]["last"] == stamps[-1]
    return report


def _assert_clock_and_gaps(report: Report, closing_times: bool, openings: list[str]) -> None:
    findings = report["findings"]
    kinds = [item["kind"] for item in findings if item["kind"] != "outside_hours"]
    if closing_times:
        assert kinds == ["closing_times", "missing_bars"]
        clock = findings[0]
        assert clock["kind"] == "closing_times"
        assert clock["count"] == clock["of"] == report["data"]["rows"]
        assert clock["values"]["either_way"] is True
        assert "no_rule" not in clock
    else:
        assert kinds == ["missing_bars"]
    missing = next(item for item in findings if item["kind"] == "missing_bars")
    assert missing["count"] == len(openings)
    assert [(place["from"], place["to"], place["count"]) for place in missing["places"]] == [
        (stamp, stamp, 1) for stamp in openings
    ]


@pytest.mark.parametrize(
    ("closes", "closing_times"),
    [
        pytest.param((PRINT, PRINT, PRINT, PRINT), False, id="all-prints"),
        pytest.param((TRADED, TRADED, TRADED, TRADED), True, id="all-close-labels"),
        pytest.param((PRINT, TRADED, PRINT, PRINT), False, id="more-prints"),
        pytest.param((TRADED, PRINT, TRADED, TRADED), True, id="more-close-labels"),
        pytest.param((PRINT, TRADED, PRINT, TRADED), False, id="equal-days"),
        pytest.param((TRADED, PRINT, PRINT), False, id="equal-breaks"),
    ],
)
def test_quarter_hours_at_the_close(closes: tuple[Prices, ...], closing_times: bool) -> None:
    by_day = dict(enumerate(closes, 6))
    stamps = [
        f"2025-01-{day:02}T{minute // 60:02}:{minute % 60:02}:00Z"
        for day in by_day for minute in range(14 * 60 + 45, 21 * 60 + 1, 15)
    ]
    report = _check(stamps, 15, by_day)
    openings = [f"2025-01-{day:02}T14:30:00Z" for day in by_day if day != 6]
    _assert_clock_and_gaps(report, closing_times, openings)


@pytest.mark.parametrize(("close", "closing_times"), [(PRINT, False), (TRADED, True)])
def test_whole_hours_after_a_short_first_half_hour(close: Prices, closing_times: bool) -> None:
    stamps = [
        f"2025-01-{day:02}T{hour}:00:00Z" for day in (6, 7, 8) for hour in range(15, 22)
    ]
    report = _check(stamps, 60, {6: close, 7: close, 8: close})
    _assert_clock_and_gaps(report, closing_times, ["2025-01-07T14:30:00Z", "2025-01-08T14:30:00Z"])


@pytest.mark.parametrize(
    ("close", "closing_times"),
    [
        pytest.param(PRINT, False, id="one-price"),
        pytest.param(TRADED, True, id="several-prices"),
        pytest.param((11, 12, 11, 11), True, id="only-high-differs"),
        pytest.param((11, 11, 9, 11), True, id="only-low-differs"),
    ],
)
def test_one_overnight_break_in_six_half_hours(close: Prices, closing_times: bool) -> None:
    stamps = [
        "2025-01-06T20:00:00Z", "2025-01-06T20:30:00Z", "2025-01-06T21:00:00Z",
        "2025-01-07T15:00:00Z", "2025-01-07T15:30:00Z", "2025-01-07T16:00:00Z",
    ]
    report = _check(stamps, 30, {6: close})
    _assert_clock_and_gaps(report, closing_times, ["2025-01-07T14:30:00Z"])
