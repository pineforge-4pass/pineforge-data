from __future__ import annotations

import asyncio
import warnings
from collections.abc import Mapping, Sequence
from datetime import datetime
from urllib.parse import parse_qsl, urlsplit

import pytest

from pineforge_data import (
    AssetClass,
    BarRequest,
    CcxtCapabilityError,
    CcxtProvider,
    HistoricalBarProvider,
    IncompleteBarsWarning,
    Instrument,
    LiveTradeProvider,
    MarketCatalogProvider,
    MarketNotFoundError,
    MarketQuery,
    MarketType,
    OptionType,
    TradeSubscription,
)
from pineforge_data.providers.ccxt import _SMALLEST_PAGE


class FakeCcxtExchange:
    id = "fake"

    def __init__(self) -> None:
        self.has: Mapping[str, object] = {"fetchOHLCV": True, "fetchTrades": True}
        self.closed = False
        self.ohlcv = [
            [0, 10.0, 12.0, 9.0, 11.0, 5.0],
            [60_000, 11.0, 13.0, 10.0, 12.0, 6.0],
            [120_000, 12.0, 14.0, 11.0, 13.0, 7.0],
            [180_000, 13.0, 15.0, 12.0, 14.0, 8.0],
        ]
        self.trades: list[Mapping[str, object]] = [
            {"id": "b", "timestamp": 180_002, "price": 12.0, "amount": 0.2},
            {"id": "a", "timestamp": 180_001, "price": 11.0, "amount": 0.1},
        ]
        self.markets: dict[str, Mapping[str, object]] = {
            "BTC/USDT": {
                "id": "BTCUSDT",
                "symbol": "BTC/USDT",
                "base": "BTC",
                "quote": "USDT",
                "settle": None,
                "type": "spot",
                "spot": True,
                "margin": True,
                "contract": False,
                "active": True,
            },
            "BTC/USDT:USDT": {
                "id": "BTC-USDT-SWAP",
                "symbol": "BTC/USDT:USDT",
                "base": "BTC",
                "quote": "USDT",
                "settle": "USDT",
                "type": "swap",
                "swap": True,
                "margin": False,
                "contract": True,
                "linear": True,
                "inverse": False,
                "contractSize": 0.001,
                "active": True,
            },
            "BTC/USD:BTC-260925": {
                "id": "PI_XBTUSD_260925",
                "symbol": "BTC/USD:BTC-260925",
                "base": "BTC",
                "quote": "USD",
                "settle": "BTC",
                "type": "future",
                "future": True,
                "margin": False,
                "contract": True,
                "linear": False,
                "inverse": True,
                "contractSize": 1,
                "expiry": 1_790_294_400_000,
                "active": True,
            },
            "BTC/USD:BTC-260925-100000-C": {
                "id": "BTC-260925-100000-C",
                "symbol": "BTC/USD:BTC-260925-100000-C",
                "base": "BTC",
                "quote": "USD",
                "settle": "BTC",
                "type": "option",
                "option": True,
                "margin": False,
                "contract": True,
                "linear": False,
                "inverse": True,
                "contractSize": 1,
                "expiry": 1_790_294_400_000,
                "strike": 100_000,
                "optionType": "call",
                "active": True,
            },
        }

    def milliseconds(self) -> int:
        return 180_000

    def parse_timeframe(self, timeframe: str) -> float:
        assert timeframe == "1m"
        return 60.0

    async def load_markets(
        self,
        reload: bool = False,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, Mapping[str, object]]:
        assert not reload
        assert params == {}
        return self.markets

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        since: int | None,
        limit: int | None,
        params: Mapping[str, object],
    ) -> Sequence[Sequence[object]]:
        assert symbol == "BTC/USDT"
        assert timeframe == "1m"
        start = since or 0
        selected = [row for row in self.ohlcv if int(row[0]) >= start]
        return selected if limit is None else selected[:limit]

    async def fetch_trades(
        self,
        symbol: str,
        since: int | None,
        limit: int | None,
        params: Mapping[str, object],
    ) -> Sequence[Mapping[str, object]]:
        assert symbol == "BTC/USDT"
        return self.trades

    async def close(self) -> None:
        self.closed = True


def test_fetch_bars_paginates_and_excludes_unconfirmed_candle() -> None:
    async def run() -> None:
        exchange = FakeCcxtExchange()
        provider = CcxtProvider("fake", exchange=exchange, page_limit=2)
        request = BarRequest(Instrument("BTC/USDT", venue="fake"), "1m", 0, 240_000)

        bars = await provider.fetch_bars(request)

        assert [bar.timestamp_ms for bar in bars] == [0, 60_000, 120_000]
        assert all(bar.source == "ccxt:fake" for bar in bars)
        await provider.close()
        assert not exchange.closed

    asyncio.run(run())


MINUTE = 60_000


class PausingExchange(FakeCcxtExchange):
    """Has no bar for a minute without a trade and looks at ``window`` minutes for one question.

    As CCXT asks Coinbase, the last of them is ``window - 1`` minutes behind ``since``. A question
    that begins between two bars therefore covers one bar less.
    """

    def __init__(
        self,
        minutes: Sequence[int],
        *,
        window: int = 300,
        window_in_table: int | None = 300,
        now: int = 1_000_000,
    ) -> None:
        super().__init__()
        self.minutes = minutes
        self.window = window
        self.window_in_table = window_in_table
        self.now = now
        self.asked: list[int] = []

    def milliseconds(self) -> int:
        return self.now * MINUTE

    def feature_value(self, symbol: str, method: str, name: str) -> int | None:
        assert (symbol, method, name) == ("BTC/USDT", "fetchOHLCV", "limit")
        return self.window_in_table

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        since: int | None,
        limit: int | None,
        params: Mapping[str, object],
    ) -> Sequence[Sequence[object]]:
        start = since or 0
        self.asked.append(start)
        end = start + (min(limit or self.window, self.window) - 1) * MINUTE
        return [
            [minute * MINUTE, 10.0, 12.0, 9.0, 11.0, 5.0]
            for minute in self.minutes
            if start <= minute * MINUTE <= end
        ]


def fetch_minutes(
    exchange: PausingExchange,
    end: int,
    *,
    limit: int | None = None,
    page_limit: int = 1_000,
    ohlcv_params: Mapping[str, object] | None = None,
) -> list[int]:
    provider = CcxtProvider(
        "fake", exchange=exchange, page_limit=page_limit, ohlcv_params=ohlcv_params
    )
    request = BarRequest(Instrument("BTC/USDT", venue="fake"), "1m", 0, end * MINUTE, limit)
    return [bar.timestamp_ms // MINUTE for bar in asyncio.run(provider.fetch_bars(request))]


def test_fetch_bars_goes_on_behind_pauses_longer_than_one_answer() -> None:
    minutes = [0, 1, 650, 1950]

    # The page limit of 1,000 is above the 300 bars that the exchange looks at.
    assert fetch_minutes(PausingExchange(minutes), 2_000) == minutes


@pytest.mark.filterwarnings("ignore::pineforge_data.IncompleteBarsWarning")
@pytest.mark.parametrize("limit", [None, 3])
@pytest.mark.parametrize("pause", [1, 2, 298, 299, 300, 301, 302, 598, 599, 600, 601, 602, 899])
def test_fetch_bars_loses_no_bar_at_the_seam_of_two_answers(pause: int, limit: int | None) -> None:
    minutes = [0, 1, 1 + pause]

    assert fetch_minutes(PausingExchange(minutes), 1_000, limit=limit) == minutes


def test_fetch_bars_goes_on_with_a_page_of_one_bar() -> None:
    assert fetch_minutes(PausingExchange([0, 1, 40]), 50, page_limit=1) == [0, 1, 40]


def test_fetch_bars_may_start_before_the_first_day_of_a_market() -> None:
    with pytest.warns(IncompleteBarsWarning, match="first 33 hours"):
        assert fetch_minutes(PausingExchange([2_000, 2_001]), 2_100) == [2_000, 2_001]


def test_fetch_bars_steps_carefully_when_ccxt_does_not_know_the_window() -> None:
    exchange = PausingExchange([0, 250, 750], window=100, window_in_table=None)

    assert fetch_minutes(exchange, 800) == [0, 250, 750]


def test_fetch_bars_steps_carefully_when_own_parameters_may_change_the_window() -> None:
    exchange = PausingExchange([0, 250, 750], window=100, window_in_table=300)

    assert fetch_minutes(exchange, 800, ohlcv_params={"price": "mark"}) == [0, 250, 750]


def test_fetch_bars_steps_no_further_than_its_own_page() -> None:
    assert fetch_minutes(PausingExchange([0, 90, 170]), 200, page_limit=20) == [0, 90, 170]


def test_fetch_bars_goes_on_when_an_answer_holds_only_older_bars() -> None:
    class RepeatsTheLastBar(PausingExchange):
        async def fetch_ohlcv(
            self,
            symbol: str,
            timeframe: str,
            since: int | None,
            limit: int | None,
            params: Mapping[str, object],
        ) -> Sequence[Sequence[object]]:
            rows = await super().fetch_ohlcv(symbol, timeframe, since, limit, params)
            older = [minute for minute in self.minutes if minute * MINUTE < (since or 0)]
            return rows or [[max(older) * MINUTE, 10.0, 12.0, 9.0, 11.0, 5.0]]

    assert fetch_minutes(RepeatsTheLastBar([0, 1, 650, 1950]), 2_000) == [0, 1, 650, 1950]


def test_fetch_bars_asks_for_nothing_behind_the_present() -> None:
    exchange = PausingExchange([0, 1], now=1_000)

    with pytest.warns(IncompleteBarsWarning, match="last 17 hours before 1970-01-01 16:40"):
        assert fetch_minutes(exchange, 1_000_000) == [0, 1]
    assert max(exchange.asked) < 1_000 * MINUTE


def test_fetch_bars_limit_counts_bars_across_pauses() -> None:
    exchange = PausingExchange([0, 500, 1_000, 1_500])

    assert fetch_minutes(exchange, 2_000, limit=3) == [0, 500, 1_000]
    assert len(exchange.asked) < 10


def test_fetch_bars_with_installed_ccxt_goes_on_behind_a_pause_at_coinbase() -> None:
    ccxt = pytest.importorskip("ccxt.async_support")
    first = 29_846_880  # 2026-10-01 00:00 UTC, in minutes
    minutes = [first, first + 1, first + 301, first + 1_950]  # the third one is on the seam
    questions: list[tuple[int, int]] = []

    async def run() -> list[int]:
        exchange = ccxt.coinbaseexchange()
        exchange.set_markets(
            [
                exchange.safe_market_structure(
                    {
                        "id": "AAVE-GBP",
                        "symbol": "AAVE/GBP",
                        "base": "AAVE",
                        "quote": "GBP",
                        "type": "spot",
                        "spot": True,
                        "active": True,
                    }
                )
            ]
        )

        async def fetch(
            url: str, method: str = "GET", headers: object = None, body: object = None
        ) -> object:
            query = dict(parse_qsl(urlsplit(url).query))
            start, end = (
                int(datetime.fromisoformat(query[name].replace("Z", "+00:00")).timestamp() * 1_000)
                for name in ("start", "end")
            )
            assert end - start <= 300 * MINUTE  # Coinbase refuses more than 300 bars at once
            questions.append((start, end))
            found = [minute for minute in minutes if start <= minute * MINUTE <= end]
            return [[minute * 60, 9.0, 12.0, 10.0, 11.0, 5.0] for minute in reversed(found)]

        exchange.fetch = fetch
        try:
            provider = CcxtProvider("coinbaseexchange", exchange=exchange)
            market = await provider.resolve_market("AAVE/GBP")
            start, end = first * MINUTE, (first + 2_000) * MINUTE
            bars = await provider.fetch_bars(BarRequest(market.instrument, "1m", start, end))
            return [bar.timestamp_ms // MINUTE for bar in bars]
        finally:
            await exchange.close()

    assert asyncio.run(run()) == minutes
    assert len(questions) < 12  # 300 bars for each, not 100


def test_no_exchange_of_ccxt_gives_fewer_bars_than_the_careful_step() -> None:
    ccxt = pytest.importorskip("ccxt")
    limits: dict[str, int] = {}

    def look(exchange_id: str, features: object) -> None:
        if not isinstance(features, Mapping):
            return
        for name, inner in features.items():
            if name == "fetchOHLCV" and isinstance(inner, Mapping) and inner.get("limit"):
                limits[exchange_id] = min(inner["limit"], limits.get(exchange_id, inner["limit"]))
            else:
                look(exchange_id, inner)

    for exchange_id in ccxt.exchanges:
        look(exchange_id, getattr(ccxt, exchange_id)().features)

    assert len(limits) > 50
    assert {name: limit for name, limit in limits.items() if limit < _SMALLEST_PAGE} == {}
    assert (limits["coinbaseexchange"], limits["okx"]) == (300, 300)


@pytest.mark.parametrize(
    ("minutes", "end", "words"),
    [
        (range(1_440), 10_080, "no bars came for the last 6 days before 1970-01-08 00:00"),
        (range(8_640, 10_080), 10_080, "no bars came for the first 6 days after 1970-01-01 00:00"),
        ([], 10_080, "no bars came from 1970-01-01 00:00 to 1970-01-08 00:00"),
    ],
)
def test_fetch_bars_says_when_a_long_stretch_stayed_empty(
    minutes: Sequence[int], end: int, words: str
) -> None:
    with pytest.warns(IncompleteBarsWarning) as said:
        fetch_minutes(PausingExchange(minutes), end)

    assert len(said) == 1
    text = str(said[0].message)
    assert text.startswith("ccxt:fake BTC/USDT 1m: ")
    assert words in text


def test_the_warning_says_what_came() -> None:
    minutes = [*range(100), *range(400, 1_440)]

    with pytest.warns(IncompleteBarsWarning) as said:
        fetch_minutes(PausingExchange(minutes), 10_080)

    assert (
        "1140 bars came, from 1970-01-01 00:00 to 1970-01-01 23:59 (UTC); "
        "the longest gap between two of them is 5 hours" in str(said[0].message)
    )


@pytest.mark.parametrize(
    ("minutes", "end", "limit"),
    [
        ([0, 400, 900, 1_000, 1_300], 1_440, None),  # quiet at the end, quieter in the middle
        ([0, 100, 200], 380, None),  # a little quieter at the end than ever before
        (range(1_390), 1_440, None),  # less than an hour, an exchange can be that late
        (range(1_440), 10_080, 1_440),  # no more was asked for
    ],
)
def test_fetch_bars_is_silent_about_ordinary_pauses(
    minutes: Sequence[int], end: int, limit: int | None
) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        fetch_minutes(PausingExchange(minutes), end, limit=limit)


def test_stream_trades_counts_coins_where_the_bars_count_coins() -> None:
    class ContractExchange(FakeCcxtExchange):
        id = "okx"

        async def fetch_trades(
            self,
            symbol: str,
            since: int | None,
            limit: int | None,
            params: Mapping[str, object],
        ) -> Sequence[Mapping[str, object]]:
            assert symbol == "BTC/USDT:USDT"
            return [{"id": "a", "timestamp": 180_001, "price": 11.0, "amount": 3.0}]

    async def run() -> float:
        provider = CcxtProvider("okx", exchange=ContractExchange(), poll_interval_ms=0)
        market = await provider.resolve_market("BTC/USDT:USDT")
        stream = provider.stream_trades(TradeSubscription(market.instrument, start_ms=180_000))
        tick = await anext(stream)
        await stream.aclose()
        return tick.quantity

    assert asyncio.run(run()) == 0.003  # three contracts of 0.001 BTC


def test_stream_trades_orders_records_and_assigns_sequences() -> None:
    async def run() -> None:
        provider = CcxtProvider("fake", exchange=FakeCcxtExchange(), poll_interval_ms=0)
        stream = provider.stream_trades(
            TradeSubscription(
                Instrument("BTC/USDT", venue="fake"),
                start_ms=180_000,
                start_sequence=7,
            )
        )

        first = await anext(stream)
        second = await anext(stream)
        await stream.aclose()

        assert (first.timestamp_ms, first.sequence) == (180_001, 8)
        assert (second.timestamp_ms, second.sequence) == (180_002, 9)

    asyncio.run(run())


def test_constructs_installed_ccxt_exchange() -> None:
    pytest.importorskip("ccxt.async_support")

    async def run() -> None:
        provider = CcxtProvider("kraken")
        assert provider.name == "ccxt:kraken"
        assert isinstance(provider, HistoricalBarProvider)
        assert isinstance(provider, LiveTradeProvider)
        assert isinstance(provider, MarketCatalogProvider)
        await provider.close()

    asyncio.run(run())


def test_market_catalog_normalizes_spot_and_contract_metadata() -> None:
    async def run() -> None:
        provider = CcxtProvider("fake", exchange=FakeCcxtExchange())

        spot = await provider.resolve_market("BTC/USDT")
        swap = await provider.resolve_market("BTC/USDT:USDT")
        future = await provider.resolve_market("BTC/USD:BTC-260925")
        option = await provider.resolve_market("BTC/USD:BTC-260925-100000-C")

        assert spot.instrument.asset_class is AssetClass.CRYPTO
        assert spot.instrument.market_type is MarketType.SPOT
        assert spot.instrument.provider_id == "BTCUSDT"
        assert spot.instrument.contract is None
        assert spot.margin_supported is True

        assert swap.instrument.market_type is MarketType.SWAP
        assert swap.instrument.volume_unit == "unknown"
        assert swap.instrument.contract is not None
        assert swap.instrument.contract.contract_size == 0.001
        assert swap.instrument.contract.linear is True

        assert future.instrument.market_type is MarketType.FUTURE
        assert future.instrument.contract is not None
        assert future.instrument.contract.inverse is True
        assert future.instrument.contract.expiry_ms == 1_790_294_400_000

        assert option.instrument.market_type is MarketType.OPTION
        assert option.instrument.contract is not None
        assert option.instrument.contract.strike == 100_000
        assert option.instrument.contract.option_type is OptionType.CALL

    asyncio.run(run())


@pytest.mark.parametrize(
    ("exchange_id", "symbol", "unit"),
    [
        ("okx", "BTC/USDT", "base"),
        ("okx", "BTC/USDT:USDT", "base"),
        ("binance", "BTC/USDT:USDT", "base"),
        ("bybit", "BTC/USDT:USDT", "base"),
        ("okx", "BTC/USD:BTC-260925", "unknown"),
        ("fake", "BTC/USDT:USDT", "unknown"),
    ],
)
def test_volume_unit_names_only_what_was_compared(exchange_id: str, symbol: str, unit: str) -> None:
    exchange = FakeCcxtExchange()
    exchange.id = exchange_id
    provider = CcxtProvider(exchange_id, exchange=exchange)

    assert asyncio.run(provider.resolve_market(symbol)).instrument.volume_unit == unit


def test_market_query_filters_by_type_settlement_and_contract_shape() -> None:
    async def run() -> None:
        provider = CcxtProvider("fake", exchange=FakeCcxtExchange())
        query = MarketQuery(
            market_types=frozenset({MarketType.SWAP}),
            settle="usdt",
            active=True,
            linear=True,
        )

        listings = await provider.list_markets(query)

        assert [listing.instrument.symbol for listing in listings] == ["BTC/USDT:USDT"]

    asyncio.run(run())


def test_market_resolution_requires_an_exact_unified_symbol() -> None:
    async def run() -> None:
        provider = CcxtProvider("fake", exchange=FakeCcxtExchange())

        with pytest.raises(MarketNotFoundError, match="exact unified market symbol"):
            await provider.resolve_market("BTCUSDT")

    asyncio.run(run())


def test_rejects_an_instrument_from_another_venue() -> None:
    async def run() -> None:
        provider = CcxtProvider("fake", exchange=FakeCcxtExchange())
        request = BarRequest(Instrument("BTC/USDT", venue="other"), "1m", 0, 60_000)

        with pytest.raises(ValueError, match="does not match provider venue"):
            await provider.fetch_bars(request)

    asyncio.run(run())


def test_missing_exchange_capability_is_explicit() -> None:
    async def run() -> None:
        exchange = FakeCcxtExchange()
        exchange.has = {"fetchOHLCV": False, "fetchTrades": True}
        provider = CcxtProvider("fake", exchange=exchange)
        request = BarRequest(Instrument("BTC/USDT"), "1m", 0, 60_000)

        with pytest.raises(CcxtCapabilityError, match="fetchOHLCV"):
            await provider.fetch_bars(request)

    asyncio.run(run())
