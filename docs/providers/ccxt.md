# CCXT provider API

[Provider catalog](../providers.md) · [Normalized data model](../data-model.md)

The `ccxt` provider adapts CCXT's unified async API into PineForge market
listings, confirmed historical OHLCV, and ordered public trade ticks.

## Install

In a virtual environment (recent Linux systems refuse `pip` in the system's Python).
On Ubuntu and Debian first: `sudo apt install python3-venv`.

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install 'pineforge-data[ccxt]'
```

The registry name is `ccxt`. The venue is an exact CCXT exchange ID such as
`kraken`, `okx`, or `binance`.

## Construct the provider

```python
from pineforge_data import CcxtProvider

provider = CcxtProvider(
    "kraken",
    config={"enableRateLimit": True},
    page_limit=500,
)
```

`CcxtProvider` is an async context manager and closes exchanges it constructs:

```python
async with CcxtProvider("kraken") as provider:
    listing = await provider.resolve_market("BTC/USD")
```

An injected exchange remains caller-owned, which supports tests and shared CCXT
clients.

## Discover markets

```python
from pineforge_data import CcxtProvider, MarketQuery, MarketType


async def list_linear_swaps():
    async with CcxtProvider("okx") as provider:
        return await provider.list_markets(
            MarketQuery(
                market_types=frozenset({MarketType.SWAP}),
                quote="USDT",
                settle="USDT",
                active=True,
                linear=True,
            )
        )
```

`Instrument.symbol` uses CCXT's exact unified spelling. `BTC/USDT` and
`BTC/USDT:USDT` are distinct spot and swap listings. `resolve_market()` looks
up the exact unified symbol in the loaded catalog and never infers a market by
parsing text.

Normalized catalog metadata includes:

- CCXT market ID as `provider_id`;
- base, quote, and settlement assets;
- spot, swap, future, or option market type;
- active and margin-support flags;
- the smallest step of a price and of a size, if the exchange's list names them. The
  size counts coins for linear contracts as well. For inverse contracts it is left out,
  and so is a price step that changes with the price;
- contract size, linear/inverse flags, expiry, strike, and option side when
  supplied by the exchange.

## Fetch confirmed historical bars

```python
from pineforge_data import BarRequest, CcxtProvider


async def fetch_swap_bars():
    async with CcxtProvider("okx") as provider:
        listing = await provider.resolve_market("BTC/USDT:USDT")
        return await provider.fetch_bars(
            BarRequest(
                instrument=listing.instrument,
                timeframe="1h",
                start_ms=1_751_328_000_000,
                end_ms=1_751_587_200_000,
                limit=500,
            )
        )
```

Historical behavior:

- requires the exchange's unified `fetchOHLCV` capability;
- translates the requested timeframe with the exchange parser;
- paginates by timestamp up to the requested end or limit;
- goes on behind an empty answer: some exchanges send no candle for a minute
  without a trade, so a quiet market looks as if it had ended;
- deduplicates repeated candle timestamps;
- sorts bars in ascending order;
- includes only timestamps in `[start_ms, end_ms)`;
- excludes a candle that isn't final: it counts from half a minute after its
  end, because the exchange can still add trades to it in the first seconds. If
  the newest one has only just ended, `IncompleteBarsWarning` says so and how
  many seconds to wait. `seconds_until_final(request)` tells it beforehand, and
  `pineforge-backtest` waits these seconds by itself.

Exchange gaps remain gaps. PineForge Data does not synthesize missing candles.

The start may lie before the first day of a market, and the end behind its last
one. Such a stretch costs one question for every 100 candles, so a year of
one-minute candles takes about 5,300 questions. At Coinbase and OKX one question
covers 300 candles, at Binance and Bybit 1,000.

### How many candles one question asks for

`page_limit` is the most that one question asks for. Some exchanges give fewer
candles than that at once, and some of these give the last ones: Bitget answers a
question for 1,000 older candles with the last 200 of them. So the provider never
asks for more than an exchange gives. The number comes from CCXT's own table, and
it is 100 where the table has none. For Binance, Bitget, and HollaEx the
exchange's answers decided.

Some exchanges answer a question that names only its start with their newest candles,
some with the last ones of a stretch. The provider notices both. If an answer doesn't
begin where it was asked to, it looks once at the stretch right in front of the first
candle. If there are candles, each question names its end from then on (`until` in
CCXT), or asks for fewer at once. So old candles come from HashKey, GRVT or XT, too.
Kraken and HitBTC give their newest candles whatever the question says, and
`fetch_bars()` warns.

### When an exchange asks to wait

An exchange may refuse a question because too many came before it. The provider
then waits and asks the same question again, up to seven times: as long as the
exchange says, or 1, 2, 5, 10, 20, 30 and 60 seconds. It says so in the log, and
from then on it makes a pause between two questions. So a long download goes on
where it stood. If the exchange still refuses, or if it asks for more than ten
minutes, CCXT's own error ends the download: `RateLimitExceeded` or
`DDoSProtection`.

A longer pause from the start can be quicker than waiting, for example one second,
in milliseconds: `config={"rateLimit": 1000}`, or `{"rateLimit": 1000}` in the file
for `--provider-config`.

If an answer doesn't come or the exchange's server fails, the provider asks up to
three times more, 1, 2 and 5 seconds later.

### When a long stretch stays empty

If no bars came for a long stretch at the beginning or the end of the request,
`fetch_bars()` warns with `IncompleteBarsWarning`. The text names the stretch,
how many bars came, the first and the last one, and the longest gap between two
of them. The market may be younger than the start or closed by now, or the
exchange keeps no older candles. Kraken, for example, serves only its most
recent 720 candles per timeframe.

An ordinary pause gives no warning. The empty stretch has to be more than twice
as long as the longest gap between two bars, longer than three bars, and longer
than an hour.

### What the volume counts

`Instrument.volume_unit` is `base` where one unit is one coin: for spot
markets, and for linear contracts of Binance, Bybit, and OKX, whose bars were
compared with the exchanges' own answers. Public trades of these contracts are
turned into coins too, with the contract size of the listing. For contracts
elsewhere it is `unknown`.

## Stream public trades

```python
from pineforge_data import CcxtProvider, TradeSubscription


async def print_next_trade():
    async with CcxtProvider("kraken") as provider:
        listing = await provider.resolve_market("BTC/USD")
        subscription = TradeSubscription(
            instrument=listing.instrument,
            start_ms=1_751_328_000_000,
            start_sequence=42,
        )
        async for tick in provider.stream_trades(subscription):
            print(tick.sequence, tick.timestamp_ms, tick.price, tick.quantity)
            break
```

The bootstrap adapter polls the unified public-trades endpoint. It orders each
batch by timestamp, deduplicates by trade ID or normalized values, and assigns
a strictly increasing local sequence. `start_sequence` is the last accepted
sequence, so the next emitted value is `start_sequence + 1`.

## Constructor reference

| Argument | Default | Purpose |
|---|---|---|
| `exchange_id` | required | exact CCXT exchange ID and PineForge venue |
| `config` | `{}` | CCXT exchange constructor options and credentials |
| `exchange` | `None` | injected async CCXT-compatible exchange |
| `page_limit` | `1000` | maximum bars or trades requested per REST page; fewer bars where the exchange gives fewer at once |
| `poll_interval_ms` | `1000` | delay between public-trade polls |
| `dedup_window` | `10000` | retained trade identities |
| `reload_markets` | `False` | force CCXT catalog reloads |
| `market_params` | `{}` | exchange-specific `load_markets` parameters |
| `ohlcv_params` | `{}` | exchange-specific OHLCV parameters |
| `trade_params` | `{}` | exchange-specific public-trade parameters |

Keep credentials out of source control. Constructor configuration may include
API keys for private endpoints, although the built-in bar and trade operations
use public market data.

## Harness configuration

The registry factory forwards the JSON object to CCXT's exchange constructor:

```json
{
  "enableRateLimit": true,
  "timeout": 30000
}
```

```bash
pineforge-backtest \
  --pine strategy.pine \
  --provider ccxt \
  --provider-config ccxt.json \
  --venue bitstamp \
  --symbol BTC/USD \
  --timeframe 15m \
  --start 2025-07-01T00:00:00Z \
  --end 2025-07-08T00:00:00Z
```

The CLI registry path configures constructor options only. Use the concrete
Python class when endpoint-specific parameters or polling controls are needed.

## Errors and limitations

| Error | Meaning |
|---|---|
| `CcxtDependencyError` | the `ccxt` extra is not installed |
| `CcxtCapabilityError` | the exchange lacks `fetchOHLCV` or `fetchTrades`, or bitbank is asked for bars longer than one hour |
| `CcxtDataError` | CCXT returned a record that cannot be normalized safely |
| `MarketNotFoundError` | the exact unified symbol is absent |

Public trades currently use REST polling, not CCXT Pro WebSockets. Availability,
history depth, and rate limits still depend on the selected exchange.
`IncompleteBarsWarning` (see above) is a warning, not an error: the bars that
came are returned.
