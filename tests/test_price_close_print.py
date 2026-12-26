"""Daily closing prints follow the hours that actually traded."""

from datetime import datetime

from pineforge_data.price_check import Facts, PriceCheck


def _ms(stamp: str) -> int:
    return int(datetime.fromisoformat(stamp).timestamp() * 1000)


def _daily(facts: Facts, *stamps: str) -> PriceCheck:
    check = PriceCheck(facts=facts, bar="D")
    for line, stamp in enumerate(stamps, 2):
        check.row({
            "line": line, "time": _ms(stamp), "open": 10, "high": 12, "low": 9, "close": 11,
            "volume": 31,
        })
    return check


def test_only_the_short_day_has_a_close_in_a_round_the_clock_market() -> None:
    facts: Facts = {
        "timezone": "Etc/UTC", "session": "24x7", "mintick": 1,
        "session_corrections": [(20250106, "0000-1700")],
    }
    close = "2025-01-06T17:00:00Z"
    check = _daily(facts, close, "2025-01-07T17:00:00Z")
    findings = check.end()["findings"]
    assert [item["kind"] for item in findings] == ["outside_hours"]
    assert (findings[0]["count"], findings[0]["of"]) == (1, 2)
    assert findings[0]["places"] == [{"line": 2, "from": close, "to": close, "count": 1}]
    outside = check.where("outside_hours")
    assert outside["kept"] == 1
    assert not outside["at"] and not outside["day"]


def test_only_the_holiday_with_trading_hours_has_a_closing_print() -> None:
    facts: Facts = {
        "timezone": "America/New_York", "session": "0930-1600",
        "session_holidays": [20250106, 20250107],
        "session_corrections": [(20250106, "0930-1300")],
    }
    closed_day = "2025-01-07T21:00:00Z"
    check = _daily(facts, "2025-01-06T18:00:00Z", closed_day)
    findings = check.end()["findings"]
    assert [(item["kind"], item["count"]) for item in findings] == [("outside_hours", 2)]
    outside = check.where("outside_hours")
    assert outside["kept"] == 1
    assert list(outside["at"]) == [_ms(closed_day)]


def test_neither_a_replaced_close_nor_a_new_opening_is_a_closing_print() -> None:
    facts: Facts = {
        "timezone": "UTC", "session": "0900-1600",
        "session_corrections": [(20250106, "0900-1800"), (20250107, "0900-1600,1600-1800")],
    }
    check = _daily(facts, "2025-01-06T16:00:00Z", "2025-01-07T16:00:00Z")
    assert check.end()["findings"] == []
    assert check.where("outside_hours")["kept"] == 0


def test_a_late_sunday_open_leaves_the_saturday_close_at_midnight() -> None:
    facts: Facts = {
        "timezone": "UTC", "session": "24x7",
        "session_corrections": [(20250105, "0100-2400")],
    }
    check = _daily(facts, "2025-01-05T00:00:00Z", "2025-01-06T00:00:00Z")
    findings = check.end()["findings"]
    assert [(item["kind"], item["count"]) for item in findings] == [("outside_hours", 1)]
    assert findings[0]["places"][0]["line"] == 2
    assert check.where("outside_hours")["kept"] == 1
