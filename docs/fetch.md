# Download years of candles

[Check a price file](price-check.md) · [Backtest](backtesting.md)

One command writes the candles of one market into one price file, straight from the
exchange. No account, no key. Choose [Binance](#binance), [Bybit](#bybit),
[Coinbase](#coinbase) or [OKX](#okx). Each has terms of its own for its prices, linked in
its part of this page: read them first.

```bash
pineforge-fetch BINANCE:BTCUSDT.P 1m 2021-01-01 2026-01-01 -o btc.csv
```

That is every minute of Bitcoin's perpetual at Binance from 1 January 2021 to 31 December
2025. If it stops on the way, start the same command again: it goes on where it was.

## Get it

You need Python 3.11 or newer; `python3 --version` shows yours. If it is older, as the one
that comes with Apple's developer tools usually is, take a newer one from
[python.org](https://www.python.org/downloads/).

On Linux and macOS, use a virtual environment. On Ubuntu and Debian first:
`sudo apt install python3-venv`. Ubuntu 22.04 comes with Python 3.10, which is
too old: install `python3.11-venv` there, and write `python3.11 -m venv .venv` below.

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install --upgrade pineforge-data
```

On Windows, in PowerShell:

```powershell
py -m venv .venv
.venv\Scripts\pip install --upgrade pineforge-data
.venv\Scripts\pineforge-fetch BINANCE:BTCUSDT.P 1h 2025-01-01 2026-01-01 -o btc.csv
```

Put `.venv\Scripts\` before the other `pineforge-` commands on this page as well.
You don't need to activate the environment.

`pineforge-fetch` runs on Linux (x86_64 and ARM, glibc 2.28 or newer), macOS and
Windows (x86_64). On other systems everything else in the package works, and this
command says that it isn't there.

## What you name

| | |
|---|---|
| the market | exchange and name as a TradingView chart writes them, `BINANCE:BTCUSDT` for the spot market, `BINANCE:BTCUSDT.P` for the perpetual. The exchange's own name works as well; where the spot market and the perpetual share it, as at Binance and Bybit, you get the spot market |
| the size of a bar | `1m` to `1d`, depending on the exchange; `1s` for Binance spot and [OKX](#okx). `5`, `60` and `D` from the chart are understood. [Other lengths](#bars-of-other-lengths) are made of these |
| the first day | such as `2021-01-01`, in UTC; with a time of day `2021-01-01T08:00Z` or `2021-01-01T16:00+08:00` |
| the day behind the last one | not in the file any more. Leave it out for everything up to the last finished bar |

`-o FILE` names the price file. Without it the name is made of the market, the size and the
days. It includes the exchange and keeps the letters of any alphabet. Times other than midnight
in UTC are included too, as in `BINANCE-BTCUSDT-1m-2024-02-08T0100-2024-02-09.csv`.
`--overwrite` lets the command replace a file that is there, and `--append` adds what is new
to it, [every day](#the-same-file-every-day) if you like. `--json` prints the result for
programs. You don't know a market's name? This lists all that fit:

```bash
pineforge-fetch --markets BINANCE:pepe
```

## What you get

A file with the columns `timestamp,open,high,low,close,volume`. The bars are the exchange's
own, as it publishes them, digit by digit. The timestamp is the time at which the bar opens, in
milliseconds (UTC). Each bar stands there once, in order, and none that wasn't finished yet: a bar
counts as finished half a minute after its end, because the exchange can still add trades to it
in the first seconds.

At the end the command says how many bars came, from when to when, and **what is missing**.
If the file starts later than you asked, the command names the first bar it found.
It distinguishes two kinds of gaps:

- The market didn't exist yet, or no longer: those days lie before its first bar or after its
  last one.
- The exchange has no bar there. It was asked twice.

For a minute in which nobody traded, Binance, Bybit and OKX write a bar with the volume 0.
Coinbase mostly writes none.

For [Binance](#binance), the command also tells you if it could not compare some bars or
hours. A file can have every bar and still lack trades.

If the exchange doesn't answer, there is no finished file, so an incomplete one never looks
like a whole one.

Now and then an exchange shows minutes without a trade that it fills hours later. If a
market that otherwise trades all the time stands still in your file for ten bars or more,
the command names the place; at [Coinbase](#coinbase), where most such minutes have no bar,
it only counts them. Download such recent days once more the next day.

## If it stops

A closed laptop, a lost connection, Ctrl-C: what has come stays beside your file, in
`btc.csv.fetching` and `btc.csv.fetching.json`. The same command goes on from there, and the
finished file is the same as one made in one go. To begin anew, delete these two.

## The same file, every day

```bash
pineforge-fetch BINANCE:BTCUSDT.P 1m 2021-01-01 -o btc.csv --append
```

The first time, this loads everything from the first day on. After that, the same line adds
what is new behind the last bar and says how many bars came. If it didn't run for a while, it
fills in those days, too. It adds only at the end: for an earlier first day load the file anew
with that day and `--overwrite`.

It also asks for the end of the file once more: for up to a day of bars, at least ten and at
most 1,000. An exchange can still fill in a minute hours later. Of each bar the one with more
volume counts, and with the same volume the exchange's; the command says how many bars have
changed. Nothing in front of that is touched, and no bar is taken out. If more than half of the
file's bars with a trade are other ones at the exchange, the file belongs to another market or
has bars of another size. The command says so and leaves it as it is.

If it stops on the way, your file is whole, as it was before, and the same line goes on from
there. While it works, it needs room on the disk for the file a second time.

To let your computer do this every day, on Linux and macOS type `crontab -e` and add one line,
with your own folder:

```text
17 1 * * * cd /home/me/prices && .venv/bin/pineforge-fetch BINANCE:BTCUSDT.P 1m 2021-01-01 -o btc.csv --append >> fetch.log 2>&1
```

On a Mac take a folder outside of Documents, Desktop and Downloads: `cron` isn't let into
those. On Windows two lines, in PowerShell:

```powershell
$a = New-ScheduledTaskAction -Execute cmd -Argument "/c .venv\Scripts\pineforge-fetch.exe BINANCE:BTCUSDT.P 1m 2021-01-01 -o btc.csv --append >> fetch.log 2>&1" -WorkingDirectory "C:\my prices"
Register-ScheduledTask btc-prices -Action $a -Trigger (New-ScheduledTaskTrigger -Daily -At 08:17) -Force
```

Typed again with another hour, they change the task; `Unregister-ScheduledTask btc-prices` ends it.

Take a minute of your own in place of 17: at the full hour many programs ask an exchange at
once. The computer has to be running at that time, and on Windows such a task starts only while
you are logged in and the computer isn't running on battery. What it missed comes with the next
run. What the command said stands in `fetch.log`, each run with its time. Look into it after the
first day: if there is no such file, the line didn't find its folder.

For a backtest of all that has come so far, name an `--end` that lies ahead, such as
`2030-01-01T00:00:00Z`.

Binance puts each month into its archive afterwards, and on a few days a year the archive
[differs](#binance) from what Binance had answered before. A whole download compares the two;
the daily line comes before the month is there. So load the file anew now and then, with
`--overwrite` in place of `--append`.

## Check it, and run a strategy on it

[`pineforge-check`](price-check.md) looks for what is wrong in a price file:

```bash
pineforge-check btc.csv
```

A backtest has to know the smallest step of a price. `--market-file` writes it down for you,
with the size step, both currencies and the point value. With `--append` only a finer step takes
the place of the one that stands there.

If you already have a `btc.csv`, use a new name for this example and put that name
in `btc-bars.json` below.

```bash
pineforge-fetch BINANCE:BTCUSDT.P 1h 2025-01-01 2026-01-01 -o btc.csv --market-file btc.json
```

[`pineforge-backtest`](backtesting.md) takes it with `--syminfo btc.json`, and the price file
through the [CSV provider](providers/csv.md). It runs the strategy in Docker, which has to be
installed and running:

```bash
echo '{"path": "btc.csv"}' > btc-bars.json
pineforge-backtest --pine strategy.pine --provider csv --provider-config btc-bars.json --venue BINANCE --symbol BTCUSDT.P --timeframe 1h --start 2025-01-01T00:00:00Z --end 2026-01-01T00:00:00Z --syminfo btc.json --output report.json
```

At the end it gives the trade count, net profit, number of bars and when the last bar began
in UTC. The full report is in `report.json`; an older report of that name is replaced.

### Bars of other lengths

No exchange has bars of every length. Load the longest ones that fit into yours, and let the
backtest join them:

| Your bars | Load | Say to the backtest |
|---|---|---|
| 4 hours, at Coinbase | `1h` | `--timeframe 1h --script-timeframe 4h` |
| 8 hours, at Bybit or OKX | `4h` | `--timeframe 4h --script-timeframe 8h` |
| 45 minutes | `15m` | `--timeframe 15m --script-timeframe 45m` |
| 3 days, 2 days, a week | `1d` | `--timeframe 1d --script-timeframe 3D`, `2D` or `1W` |

It joins days as a TradingView chart does: two- and three-day bars begin anew each 1 January,
weeks on Monday. Let the file begin on a 1 January (for weeks on a Monday), so that the first
bar is whole.

## Binance

**Before you download, read Binance's own terms: they say what you may use the data for,
and whether you may pass them on.**
[Binance's terms](https://www.binance.com/en/terms)

- **Markets:** spot, such as `BINANCE:BTCUSDT`, and the perpetuals, such as
  `BINANCE:BTCUSDT.P`; those on gold, oil, shares and indexes as well, such as
  `BINANCE:XAUUSDT.P`. They trade around the clock, too.
- **A name that was listed twice.** A file begins with the first bar that Binance's API has of a
  market. The archive can have older files under the same name, from an earlier listing and
  sometimes of another coin, as with `LITUSDT.P` until 2025. They aren't in your file. The API
  itself can join two coins, too: in spot `LUNAUSDT`, the bars from 31 May 2022 on are another
  coin's: begin your file there, or end it before.
- **What this command doesn't have:** those earlier listings, and perpetuals that Binance has
  taken off its list after their end. From the United States Binance answers no question about
  perpetuals at all. For all three, `fetch_bars.py` in the repository's
  [`scripts`](https://github.com/pineforge-4pass/pineforge-data/tree/main/scripts) folder loads
  what the public archive has. Some of those files lack trades on a few days
  ([the days that we know of](https://github.com/pineforge-4pass/pineforge-engine/issues/1812)).
- **Sizes:** `1m`, `3m`, `5m`, `15m`, `30m`, `1h`, `2h`, `4h`, `6h`, `8h`, `12h` and `1d`; for
  spot `1s` as well. [Other lengths](#bars-of-other-lengths) are made of these.
- **Where they come from:** bars come out of the month files in Binance's public archive, also
  for a part of a month, and each file is held against its published checksum; `1s` comes out
  of the day files. Where a file isn't there, the command asks Binance's public API.
- **Days on which the two differ.** On a few days, such as 28 October 2024, bars in the archive
  are empty or cut off while the API has more of their trades; now and then it is the other way
  round.
  The command holds each month against the API's hourly bars. Where the two don't add up to
  the same, it asks the API for the bars as well, takes of each the one with more volume, and
  names these days, so that two people can see why their files differ. This doesn't find a bar
  with the same volume and another price in the two; we met one in 28,848. `--json` lists the
  stretches in `mended`.
- **What could not be verified.** In `--json`, `doubtful` lists stretches by first and last
  opening in UTC milliseconds, count and kind. `thin` counts bars in hours still short by
  more than 1% of the volume Binance reports for that hour. `uncompared` counts hours
  without an hourly reference. When the command compares individual bars instead,
  `uncompared_bars` counts bars the API didn't return. The archive's bars stay in the file.
- **The volume** counts coins.

## Bybit

**Before you download, read Bybit's own terms: they say what you may use the data for,
and whether you may pass them on.**
[Bybit's terms](https://www.bybit.com/en/help-center/article/Terms-of-Service)

```bash
pineforge-fetch BYBIT:BTCUSDT.P 1h 2025-01-01 2026-01-01 -o btc-bybit.csv --market-file btc-bybit.json
```

- **Markets:** spot, such as `BYBIT:BTCUSDT`, and the perpetuals against USDT and USDC, such as
  `BYBIT:BTCUSDT.P`.
- **Sizes:** `1m`, `3m`, `5m`, `15m`, `30m`, `1h`, `2h`, `4h`, `6h`, `12h` and `1d`.
  [Other lengths](#bars-of-other-lengths) are made of these.
- **The volume** counts coins.

## Coinbase

**Before you download, read Coinbase's own terms: they say what you may use the data for,
and whether you may pass them on.**
[Coinbase's terms](https://www.coinbase.com/legal/market_data)

```bash
pineforge-fetch COINBASE:BTCUSD 1h 2025-01-01 2026-01-01 -o btc-coinbase.csv --market-file btc-coinbase.json
```

- **Markets:** spot, such as `COINBASE:BTCUSD`.
- **Sizes:** `1m`, `5m`, `15m`, `1h`, `6h` and `1d`.
  [Other lengths](#bars-of-other-lengths) are made of these.
- **Minutes without a trade** mostly have no bar at Coinbase. The command counts the missing
  ones and doesn't list them, even where a busy market stood still; `--json` has the number
  in `missing_bars`.
- **The volume** counts coins.

## OKX

**Before you download, read OKX's own terms: they say what you may use the data for,
and whether you may pass them on.**
[OKX's terms](https://www.okx.com/help/terms-of-service)

```bash
pineforge-fetch OKX:BTCUSDT.P 1h 2025-01-01 2026-01-01 -o btc-okx.csv --market-file btc-okx.json
```

- **Markets:** spot, such as `OKX:BTCUSDT`, and the perpetuals against USDT, such as
  `OKX:BTCUSDT.P`.
- **Sizes:** `1s`, `1m`, `3m`, `5m`, `15m`, `30m`, `1h`, `2h`, `4h`, `6h`, `12h` and `1d`.
  [Other lengths](#bars-of-other-lengths) are made of these.
- **Bars of six hours and longer** are cut by UTC. OKX's own chart can also show them by the
  clock of Hong Kong; then the numbers differ.
- **The volume** counts coins, for the perpetuals too.
