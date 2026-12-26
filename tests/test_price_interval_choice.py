"""A short first bar can make a complete trading day look incomplete."""

from datetime import UTC, datetime, timedelta
from itertools import accumulate

import pytest

from pineforge_data.price_check import check_file
from pineforge_data.price_check._bars import DAY, MINUTE, size_from


def _sessions(minutes):
    monday = datetime(2025, 1, 6, 14, 30, tzinfo=UTC)
    stamps = [
        monday + timedelta(days=day, minutes=offset)
        for day in range(56) if day % 7 < 5 for offset in minutes
    ]
    return "timestamp,open,high,low,close,volume\n" + "".join(
        f"{stamp.isoformat()},{price},{price + 2},{price - 1},{price + 1},7\n"
        for price, stamp in enumerate(stamps, 10)
    )


@pytest.mark.parametrize("minutes", [(0, 90, 330), (0, 150)])
def test_short_opening_bar_does_not_invent_holes(minutes):
    data = _sessions(minutes)
    facts = {"timezone": "America/New_York", "session": "0930-1600:23456"}
    report = check_file(data, facts=facts)
    assert [item["kind"] for item in report["findings"]] == ["bar_size_unclear"]
    assert report["data"]["bar"] is None
    answered = check_file(data, facts=facts, bar="240")
    assert answered["findings"] == []


@pytest.mark.parametrize("minutes", [60, 120])
def test_a_short_opening_bar_does_not_hide_a_regular_size(minutes):
    data = _sessions([0, *range(30, 390, minutes)])
    report = check_file(data, facts={"timezone": "America/New_York", "session": "0930-1600:23456"})
    assert report["data"]["bar"] == str(minutes)
    assert report["findings"] == []


def test_only_the_first_hundred_distances_decide_the_initial_size():
    minutes = [60, 60, 90] * 33 + [60, 90]
    stamps = (datetime(2025, 1, 6, tzinfo=UTC) + timedelta(minutes=value)
              for value in accumulate(minutes, initial=0))
    data = "time,open,high,low,close,volume\n" + "".join(
        f"{stamp.isoformat()},10,12,9,11,7\n" for stamp in stamps
    )
    assert check_file(data)["data"]["bar"] == "60"


@pytest.mark.parametrize(("other", "frequency", "unclear"), [
    (90 * MINUTE, 5, True),
    (90 * MINUTE, 4, False),
    (120 * MINUTE, 8, False),
    (120 * MINUTE + 1, 5, True),
    (30 * MINUTE, 8, False),
    (DAY - 1, 5, True),
    (DAY, 5, False),
    (DAY + 1, 5, False),
])
def test_counts_one_longer_incompatible_distance_at_a_time(other, frequency, unclear):
    gaps = [60 * MINUTE] * 10 + [other] * frequency
    size = size_from(list(accumulate(gaps, initial=0)))
    if unclear:
        assert size is None
    else:
        assert size and size.name == "60"


def test_unrelated_rare_gaps_are_not_added_together():
    intervals = [60] * 11 + [80] * 5 + [100] * 4
    size = size_from([minutes * MINUTE for minutes in accumulate(intervals, initial=0)])
    assert size and size.name == "60"


def test_a_coin_at_two_ticks_can_fall_one_tick_after_a_pause():
    start = datetime(2025, 1, 6, tzinfo=UTC)
    data = "time,open,high,low,close,volume\n"
    for day, price in enumerate((2, 1)):
        for hour in range(8):
            stamp = start + timedelta(days=day, hours=hour)
            data += f"{stamp.isoformat()},{price},{price + 1},{price},{price},7\n"
    report = check_file(data, facts={"mintick": 1}, bar="60")
    assert report["data"]["rows"] == 16
    assert not {"splits", "jumps"} & {item["kind"] for item in report["findings"]}
