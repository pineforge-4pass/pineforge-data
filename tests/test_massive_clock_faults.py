"""An unavailable market clock leaves the last trade as the witness."""

import asyncio
import json
import time
from unittest.mock import AsyncMock, call

import pytest

from pineforge_data.page import Refusal, provider

MINUTE = 60_000
START = 1736164800000  # 2025-01-06 12:00 UTC
END = START + 120 * MINUTE  # The caller's wall clock is fast.
CLOCK = call("GET", "https://api.massive.com/v1/marketstatus/now", {}, None)


def prices(kind, symbol):
    # The last bar is only half full at 12:30:30. Its opening proves 12:15,
    # so 12:14 can be saved and 12:15 itself must wait.
    rows = [dict(t=START + i * MINUTE, o=7, h=9, l=4, c=8, v=5) for i in (14, 15, 30)]
    page = dict(status="OK", ticker=symbol, adjusted=kind == "stock",
                queryCount=len(rows), resultsCount=len(rows), results=rows)
    return 200, {}, json.dumps(page).encode()


def status(**fields):
    # Neither a Date on the status response nor another field is serverTime.
    headers = {"date": "Mon, 06 Jan 2025 13:00:00 GMT"}
    return 200, headers, json.dumps(dict(time="2025-01-06T13:00:00Z", **fields)).encode()


@pytest.mark.parametrize("kind,symbol", [("stock", "XMPL"), ("spot", "X:ABCUSD")])
@pytest.mark.parametrize("fault", [
    (403, {}, b""), (404, {}, b""), (503, {}, b""), TimeoutError(),
    AssertionError("unexpected address"), Refusal("plan"), (200, {}, b"{"),
    (200, {}, b"[]"), status(), status(serverTime="2025-01-06T13:00:00"),
    status(serverTime="2025-02-29T13:00:00Z"), status(serverTime="2010-01-06T13:00:00Z"),
    status(serverTime="2040-01-06T13:00:00Z"), status(serverTime=END),
    status(serverTime="1" * 1_000_000),
], ids=["403", "404", "503", "timeout", "address", "refusal", "cut", "array", "missing",
        "no-zone", "bad-date", "years-before", "years-after", "number", "million"])
def test_unusable_clock_preserves_trade_witness(monkeypatch, kind, symbol, fault):
    monkeypatch.setattr(time, "time_ns", lambda: END * 1_000_000)
    request = AsyncMock(side_effect=[prices(kind, symbol), fault])
    source = provider("massive", request=request)
    data, facts = asyncio.run(source.month(kind, symbol, "1m", START, END))
    assert request.await_args_list[1:] == [CLOCK]
    assert facts["covered_through_ms"] == START + 15 * MINUTE
    assert facts["settled_through_ms"] == END - 7 * 1440 * MINUTE
    assert data.splitlines()[1:] == [f"{START + 14 * MINUTE},7,9,4,8,5".encode()]


def test_clock_rate_limit_then_retry(monkeypatch):
    monkeypatch.setattr(time, "time_ns", lambda: END * 1_000_000)
    page = prices("stock", "XMPL")
    request = AsyncMock(side_effect=[
        page, (429, {"retry-after": "73"}, b""),
        page, status(serverTime="2025-01-06T12:31:43Z"),
    ])
    source = provider("massive", request=request)
    args = ("stock", "XMPL", "1m", START, END)
    with pytest.raises(Refusal) as error:
        asyncio.run(source.month(*args))
    assert error.value.code == "rate_limit"
    assert error.value.wait_until_ms == END + 73_000
    assert error.value.per_minute == 5
    assert request.await_args_list[1:] == [CLOCK]

    monkeypatch.setattr(time, "time_ns", lambda: END * 1_000_000 + 73_000_000_000)
    data, facts = asyncio.run(source.month(*args))
    assert request.await_args_list[2:] == [request.await_args_list[0], CLOCK]
    assert facts["covered_through_ms"] == START + 16 * MINUTE
    assert data.splitlines()[1:] == [
        f"{START + i * MINUTE},7,9,4,8,5".encode() for i in (14, 15)
    ]
