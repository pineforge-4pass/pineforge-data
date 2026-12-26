"""The bounds of a repair must identify the same openings as its finding."""

from datetime import UTC, datetime

import pytest

from pineforge_data.price_check import PriceCheck
from pineforge_data.price_check.report import iso_of


def _check(times):
    check = PriceCheck(bar="1")
    for line, minute in enumerate(times, 2):
        check.row({
            "time": minute * 60_000, "line": line, "open": 10, "high": 13, "low": 9,
            "close": 12, "volume": 1,
        })
    return check.end()


@pytest.mark.parametrize("repeat", [(1, 3, 2), (3, 1), (2, 3, 1, 2)])
def test_one_run_of_duplicates_includes_its_earliest_and_latest_times(repeat):
    report = _check([0, 1, 2, 3, *repeat, 4])
    finding = next(item for item in report["findings"] if item["kind"] == "doubles")
    assert finding["places"] == [{
        "from": iso_of(min(repeat) * 60_000), "to": iso_of(max(repeat) * 60_000),
        "line": 6, "count": len(repeat),
    }]


def test_the_end_of_a_monthly_gap_is_the_last_selected_opening():
    check = PriceCheck(bar="M")
    for line, (month, day) in enumerate(((1, 31), (4, 30)), 2):
        time = int(datetime(2025, month, day, tzinfo=UTC).timestamp()) * 1000
        check.row({
            "time": time, "line": line, "open": 10, "high": 13, "low": 9, "close": 12,
            "volume": 1,
        })
    report = check.end()
    finding = next(item for item in report["findings"] if item["kind"] == "long_gaps")
    times = check.where("long_gaps")["at"]
    assert [iso_of(stamp) for stamp in times] == ["2025-02-28T00:00:00Z", "2025-03-31T00:00:00Z"]
    assert finding["places"] == [{
        "from": iso_of(times[0]), "to": iso_of(times[-1]), "line": 3, "count": len(times),
    }]


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(("low", "unsafe"), [(1, True), (4, False), (-4, True), (-5, False)])
def test_split_safety_uses_only_prices_before_the_change(reverse, low, unsafe):
    check = PriceCheck(bar="60")
    prices = [801, 800, 801, 800, 100, 101, 100, 101, 100]
    for index in reversed(range(len(prices))) if reverse else range(len(prices)):
        price = prices[index]
        check.row({
            "time": index * 3_600_000, "line": index + 2, "open": price, "high": price,
            "low": low if index == 0 else 1 if index == 8 else price, "close": price, "volume": 3,
        })
    for step in (1, 0.01, None, 1):
        report = check.end({"mintick": step})
        split = next(item for item in report["findings"] if item["kind"] == "splits")
        assert split.get("no_rule", False) is (unsafe and step == 1)
