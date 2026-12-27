"""Massive goes on changing a bar after its end. Keep none that is still open to late trades."""

import asyncio
import json
import time
from email.utils import formatdate

import pytest

from pineforge_data.page import Refusal, provider

MINUTE = 60_000
DAY = 1440 * MINUTE
WEEK = 7 * DAY
JAN = 1735689600000
MONDAY = JAN + 5 * DAY
FRAMES = [("1m", MINUTE), ("5m", 5 * MINUTE), ("15m", 15 * MINUTE), ("1h", 60 * MINUTE)]


def _volume(opening, step, now):
    """Late trades come for 14 minutes. What was cancelled is out on the morning after, and
    behind a long weekend that morning is more than four days away."""
    if now < opening + step:
        return 1
    if now < opening + step + 14 * MINUTE:
        return 2
    return 3 if now < opening + 104 * 60 * MINUTE else 4


def _massive(monkeypatch, now, openings, step, *, header=True, status="OK"):
    """Massive as it answers at one moment: a bar is there from its first trade on."""
    monkeypatch.setattr(time, "time_ns", lambda: now * 1_000_000)

    async def request(method, url, headers, body):
        path = url.partition("?")[0].split("/")
        symbol, first, last = path[6], int(path[-2]), int(path[-1])
        rows = [dict(t=t, o=7, h=9, l=5, c=8, v=_volume(t, step, now))
                for t in openings if first <= t <= last and t <= now]
        page = dict(status=status, ticker=symbol, adjusted=not symbol.startswith("X:"),
                    results=rows, queryCount=len(rows), resultsCount=len(rows))
        date = {"date": formatdate(now / 1000, usegmt=True)} if header else {}
        return 200, date, json.dumps(page).encode()

    return provider("massive", request=request)


def _rows(data):
    lines = [line.split(",") for line in data.decode().splitlines()[1:]]
    return [(int(line[0]), int(line[5])) for line in lines]


@pytest.mark.parametrize("header,status", [(True, "OK"), (False, "OK"), (True, "DELAYED")])
@pytest.mark.parametrize("kind,symbol", [("stock", "XMPL"), ("spot", "X:ABCUSD")])
@pytest.mark.parametrize("age", [1, 14, 15])
def test_a_bar_counts_a_quarter_of_an_hour_after_its_end(
    monkeypatch, kind, symbol, header, status, age,
):
    opening = MONDAY + 60 * MINUTE
    proven = opening + MINUTE + age * MINUTE
    # Without a clock, or if the prices are late, only the opening of a later bar tells the time.
    now = proven if header and status == "OK" else proven + MINUTE
    source = _massive(
        monkeypatch, now, [MONDAY, opening, proven], MINUTE, header=header, status=status,
    )
    data, facts = asyncio.run(source.month(kind, symbol, "1m", MONDAY, MONDAY + DAY))
    assert _rows(data) == [(MONDAY, 3)] + ([(opening, 3)] if age == 15 else [])
    assert facts["covered_through_ms"] == proven - 15 * MINUTE
    assert facts["settled_through_ms"] == now - WEEK < MONDAY


@pytest.mark.parametrize("header", [True, False])
@pytest.mark.parametrize("frame,step", FRAMES)
def test_going_on_day_by_day_replaces_what_massive_has_changed(monkeypatch, frame, step, header):
    openings = range(MONDAY, MONDAY + 13 * DAY, step)
    kept, start = [], MONDAY
    for day, minute in ((0, 907), (1, 902), (3, 11), (8, 600), (9, 1), (12, 480)):
        now = MONDAY + day * DAY + minute * MINUTE
        source = _massive(monkeypatch, now, openings, step, header=header)
        data, facts = asyncio.run(source.month("stock", "XMPL", frame, start, MONDAY + 13 * DAY))
        kept = [row for row in kept if row[0] < start] + _rows(data)
        assert facts["settled_through_ms"] == (now - WEEK) // step * step
        start = max(MONDAY, facts["settled_through_ms"])
        assert facts["settled_through_ms"] <= facts["covered_through_ms"] <= now - 15 * MINUTE
        assert not start % step and not facts["covered_through_ms"] % step
        assert [at for at, _ in kept] == list(range(MONDAY, facts["covered_through_ms"], step))
        # Nothing that is still open to late trades, and behind the settled week nothing old.
        assert all(volume == _volume(at, step, now) >= 3 for at, volume in kept)
        assert all(volume == 4 for at, volume in kept if at < start)


@pytest.mark.parametrize("header", [True, False])
@pytest.mark.parametrize("frame,start,stop", [
    ("1m", MONDAY, MONDAY + DAY), ("1h", MONDAY, MONDAY + DAY), ("1d", JAN, JAN + 31 * DAY),
    ("1w", MONDAY, MONDAY + 21 * DAY), ("1M", JAN, JAN + 31 * DAY),
])
def test_a_range_is_settled_once_it_ended_a_week_ago(monkeypatch, frame, start, stop, header):
    step = dict(FRAMES).get(frame, DAY)

    def read(now):
        source = _massive(monkeypatch, now, range(start, stop + DAY, step), step, header=header)
        _, facts = asyncio.run(source.month("spot", "X:ABCUSD", frame, start, stop))
        return facts["covered_through_ms"], facts["settled_through_ms"]

    assert read(stop + WEEK) == (stop, stop)
    covered, settled = read(stop + WEEK - 1000)
    assert covered == stop and settled < stop
    width = {"1w": WEEK, "1M": stop - start}.get(frame, step)
    assert settled == stop - width


@pytest.mark.parametrize("frame,step", FRAMES)
def test_on_the_first_of_a_month_the_settled_moment_is_a_week_ago(monkeypatch, frame, step):
    now = JAN + 607 * MINUTE
    source = _massive(monkeypatch, now, range(JAN - DAY, now + 1, step), step)
    _, facts = asyncio.run(source.month("spot", "X:ABCUSD", frame, JAN, JAN + 31 * DAY))
    assert facts["from_ms"] == JAN
    assert facts["covered_through_ms"] == (now - 15 * MINUTE) // step * step
    assert facts["settled_through_ms"] == (now - WEEK) // step * step < JAN


@pytest.mark.parametrize("header", [True, False])
def test_a_range_with_no_bar_old_enough_asks_to_wait(monkeypatch, header):
    end = MONDAY + 60 * MINUTE
    now = end + 14 * MINUTE
    source = _massive(monkeypatch, now, range(MONDAY, now, MINUTE), MINUTE, header=header)
    with pytest.raises(Refusal) as error:
        asyncio.run(source.month("stock", "XMPL", "1m", end - MINUTE, end))
    assert error.value.code == "delayed"
