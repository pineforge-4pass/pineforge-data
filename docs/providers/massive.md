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

- **Your market first.** Put the row *A US share* of
  [this table](https://github.com/pineforge-4pass/pineforge-release#say-which-market-it-is) into a file `market.json`,
  and name it in every run as shown there. Without it a backtest takes a market that never closes, in UTC, and its hours
  begin on the full hour, too.
- **Hours.** An hour of a share begins on the full hour at Massive. The bar of 9:00 holds half an hour from before the
  opening, and TradingView's ordinary chart begins at 9:30. So for a chart of hours take `15m` or `1m`, and let the
  backtest make the hours.
- **Early, late and night trading.** Minutes of a share reach from 4:00 to 20:00 in New York, and since the evening of
  6 December 2026 there is [a night, too](https://massive.com/docs/rest/stocks/overview), from 21:00 to 4:00, which
  belongs to the day that follows. TradingView's chart with extended hours goes from 4:00 to 20:00 as before, and shows
  the night only under [a choice of its own, 24h](https://www.tradingview.com/support/solutions/43000790593/). A backtest
  keeps every bar that its file has, also if you name the hours 9:30 to 16:00. So make the file for a run with
  `between`, below: from 9:30 to 16:00 for the regular day, or from 4:00 to 20:00 for extended hours. For the second one
  write three things into `market.json`, the first in the place of its `session`: `"session": "0400-2000"`,
  `"session_kind": "extended"` and `"regular_hours": "0930-1600"`. Without the third a requested day would count the
  evening, too, and close at 20:00.
- **Splits.** Prices are adjusted for every split up to today. A new split changes all older prices, so load all months
  anew after it: those that you had no longer fit the new ones. The program for [every day](#the-same-file-every-day)
  notices a split by itself.

```python
from datetime import datetime
from zoneinfo import ZoneInfo


def between(data, begin, end):
    """Only the bars that open from `begin` on and before `end`, by the clock in New York."""
    names, *rows = data.decode().splitlines(keepends=True)
    new_york = ZoneInfo("America/New_York")

    def minutes(clock):
        hour, minute = clock.split(":")
        return 60 * int(hour) + int(minute)

    def is_inside(row):
        opening = datetime.fromtimestamp(int(row.split(",")[0]) / 1000, new_york)
        return minutes(begin) <= 60 * opening.hour + opening.minute < minutes(end)

    return "".join([names, *filter(is_inside, rows)]).encode()
```

`between(data, "9:30", "16:00")` is the regular day, `between(data, "4:00", "20:00")` the one with extended hours. On the
few days that close at 13:00 the regular day still has the bars from 13:00 to 16:00; take those out by hand.

## Your key

Your key lies in your own `request` function, in memory, and nowhere else. The reader never sees it. So it can't print
it, keep it in a file or put it into an error.

Send the key in the header `Authorization`, never in an address: addresses end up in logs. Don't print the text of a
failed answer, because it can quote the key. And don't follow a redirect: Python's `urllib` does that by itself and
takes the key along. These functions keep to all three. `send` asks one question and returns the status, the headers
with their names in small letters, and the answer as bytes. A function of your own that does the same can take its
place. If it lets only certain addresses pass, let `https://api.massive.com/v1/marketstatus/now` pass, too: the reader
asks there for the time if an answer doesn't show it.

```python
import asyncio
import urllib.error
import urllib.request
from urllib.parse import unquote

from pineforge_data.page import Refusal


class Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def ask(method, url, headers, body):
    question = urllib.request.Request(url, body, headers, method=method)
    try:
        answer = urllib.request.build_opener(Stay).open(question, timeout=60)
    except urllib.error.HTTPError as error:
        answer = error  # 401 or 429 is an answer, too
    with answer:
        hints = {name.lower(): value for name, value in answer.headers.items()}
        return answer.status, hints, answer.read()


async def send(method, url, headers, body):
    return await asyncio.to_thread(ask, method, url, headers, body)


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
            raise Refusal("unavailable")
        return status, {name: hints[name] for name in ("date",) if name in hints}, content

    return request
```

Then `provider("massive", request=authorized(send, key))` reads with your key. `key = getpass("Key: ")`, with
`from getpass import getpass`, asks you for it each time. A program that a timer starts can take it from the
environment, `key = os.environ["MASSIVE_KEY"]` with `import os`. Don't write the key into the program: when something
fails, Python shows the line that it happened in.

## What you can ask for

Lines with `await` belong in an `async` function of yours. To try them by hand, start `python -m asyncio`: there they
work as they stand.

| | shares | coins |
|---|---|---|
| find the symbol | `await source.markets("name or ticker")` | `await source.coin("BTC/USD")` |
| first word of `month` | `"stock"` | `"spot"` |
| bars | `1m`, `5m`, `15m`, `1h` | the same, and `1d`, `1w`, `1M` |
| prices | adjusted for splits | as traded |

`markets` finds what is traded on US exchanges: shares, funds such as SPY and the receipts of foreign companies such as
TSM. Each entry has its `type` in Massive's own letters, `CS` for a common share. You can also give `month` a symbol
without looking it up, letter for letter as Massive writes it: `spy` isn't `SPY`. For a symbol that it doesn't know,
Massive may send no error, only an answer without bars; the file then has its head line alone.

A short search can have thousands of entries, sorted by symbol, and each thousand is one more
request to Massive. `markets("F", pages=1)` ends after the first thousand, `markets("F", exact=True)`
asks for that one symbol.

`await source.coin("BTC/USD", historical=True)` finds a pair that isn't traded any more, too. Use the symbol exactly as
it comes back.

Times are milliseconds in UTC. The start belongs to the range, the end doesn't. One call takes one calendar month or a
part of it. Ask for whole weeks from Monday to Monday, or a whole month from the first of one month to the first of
the next. A week belongs to the month of its opening Monday. A minute without a trade has no bar, and none is made up.

`await source.reckon(kind, symbol, timeframe, from_ms, to_ms)` estimates the number of questions and how long they take
at five a minute. An answer in several pages takes extra questions. Let all your downloads wait in one queue.

## The same file, every day

This program loads every bar since a first day into a file. Start it again on another day, and it adds what is new. It
is for bars of up to a day, not for `1w` and `1M`.

```python
import asyncio
import time
from datetime import UTC, datetime

from pineforge_data.page import Refusal, provider

NAMES = "timestamp,open,high,low,close,volume\n"
WEEK = 7 * 86_400_000


def opening(row):
    return int(row.split(",")[0])


def next_month(moment):
    day = datetime.fromtimestamp(moment / 1000, UTC)
    year, month = divmod(12 * day.year + day.month, 12)
    return int(datetime(year, month + 1, 1, tzinfo=UTC).timestamp()) * 1000


async def load(source, kind, symbol, timeframe, start, until=None):
    """The bars from `start` to `until`, or to now, and what the reader says of each month."""
    rows, parts = [], []
    while until is None or start < until:
        end = next_month(start) if until is None else min(next_month(start), until)
        try:
            data, facts = await source.month(kind, symbol, timeframe, start, end)
        except Refusal as refusal:
            if refusal.code == "rate_limit":
                await asyncio.sleep(max(1, refusal.wait_until_ms / 1000 - time.time()))
                continue
            if parts and refusal.code in ("delayed", "invalid_request"):
                break  # no bar of the new month is over yet
            raise
        rows += data.decode().splitlines(keepends=True)[1:]
        parts.append(facts)
        if facts["covered_through_ms"] < end:
            break  # the next month waits, so that no hole is left
        start = end
    return rows, parts


async def grow(source, path, kind, symbol, timeframe, first, until=None):
    """Load every bar since `first`, or only what is new if the file is there."""
    old = path.read_text().splitlines(keepends=True)[1:] if path.exists() else []
    if old:
        first = min(first, opening(old[0]))  # a later first day takes no bar away
    start = max(first, opening(old[-1]) - WEEK) if old else first
    rows, parts = await load(source, kind, symbol, timeframe, start, until)
    twice = [row for row in rows if old and opening(row) <= opening(old[-1])]
    if rows and old and len(set(twice).intersection(old)) <= len(twice) / 2:
        # Most of the bars that came twice are others now, as after a split.
        start, old = first, []
        rows, parts = await load(source, kind, symbol, timeframe, start, until)
    if not rows:
        raise RuntimeError(f"{symbol}: no bars came where there have to be some. "
                           "Is the symbol right, letter for letter? Nothing was written.")
    before = [row for row in old if opening(row) < start]
    behind = [row for row in old if opening(row) >= parts[-1]["covered_through_ms"]]
    whole = path.with_name(path.name + ".new")
    whole.write_text("".join([NAMES, *before, *rows, *behind]), newline="\n")
    whole.replace(path)
    return parts
```

For the minutes of `XMPL` since 1 January 2026, in milliseconds (UTC), with the functions for your key:

```text
from getpass import getpass
from pathlib import Path

source = provider("massive", request=authorized(send, getpass("Key: ")))
asyncio.run(grow(source, Path("xmpl.csv"), "stock", "XMPL", "1m", 1767225600000))
```

At five questions a minute, a year takes about six minutes the first time. The file is written at the end, when
everything is there; if the program stops earlier, the file is as it was. It grows only at its end: for an earlier first
day begin a new file.

This file has the night, too. Keep it, and make the one for a run from it, here with the regular day alone:

```text
from pathlib import Path

Path("xmpl-day.csv").write_bytes(between(Path("xmpl.csv").read_bytes(), "9:30", "16:00"))
```

**Massive's free plan, Stocks Basic,** reaches two years back and has the bars of a trading day
[only from 20:15 in New York on](https://massive.com/knowledge-base/article/on-the-free-basic-plan-when-can-i-pull-the-previous-trading-days-data).
A question about a day that it doesn't have yet is refused with `plan`. So let the program end at the last 20:00 in New
York that is at least a quarter of an hour ago:

```python
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


def last_evening():
    now = datetime.fromtimestamp(time.time() - 15 * 60, ZoneInfo("America/New_York"))
    evening = now.replace(hour=20, minute=0, second=0, microsecond=0)
    if evening > now:
        evening -= timedelta(days=1)
    return int(evening.timestamp()) * 1000
```

```text
asyncio.run(grow(source, Path("xmpl.csv"), "stock", "XMPL", "1m", 1767225600000, last_evening()))
```

What the program takes care of, for one that you write yourself:

- **The last week can still change.** Massive says of US shares that cancelled and corrected trades are normally out of
  their bars by the morning after the session, and behind a weekend with a holiday that morning is days away. So the
  program asks for the last week once more each time, and puts the new bars in place of the old ones, all of them.
  `facts["settled_through_ms"]` is the moment a week behind the clock.
- **No hole between two months.** One call takes one calendar month at most. `facts["covered_through_ms"]` says how far
  its bars reach. The next month is asked for only when that is the end of the month.
- **No old price stays after a split.** If most of the bars that it loads a second time have other values now, the
  program loads the whole file anew. If your plan no longer reaches back to the file's first bar, it stops with `plan`
  and leaves the file as it is: then begin a new file, with a later first day. A split that Massive shows more than two
  trading days late isn't noticed. So load a new file now and then.
- **A bar that is too new doesn't come.** It counts from a quarter of an hour after its end, because until then Massive
  can still add late trades to it. Massive says so of US shares; of coins it says nothing, and their bars wait just as
  long. A header `date` in the answer tells the time at Massive. In a browser that header can't be seen: then the reader
  asks Massive for the time. If the prices of your plan come with a delay, a bar counts from an hour after its end. And
  if no time is to be had, it counts once a later one has begun at least a quarter of an hour after its end, or once a
  day has passed by your computer's clock, which has to be right.

## Is something missing?

`facts["warning"]` has a sentence if a month has a pause that is too long, and is empty otherwise. To check the minute
bars from the example, continue with:

```python
from pineforge_data.coverage import month_coverage

parts = [facts]
coverage = month_coverage(parts, timeframe_ms=60_000, closes=True)
if coverage.warning:
    print(coverage.warning)
```

For several months, put each month's facts in `parts` in order, including empty months; `load` and `grow` return such a
list. Use the same market and bar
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
| `bad_response`, `quality` | the answer was cut off on its way, or its bars can't be right; it isn't your doing |
| `unknown_market`, `ambiguous_market` | no such pair, or more than one; write both currencies with a `/` |
| `invalid_request` | a kind, symbol, bar size or range that can't be, or one in which no bar is over yet |
