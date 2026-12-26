"""An unfinished day need not be the newest bar after joining files."""

from datetime import datetime

import pytest

from pineforge_data.price_check import Facts, Finding, PriceCheck, Row
from pineforge_data.price_check.reader import read_into

MARKET: Facts = {"timezone": "America/New_York", "session": "0930-1600", "mintick": 1}


def daily(first: int, *, unfinished: bool) -> str:
    last_hour = "16:15" if unfinished else "00:00"
    return (
        "timestamp,open,high,low,close,volume\n"
        f"2025-03-{first:02}T00:00Z,40,43,39,41,120\n"
        f"2025-03-{first + 1:02}T00:00Z,41,44,40,42,135\n"
        f"2025-03-{first + 2:02}T{last_hour}Z,42,45,41,43,117\n"
    )


def joined(first: str, second: str, *, restart: bool) -> tuple[Finding, list[Row]]:
    check = PriceCheck(facts=MARKET)
    rows: list[Row] = []

    def hear(row: Row, dated: bool) -> None:
        assert dated
        rows.append(row)

    before = read_into(check, first, facts=MARKET, hear=hear)
    above = 0 if restart else before.lines
    after = read_into(check, second, facts=MARKET, above=above, hear=hear)
    assert before.lines == after.lines == 4
    report = check.end()
    assert report["data"]["rows"] == len(rows) == 6
    assert report["data"]["last"] == "2025-03-12T13:30:00Z"
    (last,) = (item for item in report["findings"] if item["kind"] == "last_bar")
    assert (last["grade"], last["count"], last["values"]) == ("look", 1, {})
    assert all("no_rule" not in item for item in report["findings"] if item is not last)
    return last, rows


@pytest.mark.parametrize("restart", [False, True], ids=["continued", "restarted"])
def test_earlier_unfinished_day_keeps_the_finding_but_not_the_rule(restart: bool) -> None:
    last, rows = joined(daily(5, unfinished=True), daily(10, unfinished=False), restart=restart)
    assert last["places"] == [{"line": 4, "from": None, "to": None, "count": 1}]
    assert rows[2]["line"] == 4
    assert rows[-1]["line"] == (4 if restart else 8)
    assert rows[2]["time"] == int(datetime.fromisoformat("2025-03-07T14:30Z").timestamp() * 1000)
    assert rows[2]["time"] < rows[-1]["time"]
    assert last.get("no_rule") is True


@pytest.mark.parametrize("restart", [False, True], ids=["continued", "restarted"])
@pytest.mark.parametrize("newest_first", [False, True], ids=["older-first", "newer-first"])
def test_unfinished_day_is_still_the_newest_opening(restart: bool, newest_first: bool) -> None:
    older, newer = daily(5, unfinished=False), daily(10, unfinished=True)
    first, second = (newer, older) if newest_first else (older, newer)
    last, rows = joined(first, second, restart=restart)
    line = 4 if restart or newest_first else 8
    assert last["places"] == [{"line": line, "from": None, "to": None, "count": 1}]
    newest = max(rows, key=lambda row: row["time"])
    assert newest["line"] == line
    assert newest["time"] == int(datetime.fromisoformat("2025-03-12T13:30Z").timestamp() * 1000)
    assert "no_rule" not in last
