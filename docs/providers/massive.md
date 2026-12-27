# US shares and coins from Massive, with your own key

We have no account at Massive. This reader has been tried with made-up answers only, never at Massive itself.

`pineforge_data.page` gives you the bars of US shares and of coins as CSV, one month at a time. It doesn't ask Massive
by itself. You hand it a function, here called `request`, that sends one question and brings back the answer. The reader
says which address to ask, checks every answer, and refuses one that isn't whole. How fast you ask, what happens after a
failure and where the bars are kept is up to your program.

This example asks nobody. Its answer is made up:

```python
import asyncio
import json

from pineforge_data.page import provider


async def request(method, url, headers, body):
    # Your program would ask Massive here.
    symbol, start, last = (url.split("?")[0].split("/")[n] for n in (6, -2, -1))
    bar = {"t": 1735828200000, "o": 7, "h": 9, "l": 6, "c": 8, "v": 15}
    bars = [bar] if symbol == "XMPL" and int(start) <= bar["t"] <= int(last) else []
    answer = {
        "status": "OK", "ticker": symbol, "adjusted": True,
        "results": bars, "queryCount": len(bars), "resultsCount": len(bars),
    }
    return 200, {}, json.dumps(answer).encode()


source = provider("massive", request=request)
data, facts = asyncio.run(
    source.month("stock", "XMPL", "1m", 1735828200000, 1735828260000)
)
print(data.decode(), end="")
```

It prints the line of names and one bar.

## Your key

Your key lies in your own `request` function, in memory, and nowhere else. The reader never sees it. So it can't print
it, keep it in a file or put it into an error.

Send the key in the header `Authorization`, never in an address: addresses end up in logs. Don't print the text of a
failed answer either, because it can quote the key. This function keeps to both. `send` is yours. It sends one question,
follows no redirect, and returns the status, the headers with their names in small letters, and the answer as bytes:

```python
from urllib.parse import unquote

from pineforge_data.page import Refusal


def authorized(send, key):
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise Refusal("key")

    async def request(method, url, headers, body):
        if not url.startswith("https://api.massive.com/") or key in unquote(url):
            raise Refusal("invalid_request")
        status, hints, content = await send(
            method, url, {"Authorization": "Bearer " + key}, body
        )
        if status != 200:
            return status, hints, b""
        if key.encode() in content:
            raise Refusal("bad_response")
        return status, {name: hints[name] for name in ("date",) if name in hints}, content

    return request
```

Then `provider("massive", request=authorized(send, key))` reads with your key.

## What you can ask for

| | shares | coins |
|---|---|---|
| find the symbol | `await source.markets("name or ticker")` | `await source.coin("BTC/USD")` |
| first word of `month` | `"stock"` | `"spot"` |
| bars | `1m`, `5m`, `15m`, `1h` | the same, and `1d`, `1w`, `1M` |
| prices | adjusted for splits | as traded |

`await source.coin("BTC/USD", historical=True)` finds a pair that isn't traded any more, too. Use the symbol exactly as
it comes back.

Times are milliseconds in UTC. The start belongs to the range, the end doesn't. One call takes one calendar month or a
part of it, and a bar of a week or a month only whole. A minute without a trade has no bar, and none is made up.

`await source.reckon(kind, symbol, timeframe, from_ms, to_ms)` says beforehand how many questions a range takes, and how
long that is at five a minute. Let all your downloads wait in one queue.

## A month that isn't over yet

`facts["covered_through_ms"]` says how far the bars reach. Go on from there the next time.

The newest bar may still be going on. A header `date` in the answer tells the time at Massive, and then only bars that
are over count. In a browser that header can't be seen, and the prices of some plans come with a delay. Then the last
bar is left out until a later one has come or a day has passed.

To see over many months whether something is missing, hand their facts, in order and with those of the empty months, to
`pineforge_data.coverage.month_coverage(parts, timeframe_ms=60_000, closes=True)`. For coins say `closes=False`.

## What you may do with the bars

Massive's data are for your own, non-commercial use, and you may not pass them on. When your plan ends, stop using them
and delete them, copies too, within 30 days at the latest; some of its sources want that at once. What counts are
Massive's own terms, [for market data](https://massive.com/legal/market-data-terms-of-service) and
[for individuals](https://massive.com/legal/individuals-terms-of-service).

## When it refuses

A month comes whole up to `covered_through_ms`, or not at all: if one page of it fails, nothing is returned. A `Refusal`
has a message for people and a `code` for programs:

| `code` | what happened |
|---|---|
| `key` | Massive didn't accept the key, or it can't be one |
| `plan` | your plan doesn't have these data |
| `delayed` | nothing you asked for is surely over yet |
| `rate_limit` | too many questions; `wait_until_ms` says when to go on |
| `unavailable` | no answer, or one that says that something went wrong at Massive |
| `bad_response`, `quality` | the answer was cut off, or its bars can't be right |
| `unknown_market`, `ambiguous_market` | no such pair, or more than one; write both currencies with a `/` |
| `invalid_request` | a kind, symbol, bar size or range that can't be, or one in which no bar is over yet |
