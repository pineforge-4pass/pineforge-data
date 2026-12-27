"""Times at the end of each bar: which column has them, their form, and how long a bar is."""

from __future__ import annotations

import json
import shlex
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pineforge_data.cli.check import main
from pineforge_data.price_check import Report, check_file

START = datetime(2025, 1, 6, tzinfo=UTC)
Run = Callable[[str, int], str]


@pytest.fixture
def run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Run:
    """Everything that a person sees, the errors too."""
    monkeypatch.chdir(tmp_path)

    def invoke(options: str, status: int) -> str:
        code: int | str | None
        try:
            code = main(["prices.csv", *shlex.split(options)])
        except SystemExit as exc:
            code = exc.code
        out, err = capsys.readouterr()
        assert code == status, (options, out, err)
        return out + err

    return invoke


def _zoned(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _moments(at: datetime) -> str:
    """Milliseconds since 1970, one before the next bar begins, as many exchanges write an end."""
    return str(int(at.timestamp()) * 1000 - 1)


def _write(names: str, rows: Iterable[Iterable[str]]) -> None:
    Path("prices.csv").write_text(names + "\n" + "".join(",".join(row) + "\n" for row in rows))


def _prices(n: int) -> tuple[str, ...]:
    opening, close = (100 + step * 7 % 13 for step in (n, n + 1))
    return str(opening), str(max(opening, close) + 1), str(min(opening, close) - 1), str(close)


def _ends(minutes: int, form: Callable[[datetime], str], *, count: int = 60, name: str) -> None:
    ends = (START + timedelta(minutes=minutes * (n + 1)) for n in range(count))
    _write(f"{name},open,high,low,close",
           ((form(end), *_prices(n)) for n, end in enumerate(ends)))


def _both(count: int = 60) -> None:
    """Hourly bars with the beginning and the end of each, as an exchange's download has them."""
    hour = timedelta(hours=1)
    _write("open_time,open,high,low,close,volume,close_time", (
        (str(int((START + n * hour).timestamp()) * 1000), *_prices(n), "7",
         _moments(START + (n + 1) * hour))
        for n in range(count)
    ))


def _read(**answers: object) -> Report:
    return check_file(Path("prices.csv").read_text(), told=answers)


def test_openings_are_never_moved_as_if_they_were_ends(run: Run) -> None:
    """One bar early means that each decision knows a price before its time."""
    _both()
    assert "from 6 January 2025 00:00 to " in run("", 0)
    words = ("--closing 60 wasn't used: the column open_time gives the beginning of each bar. "
             "For the column with the ends say --column time=close_time as well.")
    for answer in ("--closing 60", "--closing 60 --column time=open_time",
                   "--closing 60 --column time=1"):
        said = run(answer, 0)
        assert "from 6 January 2025 00:00 to " in said and "earlier" not in said
        assert words in said.splitlines()
    said = run("--closing 60 --column time=close_time", 0)
    assert "from 6 January 2025 00:00 to " in said and "wasn't used" not in said


def test_a_program_that_names_a_closing_gets_the_openings_too(run: Run) -> None:
    _both()
    plain, moved = _read(), _read(closing="60")
    assert plain["data"]["first"] == moved["data"]["first"] == "2025-01-06T00:00:00Z"
    assert "closings_moved" not in [item["kind"] for item in moved["findings"]]
    assert "wasn't used: the column open_time" in run("--closing 60 --json", 0)


def test_openings_without_ends_beside_them_are_named_alone(run: Run) -> None:
    _ends(60, _zoned, name="open_time")
    said = run("--closing 60", 0)
    assert ("--closing 60 wasn't used: the column open_time gives the beginning of each bar."
            in said.splitlines())


@pytest.mark.parametrize("name", ["close_time", "time"])
@pytest.mark.parametrize("form", [
    _zoned, _moments,
    lambda at: _zoned(at - timedelta(seconds=1)),
    lambda at: f"{at - timedelta(milliseconds=1):%Y-%m-%dT%H:%M:%S.999Z}",
    lambda at: str(int(at.timestamp()) - 1),
], ids=["whole", "milliseconds", "last second", "last millisecond", "seconds"])
@pytest.mark.parametrize("minutes", [1, 60, 240])
def test_an_end_may_be_written_as_the_last_moment_of_its_bar(
    run: Run, name: str, form: Callable[[datetime], str], minutes: int
) -> None:
    _ends(minutes, form, name=name)
    report = _read(closing=str(minutes))
    assert report["data"]["first"] == "2025-01-06T00:00:00Z"
    assert report["data"]["bar"] == str(minutes)
    assert [item["kind"] for item in report["findings"]] == ["closings_moved", "no_volume"]


def test_bars_of_a_second_end_at_any_second(run: Run) -> None:
    ends = (START + timedelta(seconds=n + 50) for n in range(60))
    _write("close_time,open,high,low,close",
           ((_zoned(end), *_prices(n)) for n, end in enumerate(ends)))
    report = _read(closing="1S")
    assert report["data"]["first"] == "2025-01-06T00:00:49Z"
    assert "missing_bars" not in [item["kind"] for item in report["findings"]]


@pytest.mark.parametrize("name", ["close_time", "time"])
def test_days_at_their_last_millisecond_need_no_market(run: Run, name: str) -> None:
    _ends(1440, _moments, name=name)
    said = run("", 0)
    assert "60 bars of 1 day, from 6 January 2025 00:00 to 6 March 2025 00:00 UTC" in said
    assert "Say how long a bar is" not in said
    assert "from 6 January 2025 00:00 to " in run("--day-stamp end", 0)


@pytest.mark.parametrize(("minutes", "apart"), [(15, "15 minutes"), (60, "60 minutes"),
                                                (240, "240 minutes")])
def test_the_hint_names_the_length_that_the_file_shows(
    run: Run, minutes: int, apart: str
) -> None:
    _ends(minutes, _zoned, name="close_time")
    hint = ("The column close_time gives the end of each bar. Say how long a bar is. "
            f"Here the ends are {apart} apart: --closing {minutes}.")
    assert hint in run("", 1).splitlines()
    assert "from 6 January 2025 00:00 to " in run(f"--closing {minutes}", 0)


def test_the_hint_names_no_length_where_the_ends_lie_unevenly(run: Run) -> None:
    """Two bars a day, of four hours and of two and a half: neither distance is a length."""
    days = [START + timedelta(n) for n in range(30) if (START + timedelta(n)).weekday() < 5]
    ends = [day + timedelta(minutes=minute) for day in days for minute in (1110, 1260)]
    _write("close_time,open,high,low,close",
           ((_zoned(end), *_prices(n)) for n, end in enumerate(ends)))
    said = run("", 1)
    assert ("The column close_time gives the end of each bar. Say how long a bar is, "
            "for example --closing 60 for bars of 60 minutes.") in said.splitlines()


def test_a_closing_shorter_than_the_bars_is_refused(run: Run) -> None:
    """Three hours too late are as wrong as an hour too early."""
    _ends(240, _zoned, name="close_time")
    said = run("--closing 60", 2)
    assert "--closing 60: the bars in this file end 240 minutes apart. Say --closing 240, or " \
        "--bar 60 as well if each bar is only 60 minutes long" in said
    assert "from 6 January 2025 03:00 to " in run("--closing 60 --bar 60", 0)


def test_what_a_market_profile_holds_beside_its_facts_is_named(run: Run) -> None:
    _ends(60, _zoned, name="time")
    info = {"timezone": "UTC", "session": "24x7", "mintick": 1}
    profile = {"form": "pineforge-market/1", "name": "Made up", "days_off_until": "2026-12-31",
               "changes": [{"since": "2025-01-07", "syminfo": {"mintick": 0.5}}]}
    whole = {"profile": profile, "syminfo": info, "file": {"stamp": "close"}}
    Path("market.json").write_text(json.dumps(whole), encoding="utf-8")
    said = run("--facts market.json", 0)
    assert ("pineforge-check: passed over in market.json: file, profile.changes, "
            "profile.days_off_until") in said.splitlines()
    Path("market.json").write_text(json.dumps({"syminfo": info}), encoding="utf-8")
    assert "passed over" not in run("--facts market.json", 0)
