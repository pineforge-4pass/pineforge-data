"""Distinguish nearby daily closes from twelve-hour bars."""

import pytest

from pineforge_data.price_check import Facts, check_file

HOURS: Facts = {
    "timezone": "America/New_York", "session": "0330-2030", "mintick": 1,
    "session_corrections": [(20250205, "0500-0615,0700-0830")],
}
CLOSES = ["2025-02-05T01:30:00Z", "2025-02-05T13:30:00Z"]


def _prices(stamps: list[str], descending: bool = False) -> str:
    rows = [f"{stamp},31,35,30,32,18\n" for stamp in stamps]
    if descending:
        rows.reverse()
    return "timestamp,open,high,low,close,volume\n" + "".join(rows)


@pytest.mark.parametrize("descending", [False, True])
def test_two_local_trading_days_can_close_on_one_utc_date(descending: bool) -> None:
    report = check_file(_prices(CLOSES, descending), facts=HOURS, bar="D")
    assert report["data"]["first"] == "2025-02-04T08:30:00Z"
    assert report["data"]["last"] == "2025-02-05T10:00:00Z"
    assert [(item["kind"], item["values"]) for item in report["findings"]] == [
        ("days_moved", {"stand": "close"}),
    ]


@pytest.mark.parametrize("descending", [False, True])
def test_a_short_day_does_not_hide_the_next_unfinished_day(descending: bool) -> None:
    prices = _prices([*CLOSES, "2025-02-07T01:15:00Z"], descending)
    report = check_file(prices, facts=HOURS, bar="D")
    assert report["data"]["last"] == "2025-02-06T08:30:00Z"
    assert [item["kind"] for item in report["findings"]] == ["last_bar", "days_moved"]
    assert report["findings"][0]["places"][0]["line"] == (2 if descending else 4)


@pytest.mark.parametrize("bar", [None, "720"])
def test_twelve_hour_bars_keep_their_times_even_at_both_closes(bar: str | None) -> None:
    report = check_file(_prices(CLOSES), facts=HOURS, bar=bar)
    assert report["data"]["bar"] == "720"
    assert [report["data"]["first"], report["data"]["last"]] == CLOSES
    assert not any(item["kind"] == "days_moved" for item in report["findings"])


@pytest.mark.parametrize("change", [
    pytest.param({"session_corrections": [(20250206, "0500-0830")]}, id="different-date"),
    pytest.param({"session_corrections": [(20250205, "0500-0830,0900-1000")]}, id="break"),
    pytest.param({"session": "0330-2100:3|0330-2030:2456"}, id="other-weekday-close"),
])
def test_daily_size_alone_does_not_prove_a_pair_of_closes(change: Facts) -> None:
    report = check_file(_prices(CLOSES), facts={**HOURS, **change}, bar="D")
    assert [report["data"]["first"], report["data"]["last"]] == CLOSES
    assert not any(item["kind"] == "days_moved" for item in report["findings"])


@pytest.mark.parametrize(("correction", "extra"), [
    pytest.param((20250108, "0400-0800"), ["2025-01-08T20:00:00Z"], id="same-day"),
    pytest.param((20241239, "0400-0800"), [], id="impossible-date"),
    pytest.param((20250108, "0400-0760"), [], id="impossible-minute"),
])
def test_invalid_daily_evidence_does_not_move_a_bar(correction, extra) -> None:
    stamps = ["2025-01-07T20:00:00Z", "2025-01-08T08:00:00Z", *extra]
    facts: Facts = {
        "timezone": "UTC", "session": "0400-2000", "session_corrections": [correction],
    }
    report = check_file(_prices(stamps), facts=facts, bar="D")
    assert report["data"]["first"] == stamps[0]
    assert report["data"]["last"] == stamps[-1]
    assert not {"doubles", "days_moved"}.intersection(item["kind"] for item in report["findings"])
