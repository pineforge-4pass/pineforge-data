"""A small file can describe more missing seconds than fit in memory."""

import tracemalloc
from bisect import bisect_left

import pytest

from pineforge_data.price_check import PriceCheck

DAY = 86_400_000


@pytest.mark.parametrize("kind", ["long_gaps", "empty_days", "missing_bars"])
def test_index_every_second_without_storing_every_second(kind: str) -> None:
    facts = None if kind == "long_gaps" else {"timezone": "UTC", "session": "24x7"}
    check = PriceCheck(facts=facts, bar="1S")
    times = [0, 13 * DAY, 13 * DAY + 3000]
    if kind == "missing_bars":
        times = [day * DAY for day in range(14)] + [13 * DAY + 3000]
    for index, time in enumerate(times, 2):
        check.row({
            "time": time, "line": index, "open": 10, "high": 11, "low": 9, "close": 10,
            "volume": 1,
        })
    check.end()
    tracking = tracemalloc.is_tracing()
    if not tracking:
        tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        where = check.where(kind)
        used = tracemalloc.get_traced_memory()[0] - before
    finally:
        if not tracking:
            tracemalloc.stop()
    at, days = where["at"], where["day"]
    first = DAY if kind == "empty_days" else 1000
    last = 13 * DAY - 1000 if kind == "empty_days" else 13 * DAY + 2000
    expected = {"empty_days": 12 * 86400, "long_gaps": 13 * 86400 + 1,
                "missing_bars": 13 * 86399 + 2}
    assert len(at) == len(days) == expected[kind]
    assert (at[0], at[-1]) == (first, last)
    assert list(at[-1:-3:-1]) == [last, last - 1000]
    for day in range(1, 13):
        index = bisect_left(at, day * DAY)
        assert at[index] == day * DAY + (1000 if kind == "missing_bars" else 0)
        assert days[index] == day
        if index:
            assert days[index - 1] == day - 1
    with pytest.raises(IndexError):
        _ = at[len(at)]
    assert used < 1_000_000
