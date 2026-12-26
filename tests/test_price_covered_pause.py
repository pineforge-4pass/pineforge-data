"""A clock bar can contain trading on both sides of a pause."""

from datetime import UTC, datetime

import pytest

from pineforge_data.price_check import PriceCheck

HOUR = 3_600_000
DAY = 24 * HOUR


def _midnight(date: str) -> int:
    return int(datetime.fromisoformat(date + "T00:00Z").timestamp()) * 1000


def _check(zone: str, session: str, hours: int, times: list[int]) -> PriceCheck:
    check = PriceCheck(facts={"timezone": zone, "session": session}, bar=str(hours * 60))
    for line, time in enumerate(times, 2):
        check.row({
            "line": line, "time": time, "open": 10, "high": 12, "low": 9, "close": 11,
            "volume": 3,
        })
    return check


def _assert_gaps(check: PriceCheck, expected: list[int], line: int = 3) -> None:
    findings = {item["kind"]: item for item in check.end()["findings"]}
    assert "empty_days" not in findings
    if expected:
        gap = findings["missing_bars"]
        assert gap["count"] == len(expected)
        assert gap["values"]["longest"] == len(expected)
        bounds = [datetime.fromtimestamp(time / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                  for time in (expected[0], expected[-1])]
        assert gap["places"] == [{
            "line": line, "from": bounds[0], "to": bounds[1], "count": len(expected),
        }]
    else:
        assert "missing_bars" not in findings
    where = check.where("missing_bars")
    assert where["count"] == len(expected)
    assert list(where["at"]) == expected
    assert list(where["day"]) == [time // DAY for time in expected]


@pytest.mark.parametrize("present", [True, False])
def test_noon_bar_belongs_to_both_stretches_but_can_only_be_missing_once(present: bool) -> None:
    start = _midnight("2025-01-06")
    hours = [8, 12, 16] if present else [8, 16]
    check = _check("UTC", "0830-1330,1430-1900", 4, [start + hour * HOUR for hour in hours])
    _assert_gaps(check, [] if present else [start + 12 * HOUR])


@pytest.mark.parametrize("close", ["1530", "1900"])
def test_no_new_stamp_in_a_stretch_that_already_has_trades(close: str) -> None:
    start = _midnight("2025-01-06")
    times = [start + hour * HOUR for hour in (8, 12, 32)]
    check = _check("UTC", "0830-1330,1430-" + close, 4, times)
    _assert_gaps(check, [] if close == "1530" else [start + 16 * HOUR], line=4)


def test_missing_clock_bar_and_the_rest_of_an_untraded_stretch() -> None:
    start = _midnight("2025-01-06")
    times = [start + hour * HOUR for hour in (8, 32)]
    check = _check("UTC", "0830-1330,1430-1900", 4, times)
    _assert_gaps(check, [start + hour * HOUR for hour in (12, 16)])


def test_first_stamp_at_the_market_open_does_not_move_the_shared_cut() -> None:
    start = _midnight("2025-01-06")
    times = [start + 8 * HOUR + HOUR // 2, start + 16 * HOUR]
    check = _check("UTC", "0830-1330,1430-1900", 4, times)
    _assert_gaps(check, [start + 12 * HOUR])


@pytest.mark.parametrize("hours", [4, 8])
def test_taipei_afternoon_bar_includes_the_start_of_night_trading(hours: int) -> None:
    start = _midnight("2025-01-06")
    times = [start + hour * HOUR for hour in range(0, 72, hours)]
    _assert_gaps(_check("Asia/Taipei", "1500-0500,0845-1345", hours, times), [])


def test_chicago_utc_cuts_cover_the_reopening_on_both_sides_of_spring_forward() -> None:
    times = [
        _midnight(date) + hour * HOUR
        for date in ("2025-03-05", "2025-03-09") for hour in range(20, 69, 4)
    ]
    _assert_gaps(_check("America/Chicago", "1700-1600", 4, times), [])
