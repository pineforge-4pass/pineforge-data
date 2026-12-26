"""A clock can hide behind an apparent gap or a single outside opening."""

from datetime import datetime

from pineforge_data.price_check import PriceCheck


def _check(zone: str, session: str, length: str, stamps: list[str]):
    check = PriceCheck(facts={
        "timezone": zone, "session": session, "mintick": 0.01,
        "session_holidays": [20241225, 20250101],
    }, bar=length)
    for line, stamp in enumerate(stamps, 2):
        check.row({
            "time": int(datetime.fromisoformat(stamp + "Z").timestamp()) * 1000, "line": line,
            "open": 10, "high": 12, "low": 9, "close": 11, "volume": 3,
        })
    return {item["kind"]: item for item in check.end()["findings"]}


def test_a_four_hour_bar_that_straddles_the_reopening_can_conceal_a_shift():
    stamps = [f"2025-01-10T{hour:02}:00" for hour in (1, 5, 9, 13, 17)] + ["2025-01-12T21:00"]
    findings = _check("America/New_York", "1700-1700", "240", stamps)
    clock = findings["other_time_zone"]
    assert clock["values"]["move_minutes"] == 60
    assert clock["values"]["openings_now"] == 0
    assert clock["values"]["openings_moved"] == 6
    assert clock["values"]["either_way"] is True
    assert clock["text"] == (
        "0 of 6 bars open when the market does. One hour later all 6 would, and nothing "
        "would be missing. Or the clock is right, the bars are cut at full hours, and only "
        "1 is missing. If so, say that the clock is right."
    )
    assert findings["missing_bars"]["count"] == 1
    proper = [f"2025-01-10T{hour:02}:00" for hour in (2, 6, 10, 14, 18)] + ["2025-01-12T22:00"]
    assert not _check("America/New_York", "1700-1700", "240", proper)


def test_a_single_opening_after_autumn_can_prove_a_clock_change():
    stamps = [f"2024-11-01T{hour}:30" for hour in range(15, 20)] + ["2024-11-04T13:30"]
    findings = _check("America/New_York", "0930-1600", "60", stamps)
    clock = findings["no_summer_time"]
    assert clock["count"] == 1 and not clock.get("no_rule")
    assert clock["values"] == {"openings_now": 5, "openings_moved": 6}
    assert clock["text"].endswith(
        "On 4 November 2024 the bar is an hour early; the rest opens with the market."
    )
    assert clock["places"][0]["from"] == "2024-11-04T13:30:00Z"
    assert findings["outside_hours"]["count"] == 1
    stamps[-1] = "2024-11-04T14:30"
    assert not _check("America/New_York", "0930-1600", "60", stamps)


def test_the_first_season_can_be_the_one_that_needs_moving():
    stamps = [f"2025-03-07T{hour:02}:00" for hour in (2, 6, 10, 14, 18)]
    stamps += ["2025-03-09T22:00", "2025-03-10T02:00", "2025-03-10T06:00"]
    findings = _check("America/Chicago", "1700-1600", "240", stamps)
    clock = findings["no_summer_time"]
    assert clock["count"] == 5 and not clock.get("no_rule")
    assert clock["places"][0]["to"] == "2025-03-07T18:00:00Z"


def test_a_clock_cut_that_touches_every_session_needs_no_shift():
    stamps = [f"2025-01-0{day}T{hour}:00" for day in (6, 7) for hour in (13, 15, 17, 19)]
    assert not _check("America/New_York", "0930-1600", "120", stamps)
    stamps.pop(-2)
    findings = _check("America/New_York", "0930-1600", "120", stamps)
    assert list(findings) == ["missing_bars"]
    assert findings["missing_bars"]["places"][0]["from"] == "2025-01-07T17:00:00Z"


def test_a_short_first_bar_followed_by_wall_hours_is_not_an_error():
    stamps = [
        f"2025-01-0{day}T{time}" for day in (6, 7, 8)
        for time in ("14:30", "15:00", "16:00", "17:00", "18:00", "19:00", "20:00")
    ]
    assert not _check("America/New_York", "0930-1600", "60", stamps)


def test_a_quiet_clock_cut_market_must_not_be_shifted_earlier():
    stamps = [f"2025-01-0{day}T{hour}:00" for day in (6, 7, 8, 9) for hour in (16, 20)]
    findings = _check("America/New_York", "0930-1600", "240", stamps)
    assert list(findings) == ["missing_bars"]
    assert findings["missing_bars"]["count"] == 3
    assert [place["from"] for place in findings["missing_bars"]["places"]] == [
        f"2025-01-0{day}T12:00:00Z" for day in (7, 8, 9)
    ]


def test_close_stamps_have_priority_over_a_half_hour_shift():
    stamps = [f"2025-01-0{day}T{hour}:00" for day in (6, 7, 8) for hour in range(15, 22)]
    findings = _check("America/New_York", "0930-1600", "60", stamps)
    assert "closing_times" in findings
    assert "other_time_zone" not in findings


def test_thin_sessions_still_show_an_hour_error_at_the_breaks():
    stamps = [
        f"2025-01-0{day}T{minute // 60:02}:{minute % 60:02}"
        for day in (6, 7, 8, 9)
        for minute in range(810, 1200) if minute % 3 != 1
    ]
    findings = _check("America/New_York", "0930-1600", "1", stamps)
    assert findings["other_time_zone"]["values"]["move_minutes"] == 60


def test_local_openings_written_as_utc_need_one_clock_with_two_offsets():
    stamps = [
        f"{day}T{hour:02}:30" for day in ("2025-03-06", "2025-03-07", "2025-03-10", "2025-03-11")
        for hour in range(9, 16)
    ]
    findings = _check("America/New_York", "0930-1600", "60", stamps)
    assert "no_summer_time" not in findings
    values = findings["other_time_zone"]["values"]
    assert (values["move_minutes"], values["move_minutes_summer"]) == (300, 240)
    assert values["openings_moved"] == len(stamps)
