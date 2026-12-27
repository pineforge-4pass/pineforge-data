"""Exercise the guide and historical coin lookup with no network transport."""

import asyncio
import json
import traceback
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from pineforge_data.page import Refusal, provider


@pytest.mark.parametrize("surface", ["print", "error", "address"])
def test_callback_keeps_reflected_input_private(surface, capsys, caplog):
    private = uuid4().hex
    sent = []

    async def send(method, url, headers, body):
        sent.append((method, url, headers, body))
        if len(sent) > 1:
            pytest.fail("The reflected cursor was sent")
        if surface == "error":
            raise OSError(private)
        if surface == "print":
            return 401, {}, json.dumps({"error": private}).encode()
        next_url = url.split("?")[0] + "?cursor=" + private
        return 200, {}, json.dumps({"count": 0, "results": [], "next_url": next_url}).encode()

    text = (Path(__file__).parents[1] / "docs/providers/massive.md").read_text()
    env = {}
    for block in text.split("```python\n")[1:]:
        exec(compile(block.split("```")[0], "massive.md", "exec"), env)
    capsys.readouterr()
    callback = env["authorized"](send, private)
    with pytest.raises(Refusal) as exc:
        asyncio.run(provider("massive", request=callback).markets("Example"))
    assert exc.value.code == {"print": "key", "error": "unavailable",
                              "address": "bad_response"}[surface]
    assert len(sent) == 1
    method, url, headers, body = sent[0]
    assert method == "GET" and body is None and private not in url
    assert headers == {"Authorization": "Bearer " + private}
    assert private not in "".join(traceback.format_exception(exc.value))
    print(exc.value)
    assert private not in str(capsys.readouterr()) + caplog.text


def test_provider_example(capsys):
    text = (Path(__file__).parents[1] / "docs/providers/massive.md").read_text()
    code = text.split("```python\n")[1].split("```")[0]
    env = {}
    exec(compile(code, "massive.md", "exec"), env)
    assert capsys.readouterr().out.splitlines() == [
        "timestamp,open,high,low,close,volume", "1735828200000,7,9,6,8,15"]
    assert env["facts"]["covered_through_ms"] == 1735828260000
    assert env["facts"]["rows"] == 1


def test_historical_lookup_and_combined_month():
    calls = []
    start, end = 1706745600000, 1709251200000

    async def request(method, url, headers, body):
        assert (method, headers, body) == ("GET", {}, None)
        path = urlsplit(url)
        query = parse_qs(path.query)
        if path.path == "/v3/reference/tickers":
            assert query["ticker"] == ["X:ZZZUSD"] and query["market"] == ["crypto"]
            active, = query["active"]
            calls.append(active)
            rows = [] if active == "true" else [{
                "ticker": "X:ZZZUSD", "active": False, "name": "Example pair",
                "market": "crypto", "locale": "global", "base_currency_symbol": "zzz",
                "currency_symbol": "usd", "delisted_utc": "2024-02-29T18:00:00Z",
            }]
            reply = {"status": "OK", "count": len(rows), "results": rows}
        else:
            assert path.path.startswith("/v2/aggs/ticker/X:ZZZUSD/range/1/day/")
            assert query["adjusted"] == ["false"]
            left, right = map(int, path.path.split("/")[-2:])
            calls.append((left, right))
            daily = [{"t": stamp, "o": p, "h": p+2, "l": p-2, "c": p+1, "v": p/10}
                     for stamp, p in [(start, 11), (end-86400000, 12)] if left <= stamp <= right]
            reply = {"status": "OK", "ticker": "X:ZZZUSD", "adjusted": False,
                     "queryCount": len(daily), "resultsCount": len(daily), "results": daily}
        return 200, {}, json.dumps(reply).encode()

    source = provider("massive", request=request)
    pair = asyncio.run(source.coin("ZZZ/USD", historical=True))
    assert pair["delisted_day"] == "2024-02-29"
    data, facts = asyncio.run(source.month(pair["kind"], pair["symbol"], "1M", start, end))
    assert calls == ["true", "false", (start, end-86400001), (end-86400000, end-1)]
    assert data.splitlines()[1:] == [b"1706745600000,11,14,9,13,2.3"]
    assert facts["last_trade_day_ms"] == end - 86400000
    assert facts["first_trade_day_ms"] == start
    with pytest.raises(Refusal) as exc:
        asyncio.run(source.month("spot", pair["symbol"], "1w", start, end))
    assert exc.value.code == "invalid_request" and len(calls) == 4


@pytest.mark.parametrize(("first", "opening"), [
    (1736154000000, 1736173800000),  # 6 January 2025, 4:00 and 9:30 in New York
    (1751875200000, 1751895000000),  # 7 July 2025, in summer time
])
def test_the_guide_keeps_the_regular_day_of_a_share(first, opening):
    text = (Path(__file__).parents[1] / "docs/providers/massive.md").read_text()
    code = next(b.split("```")[0] for b in text.split("```python\n") if "def regular_day" in b)
    env = {}
    exec(compile(code, "massive.md", "exec"), env)
    names = b"timestamp,open,high,low,close,volume\n"
    rows = [b"%d,1,2,1,2,3\n" % (first + n * 900_000) for n in range(64)]
    kept = env["regular_day"](names + b"".join(rows))
    assert kept == names + b"".join(rows[22:48])
    assert rows[22].startswith(b"%d," % opening)
