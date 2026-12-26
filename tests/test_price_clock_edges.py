"""Distinguish actual openings from dates inferred from the clock and weekdays."""

from datetime import datetime

import pytest

from pineforge_data.price_check import Facts, PriceCheck, check_file
from pineforge_data.price_check.reader import File, read_into

pytestmark = pytest.mark.parametrize("width", [None, 1, 7, 4096])


def prices(stamps: list[str], width: int | None, title: str = "timestamp") -> File:
    text = f"{title},open,high,low,close,volume\n" + "".join(
        f"{stamp},{price},{price + 2},{price - 1},{price + 1},{price + 20}\n"
        for price, stamp in enumerate(stamps, 40)
    )
    data = text.encode()
    if width is None:
        return data
    return (data[pos : pos + width] for pos in range(0, len(data), width))


def utc_ms(stamp: str) -> int:
    return int(datetime.fromisoformat(stamp).timestamp() * 1000)


def test_sparse_openings_keep_their_hour_even_at_the_close(width: int | None) -> None:
    stamps = ["2025-01-06T22:00:00Z", "2025-01-08T22:00:00Z"]
    report = check_file(
        prices(stamps, width, "open_time"), bar="D",
        facts={"timezone": "America/Chicago", "session": "1700-1600", "mintick": 1},
    )
    assert [report["data"]["first"], report["data"]["last"]] == stamps
    assert [(item["kind"], item["count"]) for item in report["findings"]] == [
        ("empty_days", 1), ("outside_hours", 2),
    ]
    assert report["findings"][0]["places"][0]["from"] == "2025-01-07T22:00:00Z"


def test_one_early_close_does_not_start_a_broker_day(width: int | None) -> None:
    stamps = [f"2025-01-{day:02}T{hour}:00Z" for day, hour in enumerate((23, 22, 23, 23), 6)]
    facts: Facts = {"timezone": "America/New_York", "session": "0900-1800", "mintick": 1}
    check = PriceCheck(facts=facts)
    times: list[int] = []
    read_into(check, prices(stamps, width), facts=facts,
              hear=lambda row, dated: times.append(row["time"]))
    assert times == [utc_ms(f"2025-01-{day:02}T14:00Z") for day in range(6, 10)]
    assert [(item["kind"], item["values"]) for item in check.end()["findings"]] == [
        ("days_moved", {"stand": "close"}),
    ]


@pytest.mark.parametrize("repeat", [False, True])
def test_missing_mondays_do_not_prove_two_saturdays(width: int | None, repeat: bool) -> None:
    days = [4, 5, 6, 7, 8, 11, 12, 13, 14, 18]
    if repeat:
        days.insert(5, 8)
    stamps = [f"2025-03-{day:02}T00:00Z" for day in days]
    check = PriceCheck(facts={"mintick": 1})
    reading = read_into(check, prices(stamps, width), facts={"mintick": 1})
    assert reading.question == "day_stamp"
    assert reading.example is not None
    assert reading.example["times"] == [utc_ms(stamps[0]), utc_ms("2025-03-03T00:00Z")]
    report = check.end()
    assert report["data"]["rows"] == 0
    assert report["findings"][0]["values"] == {"ask": "day_stamp"}


def test_two_distinct_saturdays_support_the_earlier_day_without_hours(width: int | None) -> None:
    days = [4, 5, 6, 7, 8, 11, 12, 13, 14, 15, 18]
    stamps = [f"2025-03-{day:02}T00:00Z" for day in days]
    report = check_file(prices(stamps, width), facts={"mintick": 1})
    assert report["data"]["first"] == "2025-03-03T00:00:00Z"
    assert report["data"]["last"] == "2025-03-17T00:00:00Z"
    assert any(item["values"] == {"stand": "day_end"} for item in report["findings"])
