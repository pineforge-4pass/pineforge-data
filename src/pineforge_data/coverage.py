"""What a download holds, and a word when a long stretch of it stayed empty."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import pairwise

from .models import Bar

_MINUTE_MS = 60_000
_HOUR_MS = 60 * _MINUTE_MS
_DAY_MS = 24 * _HOUR_MS
_END_MS = ((date.max - date(1970, 1, 1)).days + 1) * _DAY_MS


class IncompleteBarsWarning(UserWarning):
    """A long stretch at an end of a request has no bars, or its newest bar isn't final yet."""


@dataclass(frozen=True, slots=True)
class BarCoverage:
    """The longest gap between two bars, and what is to be said about the ends of the request."""

    longest_gap_bars: int
    longest_gap_after_ms: int | None
    warning: str | None


def _utc(timestamp_ms: int) -> str:
    return f"{datetime.fromtimestamp(timestamp_ms / 1_000, UTC):%Y-%m-%d %H:%M}"


def _long(duration_ms: int) -> str:
    if duration_ms >= 2 * _DAY_MS:
        return f"{duration_ms / _DAY_MS:.0f} days"
    if duration_ms >= 2 * _HOUR_MS:
        return f"{duration_ms / _HOUR_MS:.0f} hours"
    return f"{duration_ms / _MINUTE_MS:.0f} minutes"


def bar_coverage(
    bars: Sequence[Bar],
    *,
    timeframe_ms: int,
    start_ms: int,
    end_ms: int,
    cut_by_limit: bool = False,
    closes: bool = False,
) -> BarCoverage:
    """Measure ordered bars against the stretch ``[start_ms, end_ms)`` that was asked for.

    A quiet market may pause at the ends of a request, too. The warning therefore speaks only of
    an empty end more than twice as long as the longest gap between two bars, longer than three
    bars, and longer than an hour, or than a long weekend where the market ``closes``. A hole
    between two bars is measured in the same way against the second longest gap.
    """

    gap_ms = second_ms = 0
    after_ms: int | None = None
    for earlier, later in pairwise(bars):
        between_ms = later.timestamp_ms - earlier.timestamp_ms - timeframe_ms
        if between_ms > gap_ms:
            gap_ms, second_ms, after_ms = between_ms, gap_ms, earlier.timestamp_ms
        elif between_ms > second_ms:
            second_ms = between_ms
    return _coverage(
        rows=len(bars), first_ms=bars[0].timestamp_ms if bars else None,
        last_ms=bars[-1].timestamp_ms if bars else None, gap_ms=gap_ms, after_ms=after_ms,
        timeframe_ms=timeframe_ms, start_ms=start_ms, end_ms=end_ms,
        cut_by_limit=cut_by_limit, closes=closes, second_ms=second_ms,
    )


def _coverage(
    *, rows: int, first_ms: int | None, last_ms: int | None, gap_ms: int, after_ms: int | None,
    second_ms: int | None,
    timeframe_ms: int, start_ms: int, end_ms: int, closes: bool, cut_by_limit: bool = False,
) -> BarCoverage:
    gap_bars = round(gap_ms / timeframe_ms)  # a month is a day longer or shorter than another one
    ordinary_ms = max(2 * gap_ms, 3 * timeframe_ms, 4 * _DAY_MS if closes else _HOUR_MS)

    warning = None
    if first_ms is None or last_ms is None:
        if end_ms - start_ms > ordinary_ms:
            warning = f"no bars came from {_utc(start_ms)} to {_utc(end_ms)} (UTC)"
    else:
        missing = []
        if first_ms - start_ms > ordinary_ms:
            missing.append(f"the first {_long(first_ms - start_ms)} after {_utc(start_ms)}")
        tail_ms = end_ms - last_ms - timeframe_ms
        if tail_ms > ordinary_ms and not cut_by_limit:
            missing.append(f"the last {_long(tail_ms)} before {_utc(end_ms)}")
        if missing:
            gap = "there is no gap between them"
            if gap_bars:
                gap = f"the longest gap between two of them is {_long(gap_ms)}"
            warning = (
                f"no bars came for {' and '.join(missing)}. {rows} bars came, "
                f"from {_utc(first_ms)} to {_utc(last_ms)} (UTC); {gap}"
            )
        if second_ms is not None and after_ms is not None and gap_ms > max(
            2 * second_ms, 3 * timeframe_ms, 4 * _DAY_MS if closes else _HOUR_MS,
        ):
            begin_ms = after_ms + timeframe_ms
            hole = (
                f"no bars came for {_long(gap_ms)} in the middle, from {_utc(begin_ms)} to "
                f"{_utc(begin_ms + gap_ms)} (UTC)"
            )
            warning = hole if warning is None else f"{warning}. And {hole}"
    return BarCoverage(gap_bars, after_ms if gap_bars else None, warning)


def _number(part: Mapping[str, object], name: str) -> int:
    value = part.get(name)
    if type(value) is not int or value < 0:
        raise ValueError(f"Expected a non-negative integer for {name}.")
    return value


def _month_bars(
    part: Mapping[str, object], start: int, stop: int, step: int,
) -> tuple[int, int, int, int, int | None] | None:
    rows = _number(part, "rows")
    gap_bars = _number(part, "longest_gap_bars")
    after = part.get("longest_gap_after_ms")
    if not rows:
        if (part.get("first_ms") is not None or part.get("last_ms") is not None
                or gap_bars or after is not None):
            raise ValueError("An empty month cannot have bars or an interior gap.")
        return None

    first = _number(part, "first_ms")
    last = _number(part, "last_ms")
    if not start <= first <= last < stop or first % step or last % step:
        raise ValueError("The first and last bars must open within the covered interval.")
    missing = (last - first) // step + 1 - rows
    if not gap_bars <= missing <= (rows - 1) * gap_bars:
        raise ValueError("The row count and longest gap do not fit between the bars.")
    gap_ms = gap_bars * step
    if gap_bars:
        if type(after) is not int or after % step or not first <= after <= last - gap_ms - step:
            raise ValueError("The longest gap must lie between two bars.")
    elif after is not None:
        raise ValueError("A month without an interior gap cannot name a bar before it.")
    return rows, first, last, gap_ms, after


def _second_gap(
    gaps: object, first: int, last: int, step: int, count: int, longest: int, after: int | None,
) -> int:
    """Rank interior gaps only. The caller joins the two edges across slices."""
    if not isinstance(gaps, (list, tuple)):
        raise ValueError("Expected a list of gaps.")
    largest = second = total = 0
    before = None
    previous = first
    for gap in gaps:
        if not isinstance(gap, (list, tuple)) or len(gap) != 2:
            raise ValueError("Expected two bounds for each gap.")
        a, b = gap
        if type(a) is not int or type(b) is not int or a >= b or a % step or b % step:
            raise ValueError("Expected increasing gap bounds aligned to bars.")
        if b == first or a == last + step:
            continue
        if not previous < a < b <= last:
            raise ValueError("Expected ordered gaps between bars.")
        previous = b
        total += b - a
        if b - a > largest:
            largest, second, before = b - a, largest, a - step
        elif b - a > second:
            second = b - a
    if total != last - first + step - count * step or (largest, before) != (longest, after):
        raise ValueError("The gap list does not match the monthly bars.")
    return second


def month_coverage(
    parts: Iterable[Mapping[str, object]], *, timeframe_ms: int, closes: bool = False,
) -> BarCoverage:
    """Measure consecutive months or slices for one source, market and bar size.

    Supply facts in order, including months with no bars. Coverage starts at the first
    ``from_ms`` and ends just before the final ``covered_through_ms``. A gap runs from
    the end of one bar to the start of the next, even across empty months. The earliest
    longest gap wins. Pass ``closes=True`` for stocks.
    """
    if type(timeframe_ms) is not int or timeframe_ms <= 0:
        raise ValueError("Expected a positive bar size in milliseconds.")
    identity: tuple[object, ...] | None = None
    start_ms: int | None = None
    end_ms: int | None = None
    first_ms: int | None = None
    last_ms: int | None = None
    after_ms: int | None = None
    rows = gap_ms = second_ms = 0
    complete = True
    for part in parts:
        if not isinstance(part, Mapping):
            raise ValueError("Expected a mapping of monthly facts.")
        start = _number(part, "from_ms")
        stop = _number(part, "covered_through_ms")
        requested = _number(part, "to_ms") if "to_ms" in part else stop
        if (not start < stop <= requested < _END_MS
                or start % timeframe_ms or stop % timeframe_ms or requested % timeframe_ms):
            raise ValueError("Expected an increasing interval aligned to bar openings.")
        key = tuple(part.get(name) for name in ("source", "kind", "symbol", "timeframe"))
        if start_ms is None:
            start_ms, identity = start, key
        elif start != end_ms or key != identity:
            raise ValueError("Expected consecutive intervals for the same source and market.")
        end_ms = stop

        complete = complete and "gaps" in part
        bars = _month_bars(part, start, stop, timeframe_ms)
        if bars is None:
            continue
        count, first, last, interior_ms, after = bars
        if last_ms is None:
            first_ms = first
        else:
            between_ms = first - last_ms - timeframe_ms
            if between_ms > gap_ms:
                gap_ms, second_ms, after_ms = between_ms, gap_ms, last_ms
            elif between_ms > second_ms:
                second_ms = between_ms
        if interior_ms > gap_ms:
            gap_ms, second_ms, after_ms = interior_ms, gap_ms, after
        elif interior_ms > second_ms:
            second_ms = interior_ms
        if "gaps" in part:
            second_ms = max(second_ms, _second_gap(
                part["gaps"], first, last, timeframe_ms, count, interior_ms, after,
            ))
        rows += count
        last_ms = last

    if start_ms is None or end_ms is None:
        raise ValueError("Expected at least one covered interval.")
    return _coverage(
        rows=rows, first_ms=first_ms, last_ms=last_ms, gap_ms=gap_ms, after_ms=after_ms,
        second_ms=second_ms if complete else None,
        timeframe_ms=timeframe_ms, start_ms=start_ms, end_ms=end_ms, closes=closes,
    )
