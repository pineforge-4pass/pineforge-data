"""A later division can change whether an earlier one can be applied."""

import pytest

from pineforge_data.price_check import PriceCheck


def _check(levels, low, reverse=False):
    check = PriceCheck(bar="60")
    prices = [price + offset for price in levels for offset in (0, 1, 0, 1, 0, 1, 0)]
    for index in reversed(range(len(prices))) if reverse else range(len(prices)):
        price = prices[index]
        check.row({
            "line": index + 2, "time": index * 3_600_000, "open": price, "high": price,
            "low": low if index == 0 else price, "close": price, "volume": 10,
        })
    return check


def _finding(check, step):
    report = check.end({"mintick": step})
    return next(item for item in report["findings"] if item["kind"] == "splits")


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(("low", "unsafe"), [
    (0.21, False), (0.20999999999999996, True), (-0.21, True), (-0.21000000000000002, False),
])
def test_half_of_a_decimal_step_is_decided_before_binary_division(reverse, low, unsafe):
    check = _check([600, 100], low, reverse)
    finding = _finding(check, 0.07)
    assert finding["places"][0]["ratio"] == "6:1"
    assert finding.get("no_rule", False) is unsafe


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(("levels", "low", "blocked"), [
    ([6400, 800, 100], 8, []),
    ([6400, 800, 100], 28, []),
    ([800, 100, 800], 1, [0]),
    ([800, 400, 50], 1, [1]),
    ([6400, 800, 100], 1, [0, 1]),
])
def test_split_flags_are_local_to_the_affected_cut_and_market(levels, low, blocked, reverse):
    check = _check(levels, low, reverse)
    for step in (1, 0.001, None, 1):
        finding = _finding(check, step)
        assert len(finding["places"]) == 2
        assert finding["values"] == ({"decimals": 2} if step is None else {})
        expected = blocked if step == 1 else []
        assert finding.get("no_rule", False) is (len(expected) == 2)
        marked = [index for index, place in enumerate(finding["places"]) if place.get("no_rule")]
        assert marked == ([] if len(expected) == 2 else expected)


@pytest.mark.parametrize("reverse", [False, True])
def test_file_precision_can_also_rule_out_a_split(reverse):
    check = _check([800, 100], 3e-12, reverse)
    assert _finding(check, None).get("no_rule")
    assert not _finding(check, 1e-13).get("no_rule")
    assert _finding(check, None).get("no_rule")


@pytest.mark.parametrize(("prices", "count"), [
    ([0, 1, 801.1], 3), ([801, 800.1234567890124], 12),
    ([1000, 1.2345678901234567], 11), ([999.99, -1.2345678901234567], 12),
    ([0.00000812, 1e-24], 20), ([-0.0000812, 1e-24], 19), ([0.01, 1e-19], 16),
    ([0.12, 0.12345678901234567], 15), ([1e18, 0.1], 0), ([1e-7, 0], 9),
])
def test_gap_precision_counts_significant_digits_without_volume(prices, count):
    check = PriceCheck(bar="1", facts={"timezone": "UTC", "session": "24x7"})
    for index, price in enumerate(prices):
        check.row({
            "line": index + 2, "time": index * 120_000, "open": price, "high": price,
            "low": price, "close": price, "volume": 9.987654321012345e22,
        })
    check.end()
    assert check.where("missing_bars")["decimals"] == count
    assert "decimals" not in check.where("missing_bars", {"mintick": 0.01})
