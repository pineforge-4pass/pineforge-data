"""Tokyo's 09:00 bar on the four-hour UTC grid covers both sides of lunch."""

from datetime import UTC, datetime, timedelta

from pineforge_data.price_check import Finding, PriceCheck

UTC_OPENINGS = [
    datetime(2025, 1, day, hour, tzinfo=UTC) for day in (7, 8, 9) for hour in (0, 4)
]


def _clock_findings(stamps: list[datetime]) -> list[Finding]:
    check = PriceCheck(
        facts={"timezone": "Asia/Tokyo", "session": "0900-1130,1230-1530"},
        bar="240",
    )
    for line, stamp in enumerate(stamps, 2):
        check.row({
            "line": line, "time": int(stamp.timestamp()) * 1000,
            "open": 10, "high": 12, "low": 9, "close": 11, "volume": 3,
        })
    report = check.end()
    assert report["data"]["rows"] == len(stamps)
    return [
        item for item in report["findings"]
        if item["kind"] in {"other_time_zone", "closing_times", "no_summer_time"}
    ]


def test_a_bar_spanning_lunch_keeps_the_correct_utc_clock() -> None:
    assert _clock_findings(UTC_OPENINGS) == []


def test_four_hours_late_returns_to_the_original_utc_openings() -> None:
    late = [opening + timedelta(minutes=240) for opening in UTC_OPENINGS]
    clock, = _clock_findings(late)
    assert clock["kind"] == "closing_times"
    assert not clock.get("no_rule")
    assert clock["count"] == clock["of"] == clock["values"]["openings_moved"] == len(late)
    assert clock["values"]["either_way"] is True
