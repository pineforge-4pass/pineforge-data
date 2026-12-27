# US shares and coins from Massive, with your own key

We have no account at Massive. This reader has been tried with made-up answers only, never at Massive itself.

`pineforge_data.page` gives you the bars of US shares and of coins as CSV, one month at a time. It doesn't ask Massive
by itself. You hand it a function, here called `request`, that sends one question and brings back the answer. The reader
says which address to ask, checks every answer, and refuses one that isn't whole. How fast you ask, what happens after a
failure and where the bars are kept is up to your program.

Before you download, read Massive's own terms: they say what you may use the data for, whether you may pass them on, and
what has to happen with the files when your plan ends. They are here
[for market data](https://massive.com/legal/market-data-terms-of-service) and here
[for individuals](https://massive.com/legal/individuals-terms-of-service).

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

It prints:

```text
timestamp,open,high,low,close,volume
1735828200000,7,9,6,8,15
```

## Before you test with a share

- **Hours.** An hour of a share begins on the full hour at Massive. The bar of 9:00 holds half an hour from before the
  opening, and TradingView's ordinary chart begins at 9:30. So for a chart of hours take `15m` or `1m`, and let the run
  make the hours.
- **Early and late trading.** Minutes of a share reach from 4:00 to 20:00 in New York. A run keeps every bar that its
  file has, also if you name the hours 9:30 to 16:00. For the regular day alone, take the others out first, with
  `regular_day` below. To keep them all, name three things in your `market.json`: `"session": "0400-2000"`,
  `"session_kind": "extended"` and `"regular_hours": "0930-1600"`. Without the third a requested day would count the
  evening, too, and close at 20:00.
- **Splits.** Prices are adjusted for every split up to today. A new split changes all older prices, so load all months
  anew after it: those that you had no longer fit the new ones.

```python
from datetime import datetime
from zoneinfo import ZoneInfo


def regular_day(data):
    """Only the bars from 9:30 to 16:00 in New York."""
    names, *rows = data.decode().splitlines(keepends=True)
    new_york = ZoneInfo("America/New_York")

    def is_regular(row):
        opening = datetime.fromtimestamp(int(row.split(",")[0]) / 1000, new_york)
        return 9 * 60 + 30 <= opening.hour * 60 + opening.minute < 16 * 60

    return "".join([names, *filter(is_regular, rows)]).encode()
```

On the few days that close at 13:00 it leaves the bars from 13:00 to 16:00 in; take those out by hand.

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

`markets` finds the common shares of US companies. A fund such as SPY or a foreign company's receipt such as TSM isn't
in that list; give its symbol to `month` yourself.

`await source.coin("BTC/USD", historical=True)` finds a pair that isn't traded any more, too. Use the symbol exactly as
it comes back.

Times are milliseconds in UTC. The start belongs to the range, the end doesn't. One call takes one calendar month or a
part of it. Ask for whole weeks from Monday to Monday, or a whole month from the first of one month to the first of
the next. A week belongs to the month of its opening Monday. A minute without a trade has no bar, and none is made up.

`await source.reckon(kind, symbol, timeframe, from_ms, to_ms)` estimates the number of questions and how long they take
at five a minute. An answer in several pages takes extra questions. Let all your downloads wait in one queue.

## A month that isn't over yet

`facts["covered_through_ms"]` says how far the bars reach. The last 24 hours can still change: Massive says of US shares
that cancelled and corrected trades are normally out of their bars by the morning after. So go on from
`facts["settled_through_ms"]` the next time, which lies a day behind the clock, and put the new bars in place of the old
ones from there on. On the first day of a month that moment lies in the month before: ask for the rest of that month
once more, too.

A bar counts from a quarter of an hour after its end, because until then Massive can still add late trades to it.
Massive says so of US shares; of coins it says nothing, and their bars wait just as long. A header `date` in the answer
tells the time at Massive. In a browser that header can't be seen, and the prices of some plans come with a delay. Then
a bar counts once a later one has begun at least a quarter of an hour after its end, or once a day has passed.

To check the minute bars from the example, continue with:

```python
from pineforge_data.coverage import month_coverage

parts = [facts]
coverage = month_coverage(parts, timeframe_ms=60_000, closes=True)
if coverage.warning:
    print(coverage.warning)
```

For several months, put each month's facts in `parts` in order, including empty months. Use the same market and bar
size throughout. Each part must start where the previous one ended. Set `timeframe_ms` to the bar length in
milliseconds and use `closes=False` for coins. This check needs a fixed bar length; calendar months vary in length.

A pause across a month boundary counts once. The check compares the longest pause between bars with the second
longest. It warns only if the pause is more than twice as long, longer than three bars and longer than four days
for shares or an hour for coins. If an older set of facts lacks `gaps`, the check can still warn about the ends,
but it cannot judge a pause in the middle.

## When it refuses

A month comes whole up to `covered_through_ms`, or not at all: if one page of it fails, nothing is returned. A `Refusal`
has a message for people and a `code` for programs:

| `code` | what happened |
|---|---|
| `key` | Massive didn't accept the key, or it can't be one |
| `plan` | your plan doesn't have these data |
| `delayed` | no bar you asked for has been over for a quarter of an hour yet, or nothing shows that it has |
| `rate_limit` | too many questions; `wait_until_ms` says when to go on |
| `unavailable` | no answer, or one that says that something went wrong at Massive |
| `bad_response`, `quality` | the answer was cut off, or its bars can't be right |
| `unknown_market`, `ambiguous_market` | no such pair, or more than one; write both currencies with a `/` |
| `invalid_request` | a kind, symbol, bar size or range that can't be, or one in which no bar is over yet |
