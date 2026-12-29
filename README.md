# PineForge Data

[![PyPI](https://img.shields.io/pypi/v/pineforge-data.svg)](https://pypi.org/project/pineforge-data/)
[![Python](https://img.shields.io/pypi/pyversions/pineforge-data.svg)](https://pypi.org/project/pineforge-data/)
[![CI](https://github.com/pineforge-4pass/pineforge-data/actions/workflows/ci.yml/badge.svg)](https://github.com/pineforge-4pass/pineforge-data/actions/workflows/ci.yml)
[![Documentation](https://img.shields.io/badge/docs-GitHub%20Pages-blue)](https://pineforge-4pass.github.io/pineforge-data/)

> **The price step of your market.** From an exchange (`--provider ccxt`) there is nothing to do: `pineforge-backtest` takes the price step, the smallest order size and both currencies out of the exchange's own list. With a file or a database of your own name your market yourself, `--syminfo market.json`, for a currency pair with `{"type": "forex", "mintick": 0.00001, "session": "1700-1700:23456", "timezone": "America/New_York"}` in it: that is the kind of the market, its price step, its hours and their time zone; days off can stand there, too ([how to write that file](https://github.com/pineforge-4pass/pineforge-release#say-which-market-it-is)). The same goes for the few exchanges that name no fixed step, such as Bitfinex and Bithumb. If nobody names a step, the run counts in whole cents and says so.
>
> **Up to version 0.6.3 every run of `pineforge-backtest` counted in whole cents and didn't say so.** Coins and currency pairs with a smaller step, such as DOGE, SHIB and PEPE, got no trades or trades at wrong prices. Where the step is larger, such as 0.1 for Bitcoin's perpetual, stops and targets that a script gives in steps lay too close. Run such backtests again. The result of others can change a little as well, because sizes now follow the exchange's own step.

<!-- two separate notes -->

> **Coinbase's own bars:** outside the busiest markets a bar can hold trades that were made after its end, some of them many minutes later. Its close is then a later price, and in the quietest markets such a trade counts again in the one-minute bar to which it belongs. We compared the one-minute bars of 14 October and 9 December 2026 with the single trades. The close was another one in fewer than 1 of 100 bars of BTC-USD, 8 of LTC-USD, 23 of LINK-USD, 34 of BAT-USD, and 38 to 43 of FARM-USD, SNX-USD and CHZ-USD. The largest difference was 0.1 to 0.3 percent in the first three markets and 1.3 to 4.6 percent in the others. In the last five markets hourly bars differ even more often, and at least half of the daily bars do (compared over longer stretches of October and December). Bars made of Coinbase's single trades are right; this package doesn't make them yet.

Fetch normalized market data and run raw PineScript strategies through
PineForge.

PineForge Data provides Python adapters for exchanges, CSV files, SQLite, and
SQLAlchemy-compatible databases. Its backtest harness sends normalized OHLCV
to the `pineforge-release` container, which transpiles the PineScript, compiles
it, and runs `pineforge-engine`.

```text
exchange / CSV / database
          ↓
    pineforge-data
          ↓
 pineforge-release container
          ↓
     backtest report
```

The provider layer is Python-only. You do not need a C++ compiler, Git
submodules, or local engine and codegen checkouts.

## Quick start

You need Python 3.11 or newer. Docker is required only for backtests; fetching
and normalizing data does not use Docker.

### 1. Install an exchange provider

Use a virtual environment: recent systems, Ubuntu 24.04 among them, have no
`python` and refuse `pip` in the system's Python (`externally-managed-environment`).
On Ubuntu and Debian first: `sudo apt install python3-venv`. Ubuntu 22.04 comes with
Python 3.10, which is too old: install `python3.11-venv` there, and write
`python3.11 -m venv .venv` below.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install 'pineforge-data[ccxt]'
```

### 2. Fetch confirmed OHLCV

```python
import asyncio

from pineforge_data import BarRequest, CcxtProvider


async def main() -> None:
    async with CcxtProvider("bitstamp") as provider:
        market = await provider.resolve_market("BTC/USD")
        bars = await provider.fetch_bars(
            BarRequest(
                instrument=market.instrument,
                timeframe="15m",
                start_ms=1_751_328_000_000,
                end_ms=1_751_414_400_000,
            )
        )
        print(bars[-1])


asyncio.run(main())
```

Symbols are resolved through the provider catalog. For example, CCXT spot
`BTC/USDT` and linear swap `BTC/USDT:USDT` are distinct instruments with
different contract metadata.

### 3. Backtest raw PineScript

Save a strategy as `strategy.pine`:

```pinescript
//@version=6
strategy("SMA cross", initial_capital=10000, default_qty_type=strategy.percent_of_equity, default_qty_value=10)

fast = ta.sma(close, 2)
slow = ta.sma(close, 4)

if ta.crossover(fast, slow)
    strategy.entry("Long", strategy.long)

if ta.crossunder(fast, slow)
    strategy.close("Long")
```

Then run:

```bash
pineforge-backtest \
  --pine strategy.pine \
  --provider ccxt \
  --venue bitstamp \
  --symbol BTC/USD \
  --timeframe 15m \
  --start 2025-07-01T00:00:00Z \
  --end 2025-07-08T00:00:00Z \
  --warmup-bars 100 \
  --output report.json \
  --pretty
```

The first run pulls the exact release and digest in `DEFAULT_RELEASE_IMAGE`.
Each report names the release that it ran with, as `runtime.release_version`.
The runtime and server defaults advance together through a tested release PR;
the [release guide](docs/releasing.md) describes the automated gates.
Results can differ between releases, notably for scripts
that omit their capital or order size; the
[runtime image policy](https://pineforge-4pass.github.io/pineforge-data/backtesting/#runtime-image-policy)
explains why and how to pin another release with `--runtime-image`.
The JSON report includes trades, performance
statistics, the equity curve, data provenance, and exact runtime versions. The
strategy is compiled inside an isolated Docker container; the provider and its
credentials remain on the host.

## Bring your own data

PineForge does not require a fixed table definition. Local providers inspect
headers or reflected database columns at runtime, infer common OHLCV names,
and accept an explicit mapping when your schema uses different names. Install
into a virtual environment, as in the quick start.

| Source | Install | Guide |
|---|---|---|
| CSV | `pip install pineforge-data` | [CSV API](https://pineforge-4pass.github.io/pineforge-data/providers/csv/) |
| SQLite | `pip install pineforge-data` | [SQLite API](https://pineforge-4pass.github.io/pineforge-data/providers/sqlite/) |
| SQLAlchemy database | `pip install 'pineforge-data[database]'` plus a database driver | [SQLAlchemy API](https://pineforge-4pass.github.io/pineforge-data/providers/sqlalchemy/) |
| CCXT exchange | `pip install 'pineforge-data[ccxt]'` | [CCXT API](https://pineforge-4pass.github.io/pineforge-data/providers/ccxt/) |

The same `pineforge-backtest` command supports `--provider csv`, `sqlite`, and
`sqlalchemy`. See the [backtesting guide](https://pineforge-4pass.github.io/pineforge-data/backtesting/)
for provider configuration, warmup behavior, strategy inputs, reports, and
local versus remote execution.

## Download years of candles

```bash
pineforge-fetch BINANCE:BTCUSDT.P 1m 2021-01-01 2026-01-01 -o btc.csv
```

One command writes the candles of one market at Binance, Bybit, Coinbase or OKX into one price file,
as the exchange has them. If it stops, the same command goes on where it was. At the end it says
what is missing. No account, no key. It runs on Linux, macOS and Windows; the
[guide](https://pineforge-4pass.github.io/pineforge-data/fetch/) has the rest.

## Load price files with a script

Two single files in this repository's
[`scripts`](https://github.com/pineforge-4pass/pineforge-data/tree/main/scripts)
folder load bars from Binance's public archive straight to your computer. They
run on Python 3.8 or newer, without this package, an account, or a key.

`fetch_bars.py` writes the bars of any Binance market into one CSV file. Name
the symbol as TradingView writes it, the timeframe, the first day, and the day
after the last one. `pineforge-backtest` reads the file with `--provider csv`.

```bash
python3 scripts/fetch_bars.py BINANCE:ETHUSDT.P 15m 2025-01-01 2026-01-01 -o bars.csv
```

On a few days the archive's files lack trades that Binance's public API has.
The script compares every file with the API. Of two versions of a bar it takes
the one with more volume, and it names the days on which it took bars from the
API. If the API gives no answer, the bars stay as the archive has them, and the
script says so.

`fetch_prices.py` builds the eight price files that PineForge's checks,
benchmarks, and tutorial read, the same to the byte everywhere. It loads about
274 MB.

```bash
python3 scripts/fetch_prices.py prices
```

## Documentation

| I want to… | Read… |
|---|---|
| Install and run the first request | [Getting started](https://pineforge-4pass.github.io/pineforge-data/getting-started/) |
| Download years of candles from an exchange | [Download candles](https://pineforge-4pass.github.io/pineforge-data/fetch/) |
| Look up Python classes and signatures | [API reference](https://pineforge-4pass.github.io/pineforge-data/api/) |
| Choose or configure a provider | [Provider catalog](https://pineforge-4pass.github.io/pineforge-data/providers/) |
| Understand instruments, contracts, and bars | [Data model](https://pineforge-4pass.github.io/pineforge-data/data-model/) |
| Run and reproduce backtests | [Backtesting](https://pineforge-4pass.github.io/pineforge-data/backtesting/) |
| Deploy the concurrent compile/backtest service | [FastAPI server](https://pineforge-4pass.github.io/pineforge-data/server/) |
| Implement a broker or exchange adapter | [Provider contract](https://pineforge-4pass.github.io/pineforge-data/provider-contract/) |

## Contributing

Community providers are welcome. Keep vendor SDKs and schemas inside the
adapter, resolve instruments through the upstream market catalog, normalize
timestamps to Unix milliseconds, and add deterministic offline tests.

On Ubuntu and Debian first: `sudo apt install python3-venv`. Ubuntu 22.04 comes with
Python 3.10, which is too old: install `python3.11-venv` there, and write
`python3.11 -m venv .venv` below.

```bash
git clone https://github.com/pineforge-4pass/pineforge-data.git
cd pineforge-data
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev,ccxt,database-e2e,server,docs,release]'
ruff check .
mypy src
pytest
mkdocs build --strict
```

Run `./scripts/run_database_e2e.sh` to put the same made-up bars into disposable
SQLite, MySQL, and PostgreSQL databases and verify the public provider API
against all three.

Read [CONTRIBUTING.md](https://github.com/pineforge-4pass/pineforge-data/blob/main/CONTRIBUTING.md)
for the provider contract, entry points, security rules, and full validation
checklist.

Apache-2.0 licensed.
