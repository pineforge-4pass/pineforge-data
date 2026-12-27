"""Exercise pair selection and trading days with invented Massive replies."""

import asyncio
import json
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from pineforge_data.page import Refusal, provider
from pineforge_data.price_check import check_file

DAY = 86_400_000
MINUTE = 60_000
SUNDAY = int(datetime(2025, 3, 9, tzinfo=UTC).timestamp() * 1000)
LIST = "https://api.massive.com/v3/reference/tickers"


class Replies:
    def __init__(self, *pages):
        self.pages = iter(pages)
        self.urls = []

    async def __call__(self, method, url, headers, body):
        assert (method, headers, body) == ("GET", {}, None)
        self.urls.append(url)
        return 200, {}, json.dumps(next(self.pages)).encode()


def _pair(base, quote, **extra):
    return {
        "ticker": "X:" + base + quote, "market": "crypto", "locale": "global",
        "active": True, "name": f"{base} to {quote}", "base_currency_symbol": base.lower(),
        "currency_symbol": quote.lower(), **extra,
    }


def _list(*rows, **extra):
    return {"status": "OK", "count": len(rows), "results": rows, **extra}


@pytest.mark.parametrize("name", ["btcusd", " BTC/USD ", "BTC-USD", "X:BTCUSD", "x:btcusd"])
def test_selects_only_the_requested_coin_pair_across_pages(name):
    cursor = LIST + "?cursor=more"
    request = Replies(
        _list(_pair("BTC", "USDT"), next_url=cursor),
        _list(_pair("BTC", "USD"), _pair("ETH", "USD")),
    )
    pair = asyncio.run(provider("massive", request=request).coin(name))
    assert pair["symbol"] == "X:BTCUSD" and pair["kind"] == "spot"
    assert (pair["base"], pair["quote"]) == ("BTC", "USD")
    assert pair["mintick"] is pair["min_quantity"] is pair["first_day"] is None
    first, second = request.urls
    assert first.partition("?")[0] == LIST and second == cursor
    params = parse_qs(urlsplit(first).query)
    assert params["market"] == ["crypto"] and params["ticker"] == ["X:BTCUSD"]
    assert "search" not in params and "type" not in params


@pytest.mark.parametrize("name", [
    "C:BTCUSD", "BTC//USD", "BTC USD", "BTC/US/D", "\uff22TCUSD", "",
])
def test_malformed_names_do_not_send_a_request(name):
    request = Replies()
    with pytest.raises(Refusal) as error:
        asyncio.run(provider("massive", request=request).coin(name))
    assert error.value.code == "invalid_request" and request.urls == []


@pytest.mark.parametrize("name,rows,reason", [
    ("AB/CDE", [_pair("ABC", "DE")], "unknown_market"),
    ("ABCDE", [_pair("ABC", "DE"), _pair("AB", "CDE")], "ambiguous_market"),
    ("LUMUSD", [_pair("LUM", "USDT")], "unknown_market"),
    ("LUMUSD", [_pair("LUM", "USD", active=False)], "unknown_market"),
    ("LUMUSD", [_pair("LUM", "USD", market="fx")], "unknown_market"),
    ("LUMUSD", [_pair("LUM", "USD", currency_symbol="eur")], "bad_response"),
    ("LUMUSD", [_pair("LUM", "USD", active=1)], "bad_response"),
])
def test_wrong_or_uncertain_pair_cannot_be_selected(name, rows, reason):
    source = provider("massive", request=Replies(_list(*rows)))
    with pytest.raises(Refusal) as error:
        asyncio.run(source.coin(name))
    assert error.value.code == reason


def _page(symbol, times, **extra):
    rows = [
        {"t": at, "o": 8 + i, "h": 10 + i, "l": 7 + i, "c": 9 + i, "v": i + 0.125}
        for i, at in enumerate(times)
    ]
    return {"status": "OK", "ticker": symbol, "adjusted": False, "queryCount": len(rows),
            "resultsCount": len(rows), "results": rows, **extra}


@pytest.mark.parametrize("frame,step,span", [
    ("1m", MINUTE, "1/minute"), ("5m", 5 * MINUTE, "5/minute"),
    ("15m", 15 * MINUTE, "15/minute"), ("1h", 60 * MINUTE, "1/hour"), ("1d", DAY, "1/day"),
])
def test_continuous_utc_coin_calendar_does_not_invent_trades(frame, step, span):
    times = [SUNDAY, SUNDAY + 2 * step]
    stop = times[-1] + step
    request = Replies(_page("X:LUMEUR", times))
    source = provider("massive", request=request)
    args = ("spot", "X:LUMEUR", frame, SUNDAY, stop)
    assert asyncio.run(source.reckon(*args))["questions"] == 1 and request.urls == []
    csv, facts = asyncio.run(source.month(*args))
    url, = request.urls
    assert urlsplit(url).path == f"/v2/aggs/ticker/X:LUMEUR/range/{span}/{SUNDAY}/{stop-1}"
    assert parse_qs(urlsplit(url).query)["adjusted"] == ["false"]
    assert csv == (
        "timestamp,open,high,low,close,volume\n"
        f"{times[0]},8,10,7,9,0.125\n{times[1]},9,11,8,10,1.125\n"
    ).encode()
    assert facts["market"] == {"timezone": "UTC", "session": "24x7", "mintick": None}
    assert facts["volume_unit"] == "coins" and facts["adjusted"] is False
    assert facts["kind"] == "spot" and facts["symbol"] == "X:LUMEUR"
    assert facts["covered_through_ms"] == stop and facts["warning"] is None
    assert facts["gaps"] == [[SUNDAY + step, times[1]]] and facts["rows"] == 2
    assert facts["gaps_reason"] == "no_trade"
    size = "D" if frame == "1d" else str(step // MINUTE)
    result = check_file(csv, facts=facts["market"], bar=size, gaps=facts["gaps_reason"])
    assert result["data"]["rows"] == 2
    assert not any(item["grade"] in ("stop", "wrong") for item in result["findings"])
    gap, = [item for item in result["findings"] if item["kind"] in ("missing_bars", "empty_days")]
    assert gap["count"] == 1 and gap["values"]["reason"] == "no_trade"
    assert "hole" not in gap["text"]


@pytest.mark.parametrize("change", [{"ticker": "X:LUMUSDT"}, {"adjusted": True}])
def test_wrong_coin_reply_is_not_an_empty_month(change):
    page = _page("X:LUMUSD", [], **change)
    source = provider("massive", request=Replies(page))
    with pytest.raises(Refusal) as error:
        asyncio.run(source.month("spot", "X:LUMUSD", "1m", SUNDAY, SUNDAY + MINUTE))
    assert error.value.code == "bad_response"
