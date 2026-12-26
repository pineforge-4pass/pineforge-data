"""What a stream of price bars can tell, with and without a market."""

import json
import subprocess
import sys
from decimal import Inexact, localcontext
from pathlib import Path

import pytest

from pineforge_data.price_check import PriceCheck, check_file, report_text

MINUTE = 60_000
DAY = 1440 * MINUTE
START = 1_735_689_600_000
CONTINUOUS = {"timezone": "Etc/UTC", "session": "24x7", "mintick": 0.01}


def bar(time, line=2, volume=1, price=12):
    return dict(
        line=line, time=time, open=price, high=price + 1, low=price - 1, close=price, volume=volume
    )


def kinds(report):
    return [finding["kind"] for finding in report["findings"]]


@pytest.mark.parametrize("step", [10**350, int(sys.float_info.max) + 1])
def test_unrepresentable_steps_count_as_missing_facts(step):
    check = PriceCheck()
    check.row(bar(START))
    assert check.end({"mintick": step}) == check.end({})


@pytest.mark.parametrize(
    "asked",
    [
        {"from": -1},
        {"to": 4_102_444_800_001},
        {"from": True},
        {"to": 5.5},
        {"from": START, "to": START},
        {"from": START, "to": START - 1},
    ],
)
def test_invalid_request_is_rejected_before_reading(asked):
    def source():
        pytest.fail("The file should not be read for an invalid request")
        yield b""

    with pytest.raises(ValueError, match="asked"):
        check_file(source(), asked=asked)


def test_quiet_market_stopped_on_day_three():
    check = PriceCheck(
        facts=CONTINUOUS, bar="1", asked={"from": START, "to": START + 31 * DAY}
    )
    for index, minute in enumerate([0, 1, 66, 1440, 1650, 2879, 2880], 2):
        check.row(bar(START + minute * MINUTE, index))
    result = check.end()
    first = result["findings"][0]
    assert first["kind"] == "cut_short"
    assert first["grade"] == "wrong"
    assert first["values"] == {"bars": 29 * 1440 - 1, "side": "end"}
    assert first["text"] == "The file ends 41,759 bars before the time that was asked for."
    assert first["places"][0]["from"] == "2025-01-03T00:01:00Z"
    assert first["places"][0]["to"] == "2025-01-31T23:59:00Z"


@pytest.mark.parametrize("missing", [0, 1, 10, 11, 1440])
def test_half_open_requested_range(missing):
    check = PriceCheck(
        facts=CONTINUOUS,
        bar="1", asked={"from": START - missing * MINUTE, "to": START + (missing + 1) * MINUTE}
    )
    check.row(bar(START))
    result = check.end()
    if missing <= 10:
        assert "cut_short" not in kinds(result)
    else:
        assert result["findings"][0]["values"] == {"bars": 2 * missing, "side": "both"}
        assert len(result["findings"][0]["places"]) == 2
        assert result["findings"][0]["count"] == 2 * missing
        assert [place["line"] for place in result["findings"][0]["places"]] == [2, None]


def test_requested_range_excludes_days_off():
    facts = {"timezone": "UTC", "session": "0900-1100", "session_holidays": [20250106]}
    check = PriceCheck(bar="60", asked={"to": START + 6 * DAY + 11 * 60 * MINUTE})
    check.row(bar(START + 2 * DAY + 10 * 60 * MINUTE))
    assert "cut_short" not in kinds(check.end(facts))
    assert "cut_short" in kinds(check.end({**facts, "session_holidays": []}))


@pytest.mark.parametrize("minutes", [11, 14 * 1440, 14 * 1440 + 1])
def test_without_hours_more_than_two_full_weeks_must_be_missing(minutes):
    check = PriceCheck(bar="1", asked={"from": START})
    check.row(bar(START + minutes * MINUTE))
    result = check.end()
    assert ("cut_short" in kinds(result)) == (minutes > 14 * 1440)


@pytest.mark.parametrize("extra", [0, 1])
def test_allow_ten_trading_days_when_the_holidays_are_unknown(extra):
    facts = {"timezone": "UTC", "session": "0930-1600"}
    check = PriceCheck(bar="1", asked={"from": START})
    check.row(bar(START + 14 * DAY + (570 + extra) * MINUTE))
    result = check.end(facts)
    if extra:
        assert result["findings"][0]["values"] == {"bars": 3901, "side": "beginning"}
    else:
        assert "cut_short" not in kinds(result)
    assert "cut_short" in kinds(check.end({**facts, "session_holidays": [20250101]}))


def test_a_short_midweek_session_is_not_an_ordinary_day():
    facts = {"timezone": "UTC", "session": "0900-1100:4|0900-1400:123567"}
    check = PriceCheck(bar="60", asked={"from": START})
    check.row(bar(START + DAY + 12 * 60 * MINUTE))
    assert "cut_short" not in kinds(check.end(facts))


def test_an_ordinary_day_includes_each_session_even_outside_the_requested_side():
    facts = {"timezone": "UTC", "session": "0900-1100:45|0900-1200,1300-1500:12367"}
    check = PriceCheck(bar="60", asked={"from": START})
    check.row(bar(START + DAY + 10 * 60 * MINUTE))
    assert "cut_short" not in kinds(check.end(facts))


def test_volume_change_is_independent_of_the_callers_decimal_settings():
    check = PriceCheck(bar="1D")
    for index, volume in enumerate([0.12345] * 10 + [2.469] * 10):
        check.row(bar(START + index * DAY, index + 2, volume))
    with localcontext() as settings:
        settings.prec = 2
        settings.traps[Inexact] = True
        change = next(item for item in check.end()["findings"] if item["kind"] == "volume_unit")
        assert change["values"] == {"times": 20, "larger": "behind"}
        assert settings.prec == 2 and not settings.flags[Inexact]


@pytest.mark.parametrize(("ratio", "expected"), [
    (20 * (1 - 3 * sys.float_info.epsilon), 20),
    (20 * (1 - 6 * sys.float_info.epsilon), None),
    (20 * (1 + 2 * sys.float_info.epsilon), 20),
    (20 * (1 + 6 * sys.float_info.epsilon), 20),
    (50 * (1 + 2 * sys.float_info.epsilon), 50),
    (50 * (1 + 6 * sys.float_info.epsilon), 100),
    (200 * (1 - 2 * sys.float_info.epsilon), 200),
    (200 * (1 - 6 * sys.float_info.epsilon), 100),
])
def test_volume_thresholds_allow_four_rounding_units(ratio, expected):
    check = PriceCheck(bar="D")
    for index, volume in enumerate([1] * 10 + [ratio] * 10):
        check.row(bar(START + index * DAY, index + 2, volume))
    changes = [item for item in check.end()["findings"] if item["kind"] == "volume_unit"]
    assert [change["values"]["times"] for change in changes] == (
        [] if expected is None else [expected]
    )


def test_volume_changes_require_one_consistent_direction_of_time():
    days = list(range(20))
    for order, expected in [(days[::-1], [20]), ([1, 0, *days[2:]], [])]:
        check = PriceCheck(bar="D")
        for line, day in enumerate(order, 2):
            check.row(bar(START + day * DAY, line, 1 if day < 10 else 20))
        changes = [item for item in check.end()["findings"] if item["kind"] == "volume_unit"]
        assert [change["values"]["times"] for change in changes] == expected


def test_each_volume_change_uses_its_own_upper_middle_and_direction():
    check = PriceCheck(bar="D")
    volumes = [1] * 5 + [2] * 5 + [0, None] + [48] * 10 + [0.48] * 10
    for index, amount in enumerate(volumes):
        check.row(bar(START + index * DAY, index + 2, volume=amount))
    change = next(item for item in check.end()["findings"] if item["kind"] == "volume_unit")
    assert change["values"] == {"times": 24, "larger": "behind"}
    assert [(place["line"], place["ratio"]) for place in change["places"]] == [
        (14, "24:1"), (24, "1:100"),
    ]


def test_a_larger_step_can_leave_room_for_an_earlier_one():
    check = PriceCheck(bar="D")
    volumes = [1] * 10 + [30] * 6 + [3_000] * 6 + [900_000] * 10
    for index, volume in enumerate(volumes):
        check.row(bar(START + index * DAY, index + 2, volume))
    finding = next(item for item in check.end()["findings"] if item["kind"] == "volume_unit")
    assert [(place["line"], place["ratio"]) for place in finding["places"]] == [
        (12, "30:1"), (24, "300:1"),
    ]


@pytest.mark.parametrize(
    ("volumes", "factor", "larger"),
    [
        ([1] * 10 + [1000] * 10, 1000, "behind"),
        ([1] * 10 + [20] * 10, 20, "behind"),
        ([50] * 10 + [1] * 10, 50, "before"),
        ([1] * 10 + [200] * 10, 200, "behind"),
        ([250] * 10 + [10] * 10, 25, "before"),
        ([1] * 10 + [19] * 10, None, None),
        ([1] * 9 + [1000] * 10, None, None),
        ([1] * 10 + [1000] + [1] * 10, None, None),
        (list(range(1, 100)), None, None),
    ],
)
def test_volume_changes_need_ten_days_on_each_side(volumes, factor, larger):
    check = PriceCheck(bar="D")
    for index, volume in enumerate(volumes):
        check.row(bar(START + index * DAY, index + 2, volume))
    result = check.end()
    if factor is None:
        assert "volume_unit" not in kinds(result)
    else:
        change = next(item for item in result["findings"] if item["kind"] == "volume_unit")
        assert change["values"] == {"times": factor, "larger": larger}
        assert change["places"][0]["line"] == 12
        assert change["places"][0]["count"] == 10


def test_daily_closing_prints_are_reported_but_never_marked_for_removal():
    check = PriceCheck(facts={"timezone": "America/Chicago", "session": "1700-1600"}, bar="D")
    for index in (5, 6):
        check.row(bar(START + DAY * index + 22 * 60 * MINUTE, index))
    assert kinds(check.end()) == ["outside_hours"]
    locations = check.where("outside_hours")
    assert not locations["at"] and not locations["day"] and locations["kept"] == 2


def test_empty_days_are_not_missing_minutes_and_closing_print_is_kept():
    check = PriceCheck(facts={"timezone": "UTC", "session": "0900-1000"}, bar="15")
    for index, minute in enumerate([540, 570, 585, 600, 3420], 2):
        check.row(bar(START + minute * MINUTE, index))
    result = check.end()
    assert kinds(result) == ["missing_bars", "empty_days", "outside_hours"]
    assert list(check.where("missing_bars")["at"]) == [START + 555 * MINUTE]
    assert len(check.where("empty_days")["at"]) == 4
    assert not check.where("outside_hours")["at"]
    assert check.where("outside_hours")["kept"] == 1


def test_more_than_twenty_places_are_counted_and_twenty_are_listed():
    check = PriceCheck(facts=CONTINUOUS, bar="1")
    for index in range(50):
        check.row(bar(START + index * 2 * MINUTE, index + 2))
    first = check.end()["findings"][0]
    assert first["count"] == 49
    assert first["more_places"] == 29
    assert len(first["places"]) == 20
    assert len(check.where("missing_bars")["at"]) == 49


def test_new_facts_do_not_change_an_earlier_result_or_retain_the_input():
    check = PriceCheck(facts=CONTINUOUS)
    row = bar(START, price=12.25)
    for index in range(100):
        row.update(time=START + index * MINUTE, line=index + 2)
        check.row(row)
    original = check.end()
    assert original["verdict"] == "clean"
    changed = check.end({"mintick": 1})
    assert changed["findings"][0]["count"] == 400
    assert changed["findings"][0]["places"][0]["line"] == 2
    assert check.end() == original
    assert check.end(None)["facts"]["mintick"] is None
    with pytest.raises(ValueError):
        check.row(row)


def test_readable_files_also_have_engine_diagnostics():
    check = PriceCheck()
    check.fault({"line": 2, "column": "time", "kind": "time_range", "engine": None})
    check.read(bar(START + DAY))
    check.row(bar(START, 3))
    finding = check.end()["findings"][0]
    assert finding["kind"] == "time_range"
    assert finding["engine"] == "bar[1].timestamp must be strictly increasing"


def test_not_a_price_or_volume_in_a_report():
    result = check_file("time,open,high,low,close,volume\n1735689600,73201,73202,73203,73200,74200")
    assert "impossible_bar" in kinds(result)
    for number in ("73201", "73202", "73203", "73200", "74200"):
        assert number not in json.dumps(result) + report_text(result)


def test_loads_alone():
    package = Path(__file__).parents[1] / "src" / "pineforge_data"
    subprocess.run(
        [
            sys.executable,
            "-IS",
            "-c",
            """import sys, types
package = sys.modules["pineforge_data"] = types.ModuleType("pineforge_data")
package.__path__ = [sys.argv[1]]
from pineforge_data.price_check import check_file
assert check_file(b"")["verdict"] == "stop"
assert not set(sys.modules).intersection({"socket", "ssl", "ctypes", "subprocess"})
assert all(name.startswith("pineforge_data.price_check") for name in sys.modules
           if name.startswith("pineforge_data."))
""",
            str(package),
        ],
        check=True,
    )
