"""The bars beside a break can be neighbours in the file several trading days apart."""

import pytest

from pineforge_data.price_check import Finding, check_file

EARLY = (8, 9, 10)
ON_TIME = (9, 10, 11)


def _findings(
    monday: tuple[int, ...], thursday: tuple[int, ...], holidays: tuple[int, ...] = (),
) -> list[Finding]:
    prices = "timestamp,open,high,low,close,volume\n" + "".join(
        f"{day}T{hour:02}:00Z,10,12,9,11,3\n"
        for day, hours in (("2025-01-06", monday), ("2025-01-09", thursday))
        for hour in hours
    )
    report = check_file(
        prices, bar="60",
        facts={"timezone": "UTC", "session": "0900-1200", "session_holidays": holidays},
    )
    assert report["data"]["rows"] == len(monday) + len(thursday)
    return report["findings"]


@pytest.mark.parametrize("holidays", [(), (20250107,), (20250107, 20250108)])
def test_the_same_break_proves_an_hour_shift_with_or_without_named_days_off(
    holidays: tuple[int, ...],
) -> None:
    findings = _findings(EARLY, EARLY, holidays)
    assert findings[0]["kind"] == "other_time_zone", findings
    clock = findings[0]
    assert not clock.get("no_rule")
    assert (clock["count"], clock["of"]) == (6, 6)
    assert clock["values"]["move_minutes"] == 60
    assert clock["values"]["openings_now"] == 4
    assert clock["values"]["openings_moved"] == 6
    assert clock["places"] == [{
        "line": 2, "from": "2025-01-06T08:00:00Z", "to": "2025-01-09T10:00:00Z", "count": 6,
    }]


def test_on_time_bars_leave_only_the_unobserved_trading_days() -> None:
    gap, = _findings(ON_TIME, ON_TIME)
    assert (gap["kind"], gap["count"], gap["of"]) == ("empty_days", 2, 4)
    assert gap["places"] == [{
        "line": 5, "from": "2025-01-07T09:00:00Z", "to": "2025-01-08T11:00:00Z", "count": 2,
    }]
    assert _findings(ON_TIME, ON_TIME, (20250107, 20250108)) == []


def test_without_mondays_last_opening_the_gap_cannot_prove_a_shift() -> None:
    findings = _findings(EARLY[:-1], EARLY)
    assert [item["kind"] for item in findings] == ["missing_bars", "empty_days", "outside_hours"]
    assert findings[0]["places"] == [{
        "line": 4, "from": "2025-01-06T10:00:00Z", "to": "2025-01-06T11:00:00Z", "count": 2,
    }]
