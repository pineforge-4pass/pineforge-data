"""A later trade proves completion even if the last page is empty."""

import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest

from pineforge_data.page import Refusal, provider

MINUTE = 60000
DAY = 1440 * MINUTE
WEEK = 7 * DAY
START = 1736121600000  # Monday


def reply(*times, **extra):
    rows = [dict(t=t, o=7, h=9, l=4, c=8, v=5) for t in times]
    body = dict(status="OK", ticker="X:ABCUSD", adjusted=False, queryCount=len(rows),
                resultsCount=len(rows), results=rows)
    body.update(extra)
    return 200, {}, json.dumps(body).encode()


def read(monkeypatch, pages, end, now, frame="1m"):
    monkeypatch.setattr(time, "time_ns", lambda: now * 1000000)
    answers = iter(pages)

    def answer(method, url, headers, body):
        if url == "https://api.massive.com/v1/marketstatus/now":
            return 403, {}, b""
        return next(answers)

    request = AsyncMock(side_effect=answer)
    source = provider("massive", request=request)
    result = asyncio.run(source.month("spot", "X:ABCUSD", frame, START, end))
    assert request.await_count == len(pages) + int(now == end)
    return result


@pytest.mark.parametrize("status", ["OK", "DELAYED"])
def test_thin_pair_empty_continuation(monkeypatch, status):
    end = START + 12 * 60 * MINUTE
    last = START + 5 * 60 * MINUTE
    path = "https://api.massive.com/v2/aggs/ticker/X:ABCUSD/range/1/minute"
    pages = [reply(START, last, status=status, next_url=f"{path}/{last}/{end-1}?cursor=b"),
             reply(status=status)]
    data, facts = read(monkeypatch, pages, end, end)
    assert data.splitlines()[1:] == [f"{START},7,9,4,8,5".encode()]
    # Late trades change a bar for a quarter of an hour, and corrections for days.
    assert facts["covered_through_ms"] == last - 15 * MINUTE
    assert facts["settled_through_ms"] == end - WEEK
    assert facts["gaps"] == [[START + MINUTE, last - 15 * MINUTE]]


@pytest.mark.parametrize("times", [(), (START,)])
def test_old_trade_does_not_prove_a_quiet_tail(monkeypatch, times):
    end = START + 3 * DAY
    for now, cutoff in [(end, end - DAY), (end + 700 * DAY, end)]:
        data, facts = read(monkeypatch, [reply(*times)], end, now)
        assert facts["covered_through_ms"] == cutoff
        assert facts["settled_through_ms"] == min(cutoff, now - WEEK)
        assert facts["gaps"] == [[START + len(times) * MINUTE, cutoff]]
        assert len(data.splitlines()) == 1 + len(times)


def test_no_evidence_no_coverage(monkeypatch):
    end = START + 60 * MINUTE
    with pytest.raises(Refusal) as error:
        read(monkeypatch, [reply(START)], end, end)
    assert error.value.code == "delayed"
    assert str(error.value) == (
        "The bars you asked for are too new: late trades can still change them. "
        "Ask for a longer range, or again later."
    )


def test_last_day_does_not_complete_its_week(monkeypatch):
    end = START + 14 * DAY
    data, facts = read(monkeypatch, [reply(START, START + 6 * DAY, end - DAY)], end, end, "1w")
    assert data.splitlines()[1:] == [f"{START},7,9,4,8,10".encode()]
    assert facts["last_trade_day_ms"] == START + 6 * DAY
    assert facts["covered_through_ms"] == facts["settled_through_ms"] == START + 7 * DAY
