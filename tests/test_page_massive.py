"""Exercise the stock download with invented replies and no account."""

import asyncio
import json
import time
import traceback
from urllib.parse import parse_qs, urlsplit

import pytest

from pineforge_data.page import Refusal, provider
from pineforge_data.price_check import check_file

MINUTE = 60_000
DAY = 1440 * MINUTE
JAN = 1_735_689_600_000
FEB = JAN + 31 * DAY
STOCK = ("stock", "Zvx.b", "1m")
ROOT = "https://api.massive.com"
LIST = ROOT + "/v3/reference/tickers"
HEADER = b"timestamp,open,high,low,close,volume\n"
PRIVATE = "must-not-appear-in-errors"


def _url(start: int, end: int) -> str:
    return f"{ROOT}/v2/aggs/ticker/Zvx.b/range/1/minute/{start}/{end - 1}"


def _bar(at: int) -> dict[str, object]:
    return {"t": at, "o": 4.75, "h": 6, "l": 4, "c": 5.125, "v": 23.625, "n": 2}


def _page(*rows: object, **changes: object) -> dict[str, object]:
    return {
        "ticker": "Zvx.b", "adjusted": True, "status": "OK", "queryCount": len(rows),
        "resultsCount": len(rows), "results": rows, **changes,
    }


class Replies:
    def __init__(self, *pages: object) -> None:
        self.urls: list[str] = []
        self.pages = iter(pages)

    async def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, dict[str, str], bytes]:
        assert (method, headers, body) == ("GET", {}, None)
        self.urls.append(url)
        reply = next(self.pages)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, tuple):
            return reply
        return 200, {}, json.dumps(reply).encode()


@pytest.mark.parametrize("amount", [b"0e-999999", b"1e-999999", b"1e999999"])
def test_unusable_decimal_scales_fail_before_csv_expansion(amount: bytes) -> None:
    page = json.dumps(_page(_bar(JAN))).encode().replace(b"23.625", amount)
    source = provider("massive", request=Replies((200, {}, page)))
    with pytest.raises(Refusal) as error:
        asyncio.run(source.month(*STOCK, JAN, JAN + MINUTE))
    assert error.value.code in ("quality", "bad_response")


def test_the_worker_gets_an_absolute_retry_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "time_ns", lambda: JAN * 1_000_000)
    retry = {"retry-after": "Wed, 01 Jan 2025 00:02:00 GMT"}
    client = provider("massive", request=Replies((429, retry, b"")))
    with pytest.raises(Refusal) as stopped:
        asyncio.run(client.month(*STOCK, JAN - MINUTE, JAN))
    assert stopped.value.code == "rate_limit"
    assert stopped.value.wait_until_ms == JAN + 2 * MINUTE


def test_worker_round_trip() -> None:
    async def download() -> None:
        start = JAN + DAY + 21 * 60 * MINUTE
        end = start + 3 * MINUTE
        cursor = LIST + "?cursor=second"
        entry = {
            "ticker": "Zvx.b", "name": "Violet Looms", "active": True,
            "market": "stocks", "locale": "us", "type": "CS", "primary_exchange": "XTST",
        }
        replies = Replies(
            {"status": "OK", "count": 0, "next_url": cursor},
            {"status": "OK", "count": 1, "results": [entry]},
            _page(_bar(start - MINUTE), _bar(start), _bar(end - MINUTE), _bar(end)),
        )
        source = provider("massive", request=replies)
        cost = await source.reckon(*STOCK, start, end)
        assert replies.urls == []
        assert cost["months"] == cost["questions"] == 1
        assert cost["per_minute"] == 5 and cost["seconds"] == 12
        assert cost["first_day"] is None and cost["concurrency"] == 1
        assert cost["bytes"] > cost["csv_bytes"] > 0
        listing, = await source.markets("Violet Looms")
        assert (listing["kind"], listing["symbol"], listing["quote"]) == (*STOCK[:2], "USD")
        assert listing["mintick"] is None and listing["first_day"] is None
        data, facts = await source.month(*STOCK, start, end)
        assert len(replies.urls) == 3 and replies.urls[1] == cursor
        assert replies.urls[0].partition("?")[0] == LIST
        assert parse_qs(urlsplit(replies.urls[0]).query) == {
            "market": ["stocks"], "active": ["true"], "limit": ["1000"],
            "order": ["asc"], "sort": ["ticker"], "search": ["Violet Looms"],
        }
        assert replies.urls[2].partition("?")[0] == _url(start, end)
        assert parse_qs(urlsplit(replies.urls[2]).query) == {
            "adjusted": ["true"], "sort": ["asc"], "limit": ["50000"],
        }
        assert data == HEADER + (
            f"{start},4.75,6,4,5.125,23.625\n{end - MINUTE},4.75,6,4,5.125,23.625\n"
        ).encode()
        assert (facts["kind"], facts["symbol"], facts["timeframe"]) == STOCK
        assert (facts["source"], facts["volume_unit"]) == ("massive", "shares")
        assert facts["adjusted"] is True
        assert (facts["from_ms"], facts["to_ms"]) == (start, end)
        assert (facts["first_ms"], facts["last_ms"]) == (start, end - MINUTE)
        assert facts["covered_through_ms"] == facts["settled_through_ms"] == end
        assert facts["gaps"] == [[start + MINUTE, end - MINUTE]]
        assert facts["market"]["timezone"] == "America/New_York"
        assert check_file(data, facts=facts["market"], bar="1")["data"]["rows"] == 2
        assert json.loads(json.dumps(facts)) == facts

    asyncio.run(download())


def test_no_trade_and_no_rows_on_an_intermediate_page_are_not_the_end() -> None:
    boundary = JAN + 28 * DAY
    cursor = _url(JAN + MINUTE, boundary) + "?cursor=more"
    again = _url(JAN + MINUTE, boundary) + "?cursor=last"
    replies = Replies(
        _page(_bar(JAN), next_url=cursor), _page(next_url=again), _page(),
        _page(_bar(FEB - MINUTE)),
    )
    source = provider("massive", request=replies)
    cost = asyncio.run(source.reckon(*STOCK, JAN, FEB + MINUTE))
    assert (cost["months"], cost["questions"]) == (2, 3)
    _, facts = asyncio.run(source.month(*STOCK, JAN, FEB))
    assert replies.urls[1:3] == [cursor, again]
    assert replies.urls[3].partition("?")[0] == _url(boundary, FEB)
    assert facts["gaps"] == [[JAN + MINUTE, FEB - MINUTE]]
    assert facts["covered_through_ms"] == FEB


@pytest.mark.parametrize("timeframe,minutes,span", [
    ("1m", 1, "1/minute"), ("5m", 5, "5/minute"),
    ("15m", 15, "15/minute"), ("1h", 60, "1/hour"),
])
def test_every_bar_size_has_its_own_budget(timeframe: str, minutes: int, span: str) -> None:
    replies = Replies(_page(), _page())
    source = provider("massive", request=replies)
    cost = asyncio.run(source.reckon(*STOCK[:2], timeframe, JAN, FEB))
    assert (cost["questions"], cost["seconds"]) == (2, 24)
    assert cost["csv_bytes"] == (FEB - JAN) // (minutes * MINUTE) * 80 + 37
    data, facts = asyncio.run(source.month(*STOCK[:2], timeframe, JAN, FEB))
    assert len(replies.urls) == 2
    assert f"/range/{span}/{JAN}/{JAN + 28 * DAY - 1}?" in replies.urls[0]
    assert data == HEADER and facts["gaps"] == [[JAN, FEB]]
    assert facts["first_ms"] is facts["last_ms"] is None
    assert facts["covered_through_ms"] == FEB


@pytest.mark.parametrize("bad", [
    "http://api.massive.com/v3/reference/tickers?cursor=more",
    "https://elsewhere.example/v3/reference/tickers?cursor=next",
    "https://user@api.massive.com/v3/reference/tickers?cursor=next",
    ROOT + "/v3/other?cursor=next", LIST + "?cursor=next&apiKey=" + PRIVATE,
    LIST + "?cursor=next&%61piKey=" + PRIVATE, LIST + "?cursor=next#other",
    LIST + "?cursor=", LIST + "?cursor=a&cursor=b", LIST, False, 12,
])
def test_follow_only_a_continuation_of_the_same_request(bad: object) -> None:
    replies = Replies({"count": 0, "next_url": bad})
    source = provider("massive", request=replies)
    with pytest.raises(Refusal) as error:
        asyncio.run(source.markets(""))
    assert error.value.code == "bad_response" and len(replies.urls) == 1
    assert PRIVATE not in str(error.value)


def test_a_repeated_cursor_cannot_turn_an_empty_answer_into_a_loop() -> None:
    page = _page(next_url=_url(JAN, JAN + MINUTE) + "?cursor=last")
    replies = Replies(page, page)
    with pytest.raises(Refusal) as error:
        asyncio.run(provider("massive", request=replies).month(*STOCK, JAN, JAN + MINUTE))
    assert error.value.code == "bad_response" and len(replies.urls) == 2


@pytest.mark.parametrize("next_path", [
    _url(JAN - MINUTE, JAN + MINUTE), _url(JAN, FEB), _url(FEB, FEB + MINUTE),
    _url(JAN, JAN + MINUTE).replace("Zvx.b", "OTHER"),
    _url(JAN, JAN + MINUTE).replace("/minute/", "/hour/"),
])
def test_a_cursor_cannot_change_the_stock_or_extend_the_window(next_path: str) -> None:
    replies = Replies(_page(next_url=next_path + "?cursor=more"))
    with pytest.raises(Refusal) as error:
        asyncio.run(provider("massive", request=replies).month(*STOCK, JAN, JAN + MINUTE))
    assert error.value.code == "bad_response" and len(replies.urls) == 1


@pytest.mark.parametrize("problem,code", [
    ((401, {}, PRIVATE.encode()), "key"), ((403, {}, PRIVATE.encode()), "plan"),
    ((429, {"retry-after": "71"}, PRIVATE.encode()), "rate_limit"),
    ((503, {}, PRIVATE.encode()), "unavailable"), (OSError(PRIVATE), "unavailable"),
    ((200, {}, b"{" + PRIVATE.encode()), "bad_response"),
    (_page(queryCount=50_000), "bad_response"), (_page(resultsCount=1), "bad_response"),
    (_page(ticker=PRIVATE), "bad_response"), (_page(adjusted=False), "bad_response"),
    (_page(_bar(JAN + 1)), "quality"), (_page(_bar(JAN), _bar(JAN)), "quality"),
    (_page(_bar(JAN + MINUTE), _bar(JAN)), "quality"),
])
def test_no_partial_file_or_reply_text_on_error(problem: object, code: str) -> None:
    replies = Replies(problem)
    before = time.time_ns() // 1_000_000
    with pytest.raises(Refusal) as error:
        asyncio.run(provider("massive", request=replies).month(*STOCK, JAN, FEB))
    assert error.value.code == code and len(replies.urls) == 1
    assert PRIVATE not in "".join(traceback.format_exception(error.value))
    if code == "rate_limit":
        assert error.value.per_minute == 5 and error.value.wait_until_ms >= before + 71_000


@pytest.mark.parametrize("args", [
    ("spot", "Zvx.b", "1m", JAN, FEB), ("stock", "Zvx.b", "1d", JAN, FEB),
    ("stock", "../test", "1m", JAN, FEB), ("stock", "X?a", "1m", JAN, FEB),
    (*STOCK, JAN + 1, FEB), (*STOCK, JAN, JAN), (*STOCK, JAN, FEB + MINUTE),
])
def test_reject_before_the_first_request(args: tuple[object, ...]) -> None:
    replies = Replies()
    with pytest.raises(Refusal) as error:
        asyncio.run(provider("massive", request=replies).month(*args))
    assert error.value.code == "invalid_request" and not replies.urls


def test_a_long_search_can_end_behind_its_first_pages() -> None:
    def page(ticker: str) -> dict[str, object]:
        row = {"ticker": ticker, "name": "Violet Looms", "active": True, "market": "stocks",
               "locale": "us", "type": "ETF"}
        return {"status": "OK", "count": 1, "results": [row],
                "next_url": f"{LIST}?cursor=behind{ticker}"}

    for pages, wanted in (1, ["A"]), (2, ["A", "B"]):
        replies = Replies(page("A"), page("B"), page("C"))
        found = asyncio.run(provider("massive", request=replies).markets("V", pages=pages))
        assert [listing["symbol"] for listing in found] == wanted
        assert len(replies.urls) == pages
    for wrong in (0, -1, True, 1.0, "1"):
        replies = Replies()
        with pytest.raises(Refusal) as error:
            asyncio.run(provider("massive", request=replies).markets("V", pages=wrong))
        assert error.value.code == "invalid_request" and not replies.urls
