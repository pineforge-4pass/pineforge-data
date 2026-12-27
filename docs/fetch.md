# Download years of candles

[Check a price file](price-check.md) · [Backtest](backtesting.md)

One command writes the candles of one market into one price file, straight from the
exchange. No account, no key.

```bash
pineforge-fetch BINANCE:BTCUSDT.P 1m 2021-01-01 2026-01-01 -o btc.csv
```

That is every minute of Bitcoin's perpetual at Binance from 1 January 2021 to 31 December
2025. If it stops on the way, start the same command again: it goes on where it was.

## Get it

In a virtual environment (recent Linux systems refuse `pip` in the system's Python).
On Ubuntu and Debian first: `sudo apt install python3-venv`.

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install pineforge-data
```

`pineforge-fetch` runs on Linux (x86_64 and ARM, glibc 2.28 or newer), macOS and
Windows (x86_64). On other systems everything else in the package works, and this
command says that it isn't there.

## What you name

| | |
|---|---|
| the market | exchange and name as a TradingView chart writes them, `BINANCE:BTCUSDT` for the spot market, `BINANCE:BTCUSDT.P` for the perpetual. The exchange's own name works as well |
| the size of a bar | `1m`, `5m`, `1h`, `1d` or another one that the exchange has; `5`, `60` and `D` from the chart are understood |
| the first day | such as `2021-01-01`, in UTC |
| the day behind the last one | not in the file any more. Leave it out for everything up to the last finished bar |

`-o FILE` names the price file, `--overwrite` lets it replace one that is there, `--json`
prints the result for programs. You don't know a market's name? This lists all that fit:

```bash
pineforge-fetch --markets BINANCE:pepe
```

## What you get

A file with the columns `timestamp,open,high,low,close,volume`. The timestamp is the time
at which the bar opens, in milliseconds (UTC). The numbers are the exchange's own, digit by
digit. Each bar stands there once, in order, and none that wasn't finished yet.

At the end the command says how many bars came, from when to when, and **what is missing**.
There are two kinds:

- The market didn't exist yet, or no longer: those days lie outside of what the exchange has.
- The exchange has no bar there. It was asked twice. Some exchanges write none for a minute
  in which nobody traded; the command says so.

If the exchange doesn't answer, there is no finished file, so an incomplete one never looks
like a whole one.

Now and then an exchange shows minutes without a trade that it fills hours later. If a
market that otherwise trades all the time stands still in your file, the command names the
place. Download such recent days once more the next day.

## If it stops

A closed laptop, a lost connection, Ctrl-C: what has come stays beside your file, in
`btc.csv.fetching` and `btc.csv.fetching.json`. The same command goes on from there, and the
finished file is the same as one made in one go. To begin anew, delete these two.

## Check it, and run a strategy on it

[`pineforge-check`](price-check.md) looks for what is wrong in a price file:

```bash
pineforge-check btc.csv
```

A backtest has to know the smallest step of a price. `--market-file` writes it down for you,
with the size step and both currencies:

```bash
pineforge-fetch BINANCE:BTCUSDT.P 1h 2025-01-01 2026-01-01 -o btc.csv --market-file btc.json
```

[`pineforge-backtest`](backtesting.md) takes it with `--syminfo btc.json`, and the price file
through the [CSV provider](providers/csv.md):

```bash
echo '{"path": "btc.csv"}' > bars.json
pineforge-backtest \
  --pine strategy.pine \
  --provider csv --provider-config bars.json \
  --venue BINANCE --symbol BTCUSDT.P --timeframe 1h \
  --start 2025-01-01T00:00:00Z --end 2026-01-01T00:00:00Z \
  --syminfo btc.json \
  --output report.json
```

## Binance

**Before you download, read Binance's own terms: they say what you may use the data for,
and whether you may pass them on.**
[Binance's terms](https://www.binance.com/en/terms)

- **Markets:** spot, such as `BINANCE:BTCUSDT`, and the perpetuals, such as
  `BINANCE:BTCUSDT.P`; those on gold, oil, shares and indexes as well, such as
  `BINANCE:XAUUSDT.P`. They trade around the clock, too.
- **Sizes:** `1m`, `3m`, `5m`, `15m`, `30m`, `1h`, `2h`, `4h`, `6h`, `8h`, `12h`, `1d`, `3d`
  and `1w`; for spot `1s` as well.
- **Where they come from:** whole months out of the archive that Binance publishes, each held
  against its published sum, and the rest from its public interface.
- **Days on which the two differ.** On a few days, such as 28 October 2024, bars in the archive
  are empty or cut off while the interface has their trades; now and then it is the other way
  round. The command holds each month against the interface's hours. Where they don't fit it
  asks for the bars and takes of each the one with more volume, and it names these days, so
  that two people can see why their files differ. `--json` lists the bars themselves.
- **The volume** counts coins.
