"""A clock shift needs evidence at breaks and a consistent grid over the whole file."""

from datetime import UTC, datetime, timedelta

import pytest

from pineforge_data.price_check import PriceCheck


def _report(
    openings: list[int], session: str = "0900-1400:1234567", zone: str = "UTC", bar: str = "60",
):
    check = PriceCheck(facts={"timezone": zone, "session": session}, bar=bar)
    for line, time in enumerate(openings, 2):
        check.row({
            "time": time, "line": line, "open": 10, "low": 8, "high": 11, "close": 9, "volume": 3,
        })
    return {item["kind"]: item for item in check.end()["findings"]}


def _days(count: int, minute: int) -> list[int]:
    start = datetime(2025, 1, 1, tzinfo=UTC)
    return [
        int((start + timedelta(days=day, hours=hour, minutes=minute)).timestamp()) * 1000
        for day in range(count) for hour in range(8, 13)
    ]


@pytest.mark.parametrize(
    ("days", "faults", "accepted"), [(20, 1, True), (20, 2, False), (19, 1, False)],
)
def test_one_in_a_hundred_can_miss_the_corrected_grid(days, faults, accepted):
    times = _days(days, 0)
    for position in range(faults):
        times[2 + position * 5] += 1
    findings = _report(times)
    clock = findings["other_time_zone"]
    assert bool(clock.get("no_rule")) is not accepted
    if accepted:
        values = clock["values"]
        assert values["move_minutes"] == 60
        assert values["openings_moved"] == len(times) - faults


def test_a_quarter_hour_shift_can_be_proved_by_two_sessions():
    findings = _report(_days(2, 45))
    assert findings["other_time_zone"]["values"]["move_minutes"] == 15


def test_a_hole_beside_one_of_two_breaks_does_not_hide_the_other():
    times = _days(3, 0)
    times.pop(5)
    findings = _report(times)
    assert findings["other_time_zone"]["values"]["move_minutes"] == 60


def test_an_invisible_hourly_pause_cannot_prove_a_shift_of_two_hour_bars():
    start = datetime(2025, 1, 8, 23, tzinfo=UTC)
    openings = [
        int((start + timedelta(days=day, hours=hour)).timestamp()) * 1000
        for day in range(2) for hour in range(0, 22, 2)
    ]
    findings = _report(openings, "1700-1600", "America/Chicago", "120")
    assert list(findings) == ["missing_bars"]
    assert findings["missing_bars"]["count"] == 1


def test_one_late_bar_at_every_weekend_is_not_one_percent_noise():
    start = datetime(2025, 1, 5, 23, tzinfo=UTC)
    openings = [
        int((start + timedelta(weeks=week, hours=hour)).timestamp()) * 1000
        for week in range(4) for hour in range(120)
    ]
    findings = _report(openings, "1700-1700", "America/New_York")
    assert "closing_times" in findings or "other_time_zone" in findings
    clock = findings.get("closing_times") or findings["other_time_zone"]
    assert clock["values"]["either_way"] is True
    assert clock["values"]["openings_moved"] == 480
    assert "One hour earlier" in clock["text"] or "one bar earlier" in clock["text"]


def test_a_full_year_of_two_hour_clock_cuts_has_only_its_interior_hole():
    start = datetime(2025, 1, 5, 22, tzinfo=UTC)
    openings = [
        int((start + timedelta(weeks=week, days=day, hours=hour)).timestamp()) * 1000
        for week in range(52) for day in range(5) for hour in range(0, 24, 2)
    ]
    missing = openings.pop(33)
    findings = _report(openings, "1700-1600", "America/Chicago", "120")
    assert list(findings) == ["missing_bars"]
    assert findings["missing_bars"]["count"] == 1
    assert findings["missing_bars"]["places"][0]["from"] == datetime.fromtimestamp(
        missing / 1000, UTC,
    ).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_a_clock_shift_can_leave_a_hole_next_to_a_break():
    times = _days(3, 0)
    times.pop(5)
    findings = _report(times)
    assert findings["other_time_zone"]["text"].endswith(
        "The gaps inside the trading hours stay as they are."
    )


def test_a_lunch_break_that_already_fits_does_not_hide_a_wrong_night():
    start = datetime(2025, 1, 6, 1, tzinfo=UTC)
    times = [
        int((start + timedelta(days=day, minutes=offset)).timestamp()) * 1000
        for day in range(5) for offset in (0, 60, 120, 210, 270, 330)
    ]
    findings = _report(times, "0900-1130,1230-1530", "Asia/Tokyo")
    assert findings["other_time_zone"]["values"]["move_minutes"] == -60
    assert findings["outside_hours"]["count"] == 5
    assert findings["other_time_zone"]["values"]["either_way"] is True
    assert "the last bar before each break is from after the close" in (
        findings["other_time_zone"]["text"]
    )
