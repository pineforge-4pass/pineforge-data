"""What a download holds, and a word when a long stretch of it stayed empty."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise

from .models import Bar

_MINUTE_MS = 60_000
_HOUR_MS = 60 * _MINUTE_MS
_DAY_MS = 24 * _HOUR_MS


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
    gap_bars = round(gap_ms / timeframe_ms)  # a month is a day longer or shorter than another one
    ordinary_ms = max(2 * gap_ms, 3 * timeframe_ms, 4 * _DAY_MS if closes else _HOUR_MS)

    warning = None
    if not bars:
        if end_ms - start_ms > ordinary_ms:
            warning = f"no bars came from {_utc(start_ms)} to {_utc(end_ms)} (UTC)"
    else:
        first_ms, last_ms = bars[0].timestamp_ms, bars[-1].timestamp_ms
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
                f"no bars came for {' and '.join(missing)}. {len(bars)} bars came, "
                f"from {_utc(first_ms)} to {_utc(last_ms)} (UTC); {gap}"
            )
        ordinary_ms = max(2 * second_ms, 3 * timeframe_ms, 4 * _DAY_MS if closes else _HOUR_MS)
        if after_ms is not None and gap_ms > ordinary_ms:
            begin_ms = after_ms + timeframe_ms
            hole = (
                f"no bars came for {_long(gap_ms)} in the middle, from {_utc(begin_ms)} to "
                f"{_utc(begin_ms + gap_ms)} (UTC)"
            )
            warning = hole if warning is None else f"{warning}. And {hole}"
    return BarCoverage(gap_bars, after_ms if gap_bars else None, warning)
