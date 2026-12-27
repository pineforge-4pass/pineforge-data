"""The caller's clock alone cannot prove that a requested bar has ended."""

import asyncio
import json
import time
from email.utils import formatdate
from unittest.mock import AsyncMock

import pytest

from pineforge_data.page import Refusal, provider

MINUTE = 60_000
QUARTER = 15 * MINUTE  # late trades still change a bar for this long
DAY = 1440 * MINUTE
WEEK = 7 * DAY
JAN = 1735689600000
MONDAY = JAN + 5 * DAY


def _reply(symbol, date, *times, **extra):
    rows = [dict(t=t, o=7, h=13, l=6, c=8, v=21) for t in times]
    page = dict(status="OK", ticker=symbol, adjusted=not symbol.startswith("X:"),
                results=rows, queryCount=len(rows), resultsCount=len(rows))
    page.update(extra)
    headers = {"date": formatdate(date / 1000, usegmt=True)} if date is not None else {}
    return 200, headers, json.dumps(page).encode()


@pytest.mark.parametrize("kind,symbol,frame,start,step", [
    (kind, symbol, f"{n}m" if n < 60 else "1h", MONDAY, n * MINUTE)
    for kind, symbol in [("stock", "XMPL"), ("spot", "X:ABCUSD")] for n in (1, 5, 15, 60)
] + [
    ("spot", "X:ABCUSD", "1d", MONDAY, DAY),
    ("spot", "X:ABCUSD", "1w", MONDAY, 7 * DAY),
    ("spot", "X:ABCUSD", "1M", JAN, 31 * DAY),
])
@pytest.mark.parametrize("traded", [True, False])
def test_source_clock_closes_the_bar(monkeypatch, kind, symbol, frame, start, step, traded):
    end = start + step
    monkeypatch.setattr(time, "time_ns", lambda: (end + QUARTER + 90_000) * 1_000_000)

    def read(date):
        pages = [_reply(symbol, date, *([start] if traded else []))]
        if step > 28 * DAY:
            pages.append(_reply(symbol, date))
        source = provider("massive", request=AsyncMock(side_effect=pages))
        return asyncio.run(source.month(kind, symbol, frame, start, end))

    for early in (end - 30_000, end + QUARTER - 1000):
        with pytest.raises(Refusal) as error:
            read(early)
        assert error.value.code == "delayed"
    data, facts = read(end + QUARTER)
    assert facts["covered_through_ms"] == end
    assert facts["settled_through_ms"] == start + (end + QUARTER - WEEK - start) // step * step
    assert data.splitlines()[1:] == ([f"{start},7,13,6,8,21".encode()] if traded else [])
    assert facts["gaps"] == ([] if traded else [[start, end]])


@pytest.mark.parametrize("early_page", [0, 1])
def test_earlier_clock_on_either_page_cuts_rows_and_gaps(monkeypatch, early_page):
    end = MONDAY + 4 * MINUTE
    now = end + QUARTER
    monkeypatch.setattr(time, "time_ns", lambda: now * 1_000_000)
    dates = [now, now]
    dates[early_page] -= 90_000
    path = "https://api.massive.com/v2/aggs/ticker/XMPL/range/1/minute"
    request = AsyncMock(side_effect=[
        _reply("XMPL", dates[0], MONDAY, MONDAY + 2 * MINUTE,
               next_url=f"{path}/{end - MINUTE}/{end - 1}?cursor=again"),
        _reply("XMPL", dates[1], end - MINUTE),
    ])
    source = provider("massive", request=request)
    data, facts = asyncio.run(source.month("stock", "XMPL", "1m", MONDAY, end))
    assert data.splitlines()[1:] == [f"{MONDAY},7,13,6,8,21".encode()]
    assert request.await_count == 2
    assert facts["gaps"] == [[MONDAY + MINUTE, MONDAY + 2 * MINUTE]]
    assert facts["covered_through_ms"] == MONDAY + 2 * MINUTE
    assert facts["settled_through_ms"] == MONDAY + 2 * MINUTE + QUARTER - WEEK


@pytest.mark.parametrize("age", [DAY - 1, DAY])
def test_delayed_last_bar_ages_by_the_caller_clock(monkeypatch, age):
    end = MONDAY + 3 * MINUTE
    monkeypatch.setattr(time, "time_ns", lambda: (end + age) * 1_000_000)
    reply = _reply("XMPL", end + DAY - 90_000, MONDAY, end - MINUTE, status="DELAYED")
    source = provider("massive", request=AsyncMock(return_value=reply))
    data, facts = asyncio.run(source.month("stock", "XMPL", "1m", MONDAY, end))
    expected = [f"{MONDAY},7,13,6,8,21".encode()]
    if age == DAY:
        expected.append(f"{end - MINUTE},7,13,6,8,21".encode())
    assert data.splitlines()[1:] == expected
    assert facts["covered_through_ms"] == (end if age == DAY else end - MINUTE)
    # The source's own clock stands 90 seconds before a day behind the end.
    assert facts["settled_through_ms"] == end + DAY - 2 * MINUTE - WEEK
    assert facts["rows"] == len(expected)
    assert facts["gaps"] == [[MONDAY + MINUTE, end - MINUTE]]


@pytest.mark.parametrize("headers", [{}, {"date": "not a date"}, {"date": "123"}])
@pytest.mark.parametrize("status", ["OK", "DELAYED"])
def test_no_source_clock_keeps_a_quarter_behind_the_last_opening(monkeypatch, headers, status):
    end = MONDAY + DAY + 2 * MINUTE
    monkeypatch.setattr(time, "time_ns", lambda: end * 1_000_000)
    _, _, body = _reply("XMPL", None, MONDAY, end - MINUTE, status=status)
    request = AsyncMock(return_value=(200, headers, body))
    data, facts = asyncio.run(provider("massive", request=request).month(
        "stock", "XMPL", "1m", MONDAY, end))
    assert data.splitlines()[1:] == [f"{MONDAY},7,13,6,8,21".encode()]
    assert facts["gaps"] == [[MONDAY + MINUTE, end - MINUTE - QUARTER]]
    assert facts["covered_through_ms"] == end - MINUTE - QUARTER
    assert facts["settled_through_ms"] == end - WEEK


def test_no_date_and_no_completed_period(monkeypatch):
    end = MONDAY + DAY
    monkeypatch.setattr(time, "time_ns", lambda: end * 1_000_000)
    request = AsyncMock(return_value=_reply("XMPL", None, MONDAY))
    with pytest.raises(Refusal) as error:
        asyncio.run(provider("massive", request=request).month("stock", "XMPL", "1m", MONDAY, end))
    assert error.value.code == "delayed"
