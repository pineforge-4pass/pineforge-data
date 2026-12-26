"""The first bar of a day can be short, and then the distances don't tell how long a bar is."""

from __future__ import annotations

import shlex
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from pineforge_data.cli.check import main
from pineforge_data.price_check import Facts, check_file, report_text

NEW_YORK = ZoneInfo("America/New_York")
SHARES: Facts = {
    "timezone": "America/New_York", "session": "0930-1600:23456", "mintick": 0.01,
}


def _shares(first: date, days: int, hours: int, *, clock: str) -> str:
    """Bars cut at full hours of a clock; the first of a day is stamped at the opening."""
    lines = ["time,open,high,low,close,volume\n"]
    price = 5000
    for number in range(days):
        day = first + timedelta(number)
        if day.weekday() > 4:
            continue
        opens = datetime(day.year, day.month, day.day, 9, 30, tzinfo=NEW_YORK)
        closes = opens + timedelta(hours=6, minutes=30)
        stamps = [opens]
        base = opens.astimezone(UTC) if clock == "UTC" else opens
        cut = base.replace(hour=0, minute=0)
        while cut < closes:
            if cut > opens:
                stamps.append(cut)
            cut += timedelta(hours=hours)
        for stamp in stamps:
            last, price = price, price + (number * 7 + stamp.hour) % 13 - 6
            when = stamp.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            prices = (last, max(last, price) + 3, min(last, price) - 3, price)
            cells = ",".join(str(part / 100) for part in prices)
            lines.append(f"{when},{cells},{900 + price}\n")
    return "".join(lines)


@pytest.mark.parametrize("clock", ["UTC", "New York"])
@pytest.mark.parametrize("first", [date(2025, 1, 6), date(2025, 6, 2), date(2025, 2, 3)])
def test_four_hour_bars_of_shares_ask_for_their_length(first: date, clock: str) -> None:
    data = _shares(first, 90, 4, clock=clock)
    report = check_file(data, facts=SHARES)
    kinds = [finding["kind"] for finding in report["findings"]]
    assert kinds == ["bar_size_unclear"] and report["data"]["bar"] is None
    report = check_file(data, facts=SHARES, bar="240")
    assert report["verdict"] == "clean" and not report["findings"]
    assert report["data"]["bar"] == "240"


@pytest.mark.parametrize("clock", ["UTC", "New York"])
@pytest.mark.parametrize("hours", [1, 2])
def test_shorter_bars_of_shares_are_known_without_a_question(hours: int, clock: str) -> None:
    report = check_file(_shares(date(2025, 1, 6), 90, hours, clock=clock), facts=SHARES)
    assert report["data"]["bar"] == str(60 * hours)
    assert not report["findings"]


def test_the_command_says_how_to_give_the_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    data = _shares(date(2025, 1, 6), 60, 4, clock="UTC")
    Path("prices.csv").write_text(data, encoding="utf-8")
    command = "prices.csv --timezone America/New_York --session 0930-1600:23456 --mintick 0.01"
    assert main(shlex.split(command)) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1].startswith("If you know how long a bar is, name it with --bar, ")
    assert "\n".join(lines[:-1]) == report_text(check_file(data, facts=SHARES))
    assert main(shlex.split(command + " --bar 240")) == 0
    out = capsys.readouterr().out
    assert "bars of 240 minutes" in out and "Nothing was found." in out
    assert "name it with --bar" not in out
    assert "Most bars in this file begin 150 minutes apart, which is less than --bar 240." in out
