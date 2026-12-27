"""Coverage from monthly facts should match the same bars read together."""

from decimal import Decimal
from itertools import pairwise

import pytest

from pineforge_data import Bar, Instrument, coverage
from pineforge_data.download._month import Month

MINUTE_MS = 60_000
DAY = 24 * 60
FEB = 31 * DAY
MAR = FEB + 28 * DAY
APR = MAR + 31 * DAY


def _month(
    start: int, stop: int, minutes: tuple[int, ...], kind: str = "spot",
) -> dict[str, object]:
    month = Month(start * MINUTE_MS, MINUTE_MS, None)
    for minute in minutes:
        month.add(minute * MINUTE_MS, Decimal(2), Decimal(3), Decimal(1), Decimal(2), Decimal(5))
    _, facts = month.finish(stop * MINUTE_MS, stop * MINUTE_MS, {
        "source": "example", "kind": kind, "symbol": "ABC", "timeframe": "1m",
        "from_ms": start * MINUTE_MS, "to_ms": stop * MINUTE_MS,
    })
    return facts


def _whole(
    start: int, stop: int, minutes: tuple[int, ...], closes: bool = False,
) -> coverage.BarCoverage:
    bars = [Bar(Instrument("ABC"), at * MINUTE_MS, 2, 3, 1, 2, 5, "example") for at in minutes]
    return coverage.bar_coverage(
        bars, timeframe_ms=MINUTE_MS, start_ms=start * MINUTE_MS, end_ms=stop * MINUTE_MS,
        closes=closes,
    )


@pytest.mark.parametrize(("stop", "minutes", "kind"), [
    (1, (0,), "spot"),
    (60, (), "spot"),
    (FEB, (), "spot"),
    (DAY, (120, 121, 124, 127), "spot"),
    (4 * DAY, (), "stock"),
    (4 * DAY + 1, (0,), "stock"),
    (4 * DAY + 2, (0,), "stock"),
])
def test_finished_month_reports_bar_coverage(
    stop: int, minutes: tuple[int, ...], kind: str,
) -> None:
    facts = _month(0, stop, minutes, kind)
    expected = _whole(0, stop, minutes, closes=kind == "stock")
    assert type(facts["rows"]) is int and facts["rows"] == len(minutes)
    assert facts["longest_gap_bars"] == expected.longest_gap_bars
    assert facts["longest_gap_after_ms"] == expected.longest_gap_after_ms
    assert facts["warning"] == expected.warning
    assert facts["first_ms"] == (minutes[0] * MINUTE_MS if minutes else None)
    assert facts["last_ms"] == (minutes[-1] * MINUTE_MS if minutes else None)
    assert facts["gaps"] == [
        [(left + 1) * MINUTE_MS, right * MINUTE_MS]
        for left, right in pairwise((-1, *minutes, stop)) if left + 1 < right
    ]


@pytest.mark.parametrize(("bounds", "minutes", "kind"), [
    ((0, 2, 4), (0, 1, 2, 3), "spot"),
    ((0, 4, 10), (0, 3, 6, 9), "spot"),
    ((0, 2, 8), (0, 1, 4, 7), "spot"),
    ((0, 2, 9), (0, 1, 3, 8), "spot"),
    ((FEB - 5, FEB, MAR, APR, APR + 5), (FEB - 5, APR + 4), "spot"),
    ((0, FEB, MAR), (), "spot"),
    ((0, DAY, 3 * DAY), (0,), "stock"),
    ((0, DAY, 5 * DAY), (0,), "stock"),
])
def test_joined_slices_match_the_whole_request(
    bounds: tuple[int, ...], minutes: tuple[int, ...], kind: str,
) -> None:
    parts = (
        _month(start, stop, tuple(at for at in minutes if start <= at < stop), kind)
        for start, stop in pairwise(bounds)
    )
    closes = kind == "stock"
    result = coverage.month_coverage(parts, timeframe_ms=MINUTE_MS, closes=closes)
    assert result == _whole(bounds[0], bounds[-1], minutes, closes)


def test_one_warning_uses_all_rows_and_only_the_covered_ends() -> None:
    parts = [
        _month(0, 120, ()), _month(120, 123, (120, 121)),
        _month(123, 126, (124, 125)), _month(126, 306, ()),
    ]
    parts[-1]["to_ms"] = DAY * MINUTE_MS
    result = coverage.month_coverage(parts, timeframe_ms=MINUTE_MS)
    assert result == _whole(0, 306, (120, 121, 124, 125))
    assert result == coverage.BarCoverage(
        2, 121 * MINUTE_MS,
        "no bars came for the first 2 hours after 1970-01-01 00:00 and the last 3 hours "
        "before 1970-01-01 05:06. 4 bars came, from 1970-01-01 02:00 to 1970-01-01 02:05 "
        "(UTC); the longest gap between two of them is 2 minutes",
    )


def test_a_request_needs_at_least_one_covered_interval() -> None:
    with pytest.raises(ValueError):
        coverage.month_coverage([], timeframe_ms=MINUTE_MS)


@pytest.mark.parametrize(("kind", "gaps", "duration"), [
    ("spot", (180,), "3 hours"),
    ("stock", (3 * DAY, 10 * DAY, 2 * DAY), "10 days"),
    ("stock", (3 * DAY,), None),
    ("spot", (180, 180), None),
    ("spot", (180, 90), None),
    ("spot", (89, 180), "3 hours"),
])
def test_holes_inside_a_month(kind: str, gaps: tuple[int, ...], duration: str | None) -> None:
    times = [0]
    for gap in gaps:
        times.append(times[-1] + 1 + gap)
    minutes = tuple(times)
    stop = times[-1] + 1
    part = _month(0, stop, minutes, kind)
    joined = coverage.month_coverage([part], timeframe_ms=MINUTE_MS, closes=kind == "stock")
    if duration:
        assert joined.warning and f"for {duration} in the middle" in joined.warning
    else:
        assert joined.warning is None
    assert joined == _whole(0, stop, minutes, closes=kind == "stock")
    assert part["warning"] == joined.warning


@pytest.mark.parametrize("other", [0, 90, 180])
def test_one_hole_spans_two_months(other: int) -> None:
    left = (FEB - 91,)
    right = (FEB + 90, FEB + 91 + other)
    parts = [_month(left[0], FEB, left), _month(FEB, right[-1] + 1, right)]
    result = coverage.month_coverage(parts, timeframe_ms=MINUTE_MS)
    assert result.longest_gap_after_ms == left[0] * MINUTE_MS
    assert result.longest_gap_bars == 180
    if other:
        assert result.warning is None
    else:
        assert result.warning and "in the middle" in result.warning
    assert result == _whole(left[0], right[-1] + 1, left + right)


def test_old_month_without_gaps_keeps_end_warning_only() -> None:
    part = _month(0, 700, (0, 181))
    assert "in the middle" in str(part["warning"])
    del part["gaps"]
    result = coverage.month_coverage([part], timeframe_ms=MINUTE_MS)
    assert result.warning and "the last" in result.warning and "middle" not in result.warning
    assert result.longest_gap_bars == 180


@pytest.mark.parametrize("step", [0, -MINUTE_MS, True])
def test_invalid_bar_size(step: int) -> None:
    with pytest.raises(ValueError):
        coverage.month_coverage([_month(0, 1, (0,))], timeframe_ms=step)


@pytest.mark.parametrize("change", [
    {"from_ms": MINUTE_MS}, {"from_ms": 3 * MINUTE_MS},
    {"covered_through_ms": 2 * MINUTE_MS}, {"covered_through_ms": None},
    {"covered_through_ms": 5 * MINUTE_MS + 1}, {"to_ms": 5 * MINUTE_MS},
    {"first_ms": MINUTE_MS}, {"last_ms": 6 * MINUTE_MS},
    {"rows": 0}, {"rows": True}, {"longest_gap_bars": -1},
    {"longest_gap_after_ms": 5 * MINUTE_MS},
    {"source": "another"}, {"kind": "stock"}, {"symbol": "XYZ"}, {"timeframe": "5m"},
])
def test_rejects_bad_bounds_or_mismatched_slices(change: dict[str, object]) -> None:
    parts = [_month(0, 2, (0,)), {**_month(2, 6, (3, 5)), **change}]
    with pytest.raises(ValueError):
        coverage.month_coverage(parts, timeframe_ms=MINUTE_MS)
