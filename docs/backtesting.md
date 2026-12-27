# Backtesting with PineForge Data

> **The price step of your market.** From an exchange (`--provider ccxt`) there is nothing to do: `pineforge-backtest` takes the price step, the smallest order size and both currencies out of the exchange's own list. With a file or a database of your own name your market yourself, `--syminfo market.json`, for a currency pair with `{"type": "forex", "mintick": 0.00001, "session": "1700-1700:23456", "timezone": "America/New_York"}` in it: that is the kind of the market, its price step, its hours and their time zone; days off can stand there, too ([how to write that file](https://github.com/pineforge-4pass/pineforge-release#say-which-market-it-is)). The same goes for the few exchanges that name no fixed step, such as Bitfinex and Bithumb. If nobody names a step, the run counts in whole cents and says so.
>
> **Up to version 0.6.3 every run of `pineforge-backtest` counted in whole cents and didn't say so.** Coins and currency pairs with a smaller step, such as DOGE, SHIB and PEPE, got no trades or trades at wrong prices. Where the step is larger, such as 0.1 for Bitcoin's perpetual, stops and targets that a script gives in steps lay too close. Run such backtests again. The result of others can change a little as well, because sizes now follow the exchange's own step.

The harness accepts raw PineScript. Data acquisition stays in Python while
transpilation, compilation, and deterministic execution stay in
`pineforge-release`.

## Execution modes

### Local release container

Without a server URL, the harness pulls and runs the pinned release image
locally. The container has networking disabled, a read-only root filesystem,
dropped capabilities, `no-new-privileges`, a read-only input mount, an
executable `/tmp` tmpfs required for strategy compilation, and a volume without
a name at `/var/tmp`, where the engine puts what outgrows memory.

### FastAPI server

Set `--server-url` or `PINEFORGE_SERVER_URL` to send raw Pine and normalized
bars to the concurrent server. Provider credentials and provider API calls stay
on the harness host. Set `PINEFORGE_SERVER_API_KEY` for bearer authentication.

The server returns synchronously while accepting multiple requests. Capacity,
queueing, timeouts, authentication, deployment, and compiled-strategy caching
are documented in the [server guide](server.md).

## CLI reference

```bash
pineforge-backtest \
  --pine strategy.pine \
  --provider ccxt \
  --venue bitstamp \
  --symbol BTC/USD \
  --timeframe 15m \
  --start 2025-07-01T00:00:00Z \
  --end 2025-07-08T00:00:00Z
```

| Group | Options |
|---|---|
| Strategy | `--pine`, `--strategy-params`, `--strategy-overrides` |
| Data source | `--provider`, `--venue`/`--exchange`, `--symbol`, `--timeframe`, `--start`, `--end`, `--limit`, `--warmup-bars`, `--provider-config` |
| Market | `--syminfo`, `--timezone`, `--session` |
| Pine context | `--engine-timeframe`, `--script-timeframe` |
| Fill modeling | `--bar-magnifier`, `--magnifier-samples` |
| Local runtime | `--runtime-image`/`--image`, `--pull-policy`, `--execution-timeout` |
| Remote runtime | `--server-url`, `--server-api-key-env`, `--execution-timeout` |
| Output | `--output`, `--overwrite`, `--pretty` |

`--output` replaces an older report. Any other file that is there already stays,
and nothing runs, unless you add `--overwrite`. A file that the command reads,
such as your prices, is never replaced. If another file takes the name while
the strategy runs, it stays. Then the report is printed instead, as it is if
the disk is full.

`--start` and `--end` accept Unix milliseconds or timezone-aware ISO-8601. The
end is exclusive. For a run up to now, name an end that lies ahead, such as
midnight tomorrow: the run goes up to the last finished bar.

`--engine-timeframe` defaults to a Pine-compatible conversion of the provider
timeframe, and `--script-timeframe` defaults to the engine timeframe. Both read
`4h` or `3d` as well as Pine's own `240` or `3D`.

### What the run knows of your market

A run has to know the smallest step of a price. It puts the price of every order on
that step, and a stop or a target that the script gives in steps (`loss=`, `profit=`)
counts in it.

With `--provider ccxt` the exchange's own list of markets names the price step, the
smallest step of a size and both currencies, and the command hands them on. For a file
or a database nobody knows them but you. Name them in a small file:

```json
{"type": "forex", "mintick": 0.00001, "session": "1700-1700:23456", "timezone": "America/New_York"}
```

That is the kind of the market, its price step, its hours and their time zone. Hand the
file to the command:

```bash
pineforge-backtest --syminfo market.json ...
```

It is the same file that the release image reads, and it can hold everything that stands
there: [which facts there are](https://github.com/pineforge-4pass/pineforge-release#say-which-market-it-is).
For a share name its hours, its days off and its short days as well:

```json
{
  "type": "stock",
  "timezone": "America/New_York",
  "session": "0930-1600:23456",
  "mintick": 0.01,
  "mincontract": 1,
  "session_holidays": [20251127, 20251225],
  "session_corrections": [[20251128, "0930-1300"], [20251224, "0930-1300"]]
}
```

What you name counts over what the exchange says. `--timezone` and `--session` do the
same as `timezone` and `session` in the file.

Some exchanges name no price step, such as Tokocrypto, or one that moves with the price,
such as Bitfinex and Bithumb. If nobody knows the step, the run counts in steps of 0.01,
and the command says so on the screen. It also says how many of your prices don't lie on
the step: an exchange names today's step, and years ago it can have been a finer one.
Then name that one in the file.

If the script counts in another currency than the prices, say in US dollars on a market
priced in euros, the run counts one for one and the command says so. Name the rates in the
file as `currency_rates`, or leave `currency` out of `strategy()`.

Whatever the run itself warns of stands on the screen, too, with its code in brackets.
You find the whole warning in the report, in `backtest.diagnostics.warnings`.

### Trading hours

Name the weekdays (1 is Sunday). Without them the hours mean Monday to Friday, here
and in the price check. A Saturday or Sunday that your bars have inside these hours
still counts as a trading day in the backtest.

For a market open Monday to Friday from 09:30 to 16:00 in New York, use
`--timezone America/New_York --session 0930-1600:23456` for both the backtest
and the [price check](price-check.md).

### Indicator warmup

Use `--warmup-bars` to load source bars before `--start` without allowing the
strategy to place orders during that earlier interval:

```bash
pineforge-backtest \
  --pine strategy.pine \
  --provider ccxt \
  --venue bitstamp \
  --symbol BTC/USD \
  --timeframe 15m \
  --start 2025-07-01T00:00:00Z \
  --end 2025-07-08T00:00:00Z \
  --warmup-bars 500
```

The warmup bars initialize indicators, higher-timeframe feeds, and persistent
Pine variables. PineForge suppresses order commands until `--start`, so broker
state and trade counters begin at the requested backtest boundary. The default
is `0` for backward compatibility.

Providers can return fewer warmup bars when history is unavailable or the
market has gaps. The report records `warmup_bars_requested`,
`warmup_bars_loaded`, the expanded `provider_start_ms`, and the effective
`trade_start_time_ms`. When `--limit` is set, warmup capacity is added to that
limit so it does not consume the requested-window allowance.

## Configuration files

Provider constructor configuration:

```json
{
  "enableRateLimit": true,
  "timeout": 30000
}
```

```bash
--provider-config provider.json
```

Pine input overrides:

```json
{
  "Fast Length": 8,
  "Slow Length": 21
}
```

```bash
--strategy-params inputs.json
```

`strategy()` header overrides use a separate file:

```json
{
  "default_qty_value": 5,
  "commission_value": 0.04
}
```

```bash
--strategy-overrides overrides.json
```

Input and override values sent to the FastAPI service must be scalar strings,
numbers, or booleans.

The same harness accepts `--provider csv`, `--provider sqlite`, or
`--provider sqlalchemy`. Their provider configuration maps arbitrary source
columns to normalized OHLCV, while raw Pine and normalized bars follow the
same local-container or FastAPI path. See
the [provider catalog](providers.md) for their individual API and configuration
guides.

## Runtime image policy

The package default is the exact release and OCI digest exported as
`pineforge_data.DEFAULT_RELEASE_IMAGE`. The server Dockerfile carries the same
pin. Release updates commit the verified hub manifest and dependency lock next
to the package, increment the independently versioned data package, and pass
the [release gates](releasing.md) before publication. The `missing` pull
policy downloads it only when absent; `never` supports offline runs; `always`
refreshes a tag before running.

The default of `pineforge-data` 0.4.0, release 1.16.0, accepts the same inputs.
To reproduce results made with it, pin it by digest:

```bash
--runtime-image ghcr.io/pineforge-4pass/pineforge-release:1.16.0@sha256:64f832009f5f650a76a6cecba00baa7c3b8243b403602f573864f8ed5af34b60
```

Results can differ between releases: the README quick start reports 89 trades
on 1.0.0 and 1.16.0, and 88 on 0.1.12 and 2.0.2. Releases 1.0.0 to 1.16.0 count
a position that is still open after the last bar as a trade, with its result in
the net profit. From 2.0.0 on `total_trades` counts closed trades alone, and the
net profit has nothing of the open position but the entry fee already paid. The
position still stands in `trades`, marked `open_at_end`.

Order sizes differ too when a script omits `initial_capital`,
`default_qty_type` or `default_qty_value`. Codegen 1.0 gives them TradingView's
Pine v6 defaults: 100000, `strategy.percent_of_equity` and 100. Release 0.1.12
used 1000000, `strategy.fixed` and 1. At 100% of equity, the default 100% margin
refuses an entry that fills above its signal price, so such a script can trade
less on 1.0.0. Declare all three settings, as the README strategy does, to size
orders the same way on both releases.

The rolling channel is explicit:

```bash
--runtime-image ghcr.io/pineforge-4pass/pineforge-release:latest \
--pull-policy always
```

Use the pinned default for reproducible research. A rolling tag may change
engine or codegen behavior without a `pineforge-data` version change.

## Report envelope

The harness combines provider provenance with the release report:

```json
{
  "schema_version": 1,
  "request_id": null,
  "provider": {
    "name": "ccxt:bitstamp",
    "adapter": "ccxt",
    "venue": "bitstamp",
    "source_timeframe": "15m",
    "market": {
      "symbol": "BTC/USD",
      "provider_id": "btcusd",
      "market_type": "spot",
      "price_step": 0.01,
      "size_step": 1e-08,
      "contract": null
    }
  },
  "data": {
    "requested_start_ms": 1751328000000,
    "requested_end_ms": 1751932800000,
    "provider_start_ms": 1750878000000,
    "first_bar_ms": 1750878000000,
    "last_bar_ms": 1751931900000,
    "bars": 1172,
    "requested_bars": 672,
    "longest_gap_bars": 0,
    "longest_gap_after_ms": null,
    "warning": null,
    "warmup_bars_requested": 500,
    "warmup_bars_loaded": 500,
    "trade_start_time_ms": 1751328000000,
    "syminfo": {
      "ticker": "BTC/USD",
      "timezone": "UTC",
      "session": "24x7",
      "type": "crypto",
      "currency": "USD",
      "basecurrency": "BTC",
      "pointvalue": 1,
      "mintick": 0.01,
      "mincontract": 1e-08
    }
  },
  "strategy": {
    "pine": "/path/to/strategy.pine",
    "input_timeframe": "15",
    "script_timeframe": "15"
  },
  "runtime": {
    "mode": "local-container",
    "release_image": "ghcr.io/...@sha256:..."
  },
  "backtest": {
    "summary": {},
    "trades": [],
    "metrics": {},
    "equity_curve": [],
    "fingerprint": {}
  }
}
```

`data` says what the backtest had to work with. `longest_gap_bars` is the number
of bars missing in the longest gap between two requested bars, and
`longest_gap_after_ms` the bar in front of it. `warning` is a sentence if no bars
came for a long stretch at the beginning, in the middle or at the end of the
request, for example because the market is younger than `--start`. The command
prints the same sentence before the engine starts. An ordinary pause of a quiet
market gives none, and neither does a night or a weekend where trading hours are
named. `syminfo` holds what the run was told of its market.

Remote responses include a request ID. Server runtime provenance also includes
the generated C++ digest, compile-cache key/hit, and engine/codegen/release
versions. Local runs record the resolved image digest and OCI component labels
when Docker exposes them.

## Reproducibility checklist

Retain:

- raw Pine source and strategy input/override files;
- provider adapter and venue;
- exact resolved symbol and provider market ID;
- requested interval and normalized OHLCV snapshot or checksum;
- release image reference and resolved digest;
- report fingerprint and request ID.

The pinned release currently does not expose trace collection. `--trace` fails
explicitly rather than producing an incomplete report.
