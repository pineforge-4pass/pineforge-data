# Feed your own trades to a live strategy

You have trades of your own: a broker's connection, a recording, a program.
`pineforge-live` reads them as lines on its standard input. In ten minutes you see it with invented ones.

## Get the runner

You need Linux on x86-64 and Docker. Take an empty folder and Bash. If a line fails, stop there.
The files are those of [the runner 2.0.2 with one repair](https://github.com/pineforge-4pass/pineforge-engine/releases/tag/live-2.0.2-repaired).

```sh
curl -sSfLO https://github.com/pineforge-4pass/pineforge-engine/releases/download/live-2.0.2-repaired/pineforge-live-2.0.2-repaired-linux-x86_64.tar.gz
curl -sSfLO https://github.com/pineforge-4pass/pineforge-engine/releases/download/live-2.0.2-repaired/pineforge-live-2.0.2-repaired-linux-x86_64.tar.gz.sha256
sha256sum -c pineforge-live-2.0.2-repaired-linux-x86_64.tar.gz.sha256
tar -xzf pineforge-live-2.0.2-repaired-linux-x86_64.tar.gz
export PATH="$PWD/pineforge-live-2.0.2-repaired-linux-x86_64/bin:$PATH"
```

## Build the strategy

Save as `observe.pine`. It logs confirmed minutes after warmup.

```pine
//@version=6
strategy("Observe a minute", overlay=true, calc_on_every_tick=true)
if barstate.isconfirmed and bar_index > 0
    log.info("OBSERVED " + str.tostring(time) + " " + str.tostring(open) + "/" + str.tostring(high) + "/" + str.tostring(low) + "/" + str.tostring(close) + "/" + str.tostring(volume))
```

Save as `warmup.csv`:

```csv
timestamp,open,high,low,close,volume
660000,41,45,40,43,7
```

```sh
library=$(mktemp -d) &&
docker run --rm --user "$(id -u):$(id -g)" \
  -v "$PWD/observe.pine:/in/strategy.pine:ro" \
  -v "$PWD/warmup.csv:/in/ohlcv.csv:ro" \
  -v "$library:/library" \
  -e PINEFORGE_BUILD_ONLY=1 -e PINEFORGE_WORK_DIR=/library \
  ghcr.io/pineforge-4pass/pineforge-release:2.0.2 &&
cp "$library/strategy.so" strategy.so
```

Look for `build complete; engine step not started`. After every change of the strategy, build it again like this,
in the folder with your `warmup.csv`.

## Close a minute by hand

```sh
pineforge-live run --strategy strategy.so --warmup warmup.csv \
  --input-tf 1 --script-tf 1 --mode ticks --symbol MADE:WAVE \
  --timezone UTC --session 24x7 --syminfo mintick=1 --syminfo currency=USD \
  --syminfo pointvalue=1 --syminfo mincontract=1 \
  --ledger live.sqlite --feed - --report-jsonl=delta
```

Paste these lines one at a time and press Enter after each. The first four give a JSON receipt each and no bar yet; the
fifth closes the minute.

```jsonl
{"type":"tick","ts":720000,"seq":1,"price":43,"qty":1}
{"type":"tick","ts":735000,"seq":2,"price":68,"qty":1}
{"type":"tick","ts":750000,"seq":3,"price":42,"qty":1}
{"type":"tick","ts":765000,"seq":4,"price":67,"qty":1}
{"type":"time","ts":780000}
```

Before closing input, look for the opening time and open/high/low/close/volume:

```text
[INFO] OBSERVED 720000 43/68/42/67/4
```

Press **Ctrl+D** on an empty line.

## Send trades from Python

Save as `my_feed.py` (Python 3, no packages). It sends two invented trades per second.
For your own source you replace `trades()`. Its numbers may be text, as many exchanges send them.

```python
import fcntl
import json
import os
import sys
import time
from pathlib import Path

SENT = Path("sent.jsonl")  # every line that went out
MINUTE = 60_000
BAR = 1 * MINUTE  # the bars of warmup.csv, as in --input-tf


def trades(start):
    """Your source: every trade from `start` on, in order, as (Unix ms, price, quantity).

    On a market that closes: only the trades of its hours, and each day's close as
    (close, None, None)."""
    ts = (start + 499) // 500 * 500
    while True:
        yield ts, 43 + (ts // 500) % 7, 1
        time.sleep(0.5)
        ts += 500


def feed(source, sent):
    sent.seek(0)
    text = sent.read()
    kept = text[: text.rfind("\n") + 1]
    sent.truncate(len(kept))  # a line that was cut off had not gone out yet
    print(kept, end="", flush=True)

    warmup = Path("warmup.csv").read_text().strip().splitlines()[-1]
    last = int(warmup.split(",")[0]) + BAR  # the first trade comes behind these bars
    known, end, seq = 0, last + MINUTE, 0
    for line in kept.splitlines():
        message = json.loads(line)
        if message["type"] == "tick":
            known = known + 1 if message["ts"] == last else 1
            last, seq = message["ts"], message["seq"]
        else:
            end = message["ts"] + MINUTE

    for ts, price, qty in source(last):
        if price is not None and float(price) <= 0:
            continue  # no trade on most markets; take this out if yours can trade there
        ts, qty = int(ts), None if qty is None else float(qty)
        if price is not None and ts == last and known:
            known -= 1  # this trade went out before the stop
            continue
        # A line that the runner refuses must not be kept: it would come again at every start.
        if price is not None and ts < max(last, end - MINUTE):
            raise ValueError(f"Time went backwards: {ts}, {price}, {qty}")
        if qty is not None and qty < 0:
            raise ValueError(f"A quantity below 0: {ts}, {price}, {qty}")
        messages = []
        if ts >= end:  # every minute before this moment is over
            end = ts // MINUTE * MINUTE + MINUTE
            messages.append({"type": "time", "ts": end - MINUTE})
        if price is not None:
            last, known, seq, price = ts, 0, seq + 1, float(price)
            messages.append({"type": "tick", "ts": ts, "seq": seq, "price": price, "qty": qty})
        for line in [json.dumps(message, allow_nan=False) for message in messages]:
            print(line, file=sent, flush=True)
            print(line, flush=True)


if __name__ == "__main__":
    with SENT.open("a+") as sent:
        try:
            fcntl.flock(sent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("my_feed.py is already running in this folder")
        try:
            feed(trades, sent)
        except (BrokenPipeError, KeyboardInterrupt):
            os._exit(0)  # the runner has stopped; every line is written
```

```sh
python3 my_feed.py | pineforge-live run --strategy strategy.so --warmup warmup.csv \
  --input-tf 1 --script-tf 1 --mode ticks --symbol MADE:WAVE \
  --timezone UTC --session 24x7 --syminfo mintick=1 --syminfo currency=USD \
  --syminfo pointvalue=1 --syminfo mincontract=1 \
  --ledger stream.sqlite --feed -
```

Watch for `OBSERVED` each minute. Press **Ctrl+C** to stop: the runner ends with its whole report in one long line.

A minute is over when a trade of a later one comes. So your source has to be complete and in order, and nobody asks
your computer's clock. In a quiet market a bar therefore closes only with the next trade, and what your strategy does
with it waits as long. When your source knows that everything up to a moment has come, let `trades()` say so with
`yield moment, None, None`: every bar in front of that moment closes at once. A minute without a trade makes no bar, as
on TradingView.

**On a market that closes, a share for example, let `trades()` bring only the trades of its hours, and say each close,
every day.**

- Leave out what comes before the opening, at the close or later. With 2.0.2 such trades make bars of their own: a waiting
  stop fills there, your script's orders leave there, and `session.islastbar` moves to the evening or stops coming, so an
  exit on the day's last bar leaves the next morning or never. If your run has taken such trades already, leaving them out
  from now on doesn't bring it back: look at your account first, for a position whose exit never came is still open there,
  then begin anew (below).
- The close is `yield close, None, None`, behind the day's last trade. Without it the day's last bar is over only with the
  next morning's first trade, and a `strategy.close` with `immediately=true` on that bar reaches you as late: you hold
  overnight. A market order without `immediately` fills with the next morning's first trade in any case, as on TradingView.

**For real orders ask your broker first what becomes of an order that comes behind the close,** for its market is closed
then, too. Many keep it until the next opening, so your account holds overnight all the same. If the position has to be
gone the same day, ask which order trades at the close and until when it has to be there. If your broker refuses such an
order, leave this line out: the run would count the position as closed, and your account would still hold it. Without the
line the order comes the next morning.

On a day that closes early go by that day's close, for the trades that you leave out and for the line, and give the command
its hours before the day comes (`session_corrections`, in the table below): without them it has no last bar, and such an
exit doesn't come at all. You can add such a day to a run that is going, before the day comes: stop it while the market is
closed, and start it again in the same folder with this option more. The ledger stays the same.

If your source is slow, wait a second or two before you say the close: a trade from before it that comes behind it stops
the program (`Time went backwards`), and again at every start. So let `trades()` leave out one that comes later still.

## Orders to an address

Nothing on this page sends an order anywhere. Before you give the runner an address for real orders (`--webhook-url`), read
[what is still open in live runs](https://github.com/pineforge-4pass/pineforge-engine/issues/1810), and do the six steps that
stand there under "Before you name an address for the orders", in their order.

**An order can come twice, also after a plain Ctrl-C, and one can be missing.** So the program at that address has to

- answer with 200 as soon as it has written a message down, and act on it then: the runner waits five seconds for an answer;
- act on the orders by their `sequence`, on each number of a run once (`deployment` names the run; every run counts from 1),
  also after a restart of its own, wait for a number that is missing, and wake you: until you have it sent, every later order
  waits, an exit too;
- begin a new file with each new ledger, for that one counts from 1 again: with the old file it would leave the new orders
  out, and nothing says so. With the program below another ending behind the address does the same, such as `/2`
  (step 5), and a word that you type right behind the stop of the old run (step 3).

[`live/receiver.py`](https://github.com/pineforge-4pass/pineforge-release/blob/main/live/receiver.py) is a small one that
does the first two, **but it only prints until you have written into its `cry()` what wakes you, a mail or a message to your
phone;** it keeps its file, `orders.db`, in the folder in which you start it. **If the address isn't a program of your own,
but a bridge to your broker, put this one in front of it** (for a run that is going on already that is a new address: stop it first, then begin anew by steps 3 and 5)**:**
the runner sends to it, and the call to your bridge goes into its `act()`. The lines for a bridge at an address of its own stand on
[the list on live runs](https://github.com/pineforge-4pass/pineforge-engine/issues/1810), under "From `live/receiver.py` to your own program";
what `act()` has to say if the bridge refuses the order or doesn't answer stands there and at the receiver's top. That holds as far as
your bridge itself works on one order after the other.

**The runner tries an order three times and then gives it up:** within some ten seconds if nobody listens at the address,
within some twenty if your program stays silent. An answer from 200 to 299 counts as taken; after any other it doesn't try
again at all. **A stop, also by Ctrl-C, gives up the tries that are still open, so an order can be lost behind a single one.**
If it was the last one, your program can't see that it is missing. **So read the runner's last lines at each stop, before you
start again, and its first ones at each start:** they name the orders that haven't arrived, and the command that sends just
these, at today's price; type it with the runner stopped, and only if the next paragraph allows it. How to let such a command run every minute beside the
repaired runner stands in the same list, under "Orders that leave at one moment, in their order". **Is yours the one from
2.0.2, without the repair? Take the one from the top of this page in its place, your ledger stays:** the old one says nothing of
such orders, and its `redeliver` without `--failed-only` sends every order of the run again.

**Use `redeliver` only if your program waits for the missing number and leaves out a number that it has had, and you haven't
dealt that order by hand.** If you have, do steps 3 and 5 again, with the run stopped: your program would wait for that
number for good. If it acts on each message as it comes, it has acted on the later ones already; take that for granted if
the address isn't a program of your own. Then don't send the missing one: an entry that comes behind its own exit opens a
position that the run has long closed. Do steps 3 and 5 again instead, at once: if the lost one was an exit, your account
still holds a position that nobody closes any more.

## Stop, and go on later

**If the runner has an address for real orders, decide before you start again:** what you missed sends its orders now, at
today's price, as late as the stop was long, and all at one moment: they can reach you the wrong way round. If one of these orders comes out of a price that is a minute old or more, the runner first says how many there are and how old the oldest price is, and sends them thirty seconds later
(after a long stop in several goes, each named by itself); Ctrl-C in that time keeps them back. If that is too late, **if your receiver doesn't leave out a number that it has had (an order that was on its way at the stop comes a second
time),** or if it doesn't act on them in the order of their `sequence`, begin anew by steps 3 and 5 of
[the six steps](https://github.com/pineforge-4pass/pineforge-engine/issues/1810), for your account still holds what the
old run held.

Else (not with a run that has taken trades from outside its market's hours: begin that one anew, below) start the same
command again, **in the folder of this run, the one with its ledger and its `sent.jsonl`.** A new
terminal doesn't find the runner at first: go to the folder in which you unpacked it, type the line with `export PATH`
again, and come back before you start. If you have begun anew since then, these are two folders: in the runner's the old
`sent.jsonl` still lies, and with an address the command would send all orders of that old time from there (the runner names
them first, for thirty seconds: Ctrl-C then).

`stream.sqlite` has everything that the runner has seen, and `sent.jsonl` every line that the program has sent; it sends
them once more, and no trade counts twice. The strategy goes on with its variables and its open position. `trades()` is told
the time of the last trade that went out. It has to bring every trade of the market's hours from that moment on, that one
too, and each close in between: several can have the same time, and the program leaves out those that it knows.
`stream.sqlite` grows by 1 to 2 KB a trade.

**Begin anew in a new folder, and stop the old run first:** beside the new one it goes on sending, each order is dealt
twice, and no screen says a word of it. You have to begin anew if your run has taken trades from outside its market's hours, or if your source
can't bring what was traded in between, because the runner can't know that something is missing. Put `strategy.so`, `my_feed.py` and a `warmup.csv` up to now into an empty folder;
this file begins with the same bar as the old one. Start your command there, in the same terminal; if it has an address, without it
(step 3). The strategy begins with what those bars give it: its variables, and the position that it would have opened
there. The one that it really had is lost. Its bars can differ, too: a minute without a trade makes none live, but has a
row in `warmup.csv`, so an average over bars can come out otherwise.

**For real orders go on in that same folder (step 5):** stop the command and start it once more, with the address, with
another name for the ledger, `--ledger orders.sqlite`, and with a new file for your receiver (with `live/receiver.py` write
`/2` behind the address instead, and `/3` the next time: for it that is another run; the word of step 3 has left out what of
the old run still waited there). `sent.jsonl` and `warmup.csv`
stay as they are: the trades since step 3 began have to come once more. Their orders are the ones that step 4 has shown you: the
runner names them once more and sends them thirty seconds later. **From the stop of the old run until step 5 no order
leaves, no stop either: if your account holds something in that time, watch it yourself.**

**Never start a new ledger with an address beside a `sent.jsonl` from before step 3:** it gets every trade from the file's first line
on, and all orders of that time leave, thirty seconds after the runner has named them. The same happens if your command has run without an address until now and you
add one: the runner refuses the old ledger then (`native ledger deployment identity or schema mismatch`). Don't just take a new
one: begin anew in a new folder, as above.

**Have you changed the strategy?** With an address: a new folder, as above. To look at it only, leave the address out and
write `--ledger look.sqlite`: the new one gets every trade in `sent.jsonl` from the first on.

If the runner refuses a line, mend `trades()`, and take that line and all behind it out of `sent.jsonl`: what stands there
is sent at every start. If it says `input conflicts with committed prefix`, `sent.jsonl` and the ledger no longer have the
same lines, for example after a power cut: begin anew.

## For your own market

`mintick`, `mincontract`, `pointvalue`, `currency` and `type` go into the command with `--syminfo`, such as
`--syminfo type=stock`.

| What | What it needs |
| --- | --- |
| `warmup.csv` | The finished minutes before your first trade, with the time at which each one opens, in Unix milliseconds. The strategy needs at least as many as it looks back on: 200 for an average of 200. No minute of the market's hours may be missing, and none from outside of them may be in it: the runner refuses that. One without a trade gets the last price four times and the volume 0. Many exchanges give the minute that still runs as the last row: leave it out. The strategy trades on these bars as well, so it can hold a position before your first trade comes. |
| your first trade | It comes in the minute behind the last line of `warmup.csv`; after a night the market's next opening will do. `trades(start)` has to begin at `start`: an earlier trade stops the program (`Time went backwards`), and nobody reports a hole behind it. |
| your settings | `--input "Length=9"` for each input, `--override default_qty_type=fixed --override default_qty_value=1` for the size. What you gave a backtest in `PINEFORGE_INPUTS` or `PINEFORGE_OVERRIDES` doesn't reach this program, and it doesn't say so. |
| `--symbol` | Exchange and name, as `syminfo.tickerid` has them |
| `mintick`, `mincontract` | The smallest step of a price, and the smallest order |
| `pointvalue` | What one point of one contract is worth: 1 for shares and coins |
| `currency` | The currency of the prices |
| `type` | `stock`, `futures`, `forex` or `crypto`, for a script that asks for `syminfo.type`; it is `crypto` unless you say so. Another word isn't refused, and your script sees that one. |
| `--timezone`, `--session` | The market's clock and hours: `America/New_York` and `0930-1600`. Trades from outside these hours have to stay out, see "On a market that closes" above. |
| days off | `--syminfo session_holidays=20270101` for each day off (New Year's Day, the next one in most markets), and for each short day its hours: `--syminfo session_corrections=20261224=0930-1300` |
| `--input-tf`, `--script-tf` | The chart's bars in minutes, the same number in both. For `5`, `warmup.csv` has bars of five minutes, and the program says `BAR = 5 * MINUTE`. Hourly bars of a share open at 9:30, 10:30 and so on: a history at full hours is refused. |

## What goes in

One JSON object per line. Flush each line. Only `qty` is optional.

| Line | Field | Meaning |
| --- | --- | --- |
| Both | `type` | `tick` (trade) or `time` (complete before this point) |
| Both | `ts` | UTC Unix milliseconds, integer, never backwards |
| Tick | `seq` | Positive integer, up by one per trade |
| Tick | `price` | Price in quote currency per base unit |
| Tick | `qty` | Nonnegative base units; absent or null means unknown volume |

## What doesn't go

- No `request.security`, `varip` or `process_orders_on_close=true` in this tick mode.
- Nothing here sends an order anywhere: see "Orders to an address" above.
- No automatic gap filling: look for gaps and doubles **before** you number the trades.
- A trade at a price of 0 or below: the program leaves it out, because the run would take it for a real price. If your
  market can trade there, take that line out.
