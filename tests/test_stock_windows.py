"""Check stock scan boundaries with invented, paginated replies."""

import asyncio
import json
import time
from email.utils import formatdate
from unittest.mock import AsyncMock

import pytest

from pineforge_data.download._request import Reply, Request
from pineforge_data.page import Refusal, provider

MINUTE = 60_000
DAY = 1440 * MINUTE
START = 1_735_689_600_000
STOP = START + DAY
STOCK = ("stock", "Zvx.b", "1m")
CURSOR_START = START + 10 * MINUTE


def _more(start: int = CURSOR_START) -> str:
    path = "https://api.massive.com/v2/aggs/ticker/Zvx.b/range/1/minute"
    return f"{path}/{start}/{STOP - 1}?cursor=more"


def _page(*times: int, **fields: object) -> Reply:
    rows = [{"t": at, "o": 5, "h": 8, "l": 4, "c": 6, "v": 12} for at in times]
    page = {
        "status": "OK", "ticker": STOCK[1], "adjusted": True, "results": rows,
        "queryCount": len(rows), "resultsCount": len(rows), **fields,
    }
    return 200, {}, json.dumps(page).encode()


def _timeless(prices: AsyncMock) -> Request:
    """Refuse the question for the time, so that only the prices tell how late it is."""
    async def request(method: str, url: str, headers: dict[str, str], body: bytes | None) -> Reply:
        if url.endswith("/v1/marketstatus/now"):
            return 403, {}, b""
        reply: Reply = await prices(method, url, headers, body)
        return reply

    return request


@pytest.mark.parametrize("pages", [
    pytest.param([_page(START - 2 * MINUTE, START)], id="old-and-current"),
    pytest.param([_page(STOP + MINUTE)], id="past-the-end"),
    pytest.param([_page(START, next_url=_more()), _page(START - DAY)], id="old-second-page"),
    pytest.param([_page(START, next_url=_more()), _page(START + MINUTE)], id="before-cursor"),
])
def test_bars_far_outside_the_requested_page_are_not_padding(pages: list[Reply]) -> None:
    request = AsyncMock(side_effect=pages)
    source = provider("massive", request=request)
    with pytest.raises(Refusal) as error:
        asyncio.run(source.month(*STOCK, START, STOP))
    assert error.value.code == "quality"
    assert request.await_count == len(pages)


def test_a_bar_straddling_the_cursor_is_still_inside_the_window() -> None:
    request = AsyncMock(side_effect=[
        _page(START, next_url=_more(CURSOR_START + 1)), _page(CURSOR_START, STOP),
    ])
    source = provider("massive", request=request)
    _, facts = asyncio.run(source.month(*STOCK, START, STOP))
    assert facts["last_ms"] == CURSOR_START
    assert facts["gaps"] == [[START + MINUTE, CURSOR_START], [CURSOR_START + MINUTE, STOP]]


def test_adjacent_hourly_bars_are_clipped_not_counted_as_trades() -> None:
    hour = 60 * MINUTE
    request = AsyncMock(return_value=_page(START - hour, START, STOP - hour, STOP))
    source = provider("massive", request=request)
    data, facts = asyncio.run(source.month(*STOCK[:2], "1h", START, STOP))
    assert data.splitlines()[1:] == [
        f"{START},5,8,4,6,12".encode(), f"{STOP - hour},5,8,4,6,12".encode(),
    ]
    assert facts["gaps"] == [[START + hour, STOP - hour]]


@pytest.mark.parametrize("pages", [
    pytest.param([_page(START, status="DELAYED", next_url=_more()), _page(STOP - MINUTE)],
                 id="delayed-first-page"),
    pytest.param([_page(START, next_url=_more()), _page(STOP - MINUTE, status="DELAYED")],
                 id="delayed-last-page"),
])
def test_any_delayed_page_cuts_coverage_at_the_last_safe_minute(
    monkeypatch: pytest.MonkeyPatch, pages: list[Reply],
) -> None:
    monkeypatch.setattr(time, "time_ns", lambda: (STOP + DAY - 1) * 1_000_000)
    source = provider("massive", request=_timeless(AsyncMock(side_effect=pages)))
    data, facts = asyncio.run(source.month(*STOCK, START, STOP))
    assert data.splitlines()[1:] == [f"{START},5,8,4,6,12".encode()]
    assert facts["last_ms"] == START and facts["rows"] == 1
    assert facts["gaps"] == [[START + MINUTE, STOP - MINUTE]]
    assert facts["covered_through_ms"] == STOP - MINUTE
    assert facts["settled_through_ms"] == STOP - MINUTE - 6 * DAY


@pytest.mark.parametrize("kind,symbol,frame,width", [
    ("stock", "Zvx.b", "1m", MINUTE), ("spot", "X:ABCUSD", "1m", MINUTE),
    ("stock", "Zvx.b", "1h", 60 * MINUTE), ("spot", "X:ABCUSD", "1d", DAY),
    ("spot", "X:ABCUSD", "1w", 7 * DAY),
])
def test_delayed_resume_stops_at_a_complete_bar(monkeypatch, kind, symbol, frame, width):
    start = START + 5 * DAY  # Monday
    end = start + 2 * width + (DAY if width < DAY else 0)
    now = end if frame == "1w" else start + width + DAY + width // 2
    monkeypatch.setattr(time, "time_ns", lambda: now * 1_000_000)
    page = _page(start, start + width, ticker=symbol, adjusted=kind == "stock", status="DELAYED")
    source = provider("massive", request=AsyncMock(return_value=page))
    data, facts = asyncio.run(source.month(kind, symbol, frame, start, end))
    assert data.splitlines()[1:] == [f"{start},5,8,4,6,12".encode()]
    assert facts["to_ms"] == end and facts["gaps"] == []
    assert facts["covered_through_ms"] == start + width
    assert facts["settled_through_ms"] == start + (now - 7 * DAY - start) // width * width
    assert facts["rows"] == 1 and facts["last_ms"] == start
    if frame == "1w":
        assert facts["last_trade_day_ms"] == start


@pytest.mark.parametrize("frame,days", [("1m", 1), ("1d", 1), ("1w", 7), ("1M", 31)])
def test_no_period_old_enough_has_its_own_reason(monkeypatch, frame, days):
    start = START + (5 * DAY if frame == "1w" else 0)
    end = start + days * DAY
    now = end if frame == "1m" else end + DAY - 1
    monkeypatch.setattr(time, "time_ns", lambda: now * 1_000_000)
    pages = [_page(start, ticker="X:ABCUSD", adjusted=False, status="DELAYED")]
    if days > 28:
        pages.append(_page(ticker="X:ABCUSD", adjusted=False, status="DELAYED"))
    request = AsyncMock(side_effect=pages)
    source = provider("massive", request=_timeless(request))
    with pytest.raises(Refusal) as error:
        asyncio.run(source.month("spot", "X:ABCUSD", frame, start, end))
    assert request.await_count == len(pages)
    assert error.value.code == "delayed"
    assert str(error.value) == (
        "The bars you asked for are too new: late trades can still change them. "
        "Ask for a longer range, or again later."
    )


def test_monthly_repeat_from_an_earlier_window_is_not_a_delay(monkeypatch):
    end = START + 31 * DAY
    monkeypatch.setattr(time, "time_ns", lambda: (end + DAY - 1) * 1_000_000)
    page = _page(START, ticker="X:ABCUSD", adjusted=False, status="DELAYED")
    request = AsyncMock(return_value=page)
    source = provider("massive", request=_timeless(request))
    with pytest.raises(Refusal) as error:
        asyncio.run(source.month("spot", "X:ABCUSD", "1M", START, end))
    assert error.value.code == "quality"
    assert request.await_count == 2


def test_a_delayed_window_exactly_one_day_old_can_precede_a_quiet_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    split = START + 28 * DAY
    end = split + DAY
    monkeypatch.setattr(time, "time_ns", lambda: end * 1_000_000)
    recent = _page()
    recent[1]["date"] = formatdate(end / 1000, usegmt=True)
    request = AsyncMock(side_effect=[_page(split - MINUTE, status="DELAYED"), recent])
    source = provider("massive", request=_timeless(request))
    _, facts = asyncio.run(source.month(*STOCK, START, end))
    assert facts["covered_through_ms"] == end - 15 * MINUTE
    assert facts["settled_through_ms"] == end - 7 * DAY
    assert facts["gaps"] == [[START, split - MINUTE], [split, end - 15 * MINUTE]]
