"""Two bars can leave more than four billion one-second openings between them."""

from datetime import date

from pineforge_data.price_check import PriceCheck, _openings

DAY = 86_400
DAYS = (date(2100, 1, 1) - date(1970, 1, 1)).days
LAST = DAYS * DAY - 1


def _check(*seconds: int) -> PriceCheck:
    check = PriceCheck(bar="1S")
    for line, second in enumerate(seconds, 2):
        check.row({
            "line": line, "time": second * 1000, "open": 10, "high": 11, "low": 9,
            "close": 10, "volume": 1,
        })
    return check


def test_one_second_gap_across_the_whole_calendar() -> None:
    check = _check(0, LAST)
    report = check.end()
    gap = next(item for item in report["findings"] if item["kind"] == "long_gaps")
    assert gap["count"] == 1
    assert gap["values"]["longest"] == LAST - 1
    assert gap["places"] == [{
        "from": "1970-01-01T00:00:01Z", "to": "2099-12-31T23:59:58Z", "line": 3,
        "count": LAST - 1,
    }]

    places = check.where("long_gaps")
    at, days = places["at"], places["day"]
    assert at and days
    assert at[0] == at[-(LAST - 1)] == next(iter(at)) == 1000
    assert at[-1] == next(reversed(at)) == (LAST - 1) * 1000
    assert days[0] == 0 and days[-1] == DAYS - 1
    assert places["count"] == _openings.size(at) == _openings.size(days) == LAST - 1
    middle = 2**31
    assert at[middle] == (middle + 1) * 1000
    assert list(at[::middle]) == [1000, (middle + 1) * 1000]
    midnight = 40_000 * DAY - 1
    assert list(days[midnight - 1:midnight + 2]) == [39_999, 40_000, 40_000]
    assert list(at[-1:-4:-1]) == [(LAST - offset) * 1000 for offset in (1, 2, 3)]
    for index in (LAST - 1, -LAST):
        try:
            _ = at[index]
        except IndexError:
            continue
        raise AssertionError(f"Index {index} should be out of range")


def test_short_and_long_runs_after_the_signed_index_limit() -> None:
    check = _check(0, LAST - 104, LAST - 101, LAST)
    check.end()
    places = check.where("long_gaps")
    assert places["count"] == LAST - 3
    assert list(places["at"][-103:-98]) == [
        (LAST - offset) * 1000 for offset in (105, 103, 102, 100, 99)
    ]
    assert _openings.size(places["day"][-3:]) == 3
    assert check.where("outside_hours")["count"] == 0


def test_empty_days_count_days_but_select_every_opening() -> None:
    check = _check(0, LAST)
    report = check.end({"timezone": "UTC", "session": "24x7"})
    empty = next(item for item in report["findings"] if item["kind"] == "empty_days")
    assert empty["count"] == DAYS - 2
    places = check.where("empty_days")
    assert places["count"] == (DAYS - 2) * DAY
    assert places["at"][0] == DAY * 1000
    assert places["at"][-1] == (LAST - DAY) * 1000
    assert places["day"][-1] == DAYS - 2
