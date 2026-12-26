"""Clock candidates depend on the edges of a break, even in a file of one-second bars."""

from __future__ import annotations

from array import array
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime

from pineforge_data.price_check._bars import Bars, Rows
from pineforge_data.price_check._clock import SESSION, _moves
from pineforge_data.price_check.hours import DAY, HOUR, MINUTE, SECOND, Clock, Market, read_session

MONDAY = int(datetime(2025, 1, 6, tzinfo=UTC).timestamp()) * SECOND


class _Times(array):
    reads = 0

    def __getitem__(self, index: int | slice) -> int | array[int]:
        value = super().__getitem__(index)
        self.reads += len(value) if isinstance(value, array) else 1
        return value

    def __iter__(self) -> Iterator[int]:
        for stamp in super().__iter__():
            self.reads += 1
            yield stamp


def _candidates(stamps: Iterable[int]) -> tuple[set[int], _Times]:
    parts = read_session("0800-1100,1200-1500,1600-1900")
    assert parts
    market = Market(parts, Clock("UTC"), [])
    rows = Rows()
    for line, stamp in enumerate(stamps, 2):
        closing_print = stamp % DAY == 10 * HOUR + 30 * MINUTE
        rows.push({
            "line": line, "time": stamp, "open": 10, "high": 10 if closing_print else 11,
            "low": 10, "close": 10, "volume": 1,
        })
    times = _Times("q", rows.times)
    rows.times = times
    return _moves(Bars(rows), market, SECOND, SESSION), times


def test_clock_candidates_do_not_rescan_dense_sessions_for_each_reopening() -> None:
    """Each pause can fit either noon or 16:00. Only the print allows the +4:30 move."""
    first_close = MONDAY + 10 * HOUR + 30 * MINUTE
    second_close = MONDAY + 14 * HOUR + 30 * MINUTE
    edges, _ = _candidates([
        first_close - SECOND, first_close, first_close + HOUR,
        second_close - SECOND, second_close + HOUR,
    ])
    assert edges == {-210 * MINUTE, 30 * MINUTE, 270 * MINUTE}

    days = 5
    openings = (8, 12, 16)
    moves, times = _candidates(
        MONDAY + day * DAY + hour * HOUR - 30 * MINUTE + elapsed
        for day in range(days)
        for hour in openings
        for elapsed in range(0, 3 * HOUR + (SECOND if hour == 8 else 0), SECOND)
    )
    assert moves == edges

    shifts = 2 * (14 * HOUR // (15 * MINUTE))
    searches = days * len(openings) * shifts
    budget = 2 * len(times) + searches * len(times).bit_length()
    assert times.reads <= budget, f"{times.reads:,} timestamp reads for {len(times):,} bars"
