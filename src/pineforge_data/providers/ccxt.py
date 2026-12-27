"""CCXT adapter for exchange-neutral crypto bars and public trades."""

from __future__ import annotations

import asyncio
import logging
import re
import warnings
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from difflib import get_close_matches
from functools import partial
from importlib import import_module
from math import ceil, isfinite
from typing import NamedTuple, Protocol, TypeVar, cast

from ..coverage import IncompleteBarsWarning, bar_coverage
from ..models import (
    AssetClass,
    Bar,
    ContractSpec,
    Instrument,
    MarketListing,
    MarketType,
    OptionType,
    TradeTick,
)
from ..requests import BarRequest, MarketQuery, TradeSubscription
from .base import MarketNotFoundError


class CcxtError(RuntimeError):
    """Base error raised by the CCXT adapter."""


class CcxtDependencyError(CcxtError):
    """The optional CCXT dependency is unavailable."""


class CcxtCapabilityError(CcxtError):
    """The configured exchange lacks a required unified method."""


class CcxtDataError(CcxtError):
    """CCXT returned a record that cannot be normalized safely."""


class _AsyncCcxtExchange(Protocol):
    id: str
    has: Mapping[str, object]

    def milliseconds(self) -> int: ...

    def parse_timeframe(self, timeframe: str) -> float: ...

    async def load_markets(
        self,
        reload: bool = False,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, Mapping[str, object]]: ...

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        since: int | None,
        limit: int | None,
        params: Mapping[str, object],
    ) -> Sequence[Sequence[object]]: ...

    async def fetch_trades(
        self,
        symbol: str,
        since: int | None,
        limit: int | None,
        params: Mapping[str, object],
    ) -> Sequence[Mapping[str, object]]: ...

    async def close(self) -> None: ...


def _load_exchange(exchange_id: str, config: Mapping[str, object]) -> _AsyncCcxtExchange:
    try:
        module = import_module("ccxt.async_support")
    except ModuleNotFoundError as exc:
        if exc.name == "ccxt" or (exc.name and exc.name.startswith("ccxt.")):
            raise CcxtDependencyError(
                "CCXT is not installed; install pineforge-data[ccxt]"
            ) from exc
        raise

    factory = getattr(module, exchange_id, None)
    if factory is None or not callable(factory):
        near = get_close_matches(exchange_id.lower(), getattr(module, "exchanges", ()), 3, 0.7)
        words = f"; near it: {', '.join(near)}" if near else ""
        raise ValueError(f"unknown CCXT exchange: {exchange_id}{words}")
    return cast(_AsyncCcxtExchange, factory(dict(config)))


def _number(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CcxtDataError(f"{field} must be numeric")
    normalized = float(value)
    if not isfinite(normalized):
        raise CcxtDataError(f"{field} must be finite")
    return normalized


def _timestamp(value: object, field: str = "timestamp") -> int:
    normalized = _number(value, field)
    if normalized < 0 or not normalized.is_integer():
        raise CcxtDataError(f"{field} must be a non-negative integer")
    return int(normalized)


def _optional_number(value: object, field: str) -> float | None:
    return None if value is None else _number(value, field)


def _optional_timestamp(value: object, field: str) -> int | None:
    return None if value is None else _timestamp(value, field)


def _optional_bool(value: object, field: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise CcxtDataError(f"{field} must be boolean")
    return value


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CcxtDataError(f"{field} must be a non-empty string")
    return value


def _optional_text(value: object, field: str) -> str:
    if value is None:
        return ""
    return _text(value, field)


# CCXT's numbers for the ways in which an exchange writes a step: as a count of decimal places, as
# a count of significant digits (then the step changes with the price), or as the step itself.
_DECIMAL_PLACES, _TICK_SIZE = 2, 4


def _step(raw: Mapping[str, object], name: str, mode: object) -> Decimal | None:
    """The smallest step that the exchange's list names, or ``None``. It is never guessed."""
    precision = raw.get("precision")
    value = precision.get(name) if isinstance(precision, Mapping) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        return None
    if mode == _DECIMAL_PLACES and float(value).is_integer() and abs(value) <= 30:
        return Decimal(1).scaleb(-int(value))
    return Decimal(repr(value)) if mode == _TICK_SIZE and value > 0 else None


_CCXT_MARKET_TYPES = {
    "spot": MarketType.SPOT,
    "margin": MarketType.SPOT,
    "swap": MarketType.SWAP,
    "future": MarketType.FUTURE,
    "option": MarketType.OPTION,
}
_CONTRACT_MARKET_TYPES = {MarketType.SWAP, MarketType.FUTURE, MarketType.OPTION}
# No exchange in CCXT's table of features gives fewer bars than this for one question.
_SMALLEST_PAGE = 100
# The bars of linear contracts were compared with these exchanges' own: the volume counts coins.
_COIN_VOLUME_EXCHANGES = frozenset({"binance", "bybit", "okx"})


class _Window(NamedTuple):
    """Endpoint caps and how far an empty answer is known to reach."""

    limit: int | None = None
    compared: int = _SMALLEST_PAGE
    max_days: int | None = None
    by_date: bool = False
    discard_later: bool = False


_WINDOWS = {
    "bitget": _Window(100, max_days=90),  # 2026-12-26: older coin futures, at most 90 days.
    "hollaex": _Window(500, discard_later=True),  # 2026-12-26: also sends unrelated latest bars.
    "bitbank": _Window(by_date=True),  # CCXT requests one UTC date, not a sliding window.
    "binance": _Window(1_000, compared=1_000),  # 2026-12-26: also for contracts.
    "binanceusdm": _Window(1_000, compared=1_000),  # 2026-12-26: not 500 as in the table.
    "binancecoinm": _Window(1_000, compared=1_000),  # 2026-12-26: same for inverse contracts.
    "bybit": _Window(compared=1_000),  # 2026-12-26: last opening after an empty stretch.
    "weex": _Window(max_days=90),  # 2026-12-26: longer contract windows are refused.
    "coinbase": _Window(compared=300),  # 2026-12-26: empty windows, not just full pages.
    "coinbaseexchange": _Window(compared=300),  # 2026-12-26: empty windows.
    "okx": _Window(compared=300),  # 2026-12-26: empty windows.
}
_DAY_MS = 86_400_000
_SETTLE_MS = 30_000  # 2026-12-27: the slowest of 16 Binance contracts added trades for 7 seconds.
_LOG = logging.getLogger("pineforge_data")
_Answer = TypeVar("_Answer")
# Seconds to wait before the same question is asked again: about two minutes in all.
_WAITS_S = (1, 2, 5, 10, 20, 30, 60)
_LONGEST_WAIT_S = 600  # 2026-12-27: Bitfinex asks for 300.
_TOO_OFTEN = re.compile("rate.?limit|too many requests", re.I)
_REFUSED_FOR_GOOD = re.compile(r"\S+ [A-Z]+ \S+ 4\d\d\b")  # As CCXT writes an HTTP status.


def _newest_end(timeframe: str, timeframe_ms: int, at_ms: int) -> int:
    """The end of the newest bar that was over at this moment. Weeks begin on Mondays."""

    if timeframe.endswith("M"):
        month = datetime.fromtimestamp(at_ms / 1_000, UTC).date().replace(day=1)
        return int(datetime(month.year, month.month, 1, tzinfo=UTC).timestamp()) * 1_000
    monday_ms = 4 * _DAY_MS if timeframe.endswith("w") else 0
    return at_ms - (at_ms - monday_ms) % timeframe_ms


def _asked_too_often(error: Exception) -> bool:
    """CCXT's errors are known by their names: the exchange may be one that was handed in."""
    names = {cls.__name__ for cls in type(error).__mro__}
    return bool(names & {"RateLimitExceeded", "DDoSProtection"}) or (
        # 2026-12-27: Bullish and dYdX say it in an ordinary error.
        "ExchangeError" in names and _TOO_OFTEN.search(str(error)) is not None
    )


def _passes(error: Exception) -> bool:
    """A failure of the moment, not a closed exchange or a place that it doesn't serve."""
    names = {cls.__name__ for cls in type(error).__mro__}
    if "OnMaintenance" in names or _REFUSED_FOR_GOOD.match(str(error)):
        return "RequestTimeout" in names
    return bool(names & {"RequestTimeout", "ExchangeNotAvailable"})


class CcxtProvider:
    """Normalize one CCXT exchange into PineForge bars and trade ticks.

    ``Instrument.symbol`` must use CCXT's unified symbol spelling, for example
    ``BTC/USDT``. The adapter owns exchanges it constructs and leaves injected
    exchanges open, which keeps tests and shared CCXT clients composable.
    """

    def __init__(
        self,
        exchange_id: str,
        *,
        config: Mapping[str, object] | None = None,
        exchange: _AsyncCcxtExchange | None = None,
        page_limit: int = 1_000,
        poll_interval_ms: int = 1_000,
        dedup_window: int = 10_000,
        reload_markets: bool = False,
        market_params: Mapping[str, object] | None = None,
        ohlcv_params: Mapping[str, object] | None = None,
        trade_params: Mapping[str, object] | None = None,
    ) -> None:
        if not exchange_id.strip():
            raise ValueError("exchange_id must not be empty")
        if page_limit <= 0:
            raise ValueError("page_limit must be positive")
        if poll_interval_ms < 0:
            raise ValueError("poll_interval_ms must be non-negative")
        if dedup_window <= 0:
            raise ValueError("dedup_window must be positive")

        self._owns_exchange = exchange is None
        self._exchange = exchange or _load_exchange(exchange_id, config or {})
        if self._exchange.id != exchange_id:
            raise ValueError(
                f"injected CCXT exchange id {self._exchange.id!r} does not match {exchange_id!r}"
            )
        self.exchange_id = exchange_id
        self.venue = exchange_id
        self.name = f"ccxt:{exchange_id}"
        self.page_limit = page_limit
        self.poll_interval_ms = poll_interval_ms
        self.dedup_window = dedup_window
        self.reload_markets = reload_markets
        self.market_params = dict(market_params or {})
        self.ohlcv_params = dict(ohlcv_params or {})
        self.trade_params = dict(trade_params or {})
        self._pause_s = 0.0

    async def _patiently(self, ask: Callable[[], Awaitable[_Answer]]) -> _Answer:
        """Ask again when the exchange refuses only for now, and more slowly from then on."""
        if self._pause_s:
            await asyncio.sleep(self._pause_s)
        turn = 0
        while True:
            try:
                return await ask()
            except Exception as error:
                too_often = _asked_too_often(error)
                waits = _WAITS_S if too_often else _WAITS_S[:3] if _passes(error) else ()
                if turn >= len(waits):
                    raise
                wait = waits[turn]
                if too_often:
                    wait = self._wait_asked_for() or wait
                    if wait > _LONGEST_WAIT_S:  # Whoever asks before that may be shut out longer.
                        _LOG.warning("%s asks to wait %d seconds", self.name, wait)
                        raise
                    _LOG.warning("%s asks to wait: on again in %d seconds", self.name, wait)
                    self._pause_s = min(max(0.5, 2 * self._pause_s), 4.0)
            await asyncio.sleep(wait)
            turn += 1

    def _wait_asked_for(self) -> int:
        """Seconds that the exchange named in its answer, or zero."""
        headers = getattr(self._exchange, "last_response_headers", None)
        if isinstance(headers, Mapping):
            for name, value in headers.items():
                if str(name).lower() == "retry-after" and str(value).strip().isdecimal():
                    return int(value)
        return 0

    def _require_capability(self, name: str) -> None:
        if not self._exchange.has.get(name):
            raise CcxtCapabilityError(f"{self.exchange_id} does not support {name}")

    def _validate_instrument_venue(self, instrument: Instrument) -> None:
        if instrument.venue and instrument.venue != self.venue:
            raise ValueError(
                f"instrument venue {instrument.venue!r} does not match provider "
                f"venue {self.venue!r}"
            )

    def _normalize_market(self, raw: Mapping[str, object]) -> MarketListing:
        symbol = _text(raw.get("symbol"), "market.symbol")
        provider_id = _text(raw.get("id"), "market.id")
        raw_type = _optional_text(raw.get("type"), "market.type").casefold()
        market_type = _CCXT_MARKET_TYPES.get(raw_type, MarketType.UNKNOWN)
        declared_contract = _optional_bool(raw.get("contract"), "market.contract")
        is_contract = declared_contract is True or market_type in _CONTRACT_MARKET_TYPES

        option_type: OptionType | None = None
        raw_option_type = _optional_text(raw.get("optionType"), "market.optionType")
        if raw_option_type:
            try:
                option_type = OptionType(raw_option_type.casefold())
            except ValueError as exc:
                raise CcxtDataError(f"unsupported market.optionType: {raw_option_type!r}") from exc

        contract = None
        if is_contract:
            try:
                contract = ContractSpec(
                    contract_size=_optional_number(raw.get("contractSize"), "market.contractSize"),
                    linear=_optional_bool(raw.get("linear"), "market.linear"),
                    inverse=_optional_bool(raw.get("inverse"), "market.inverse"),
                    expiry_ms=_optional_timestamp(raw.get("expiry"), "market.expiry"),
                    strike=_optional_number(raw.get("strike"), "market.strike"),
                    option_type=option_type,
                )
            except ValueError as exc:
                raise CcxtDataError(f"invalid contract metadata for {symbol}: {exc}") from exc

        counts_coins = contract is None or (
            contract.linear is True and self.exchange_id in _COIN_VOLUME_EXCHANGES
        )
        mode = getattr(self._exchange, "precisionMode", None)
        price_step, size_step = (_step(raw, name, mode) for name in ("price", "amount"))
        if size_step is not None and contract is not None:
            # The exchange counts contracts. In a linear one each stands for so many coins.
            size = contract.contract_size if contract.linear is True else None
            size_step = None if size is None else size_step * Decimal(repr(size))
        return MarketListing(
            instrument=Instrument(
                symbol=symbol,
                venue=self.venue,
                volume_unit="base" if counts_coins else "unknown",
                asset_class=AssetClass.CRYPTO,
                market_type=market_type,
                base=_optional_text(raw.get("base"), "market.base"),
                quote=_optional_text(raw.get("quote"), "market.quote"),
                settle=_optional_text(raw.get("settle"), "market.settle"),
                provider_id=provider_id,
                contract=contract,
                price_step=None if price_step is None else float(price_step),
                size_step=None if size_step is None else float(size_step),
            ),
            active=_optional_bool(raw.get("active"), "market.active"),
            margin_supported=_optional_bool(raw.get("margin"), "market.margin"),
        )

    async def _load_markets(self, reload: bool) -> Mapping[str, Mapping[str, object]]:
        return await self._patiently(
            lambda: self._exchange.load_markets(reload, self.market_params)
        )

    async def list_markets(self, query: MarketQuery | None = None) -> Sequence[MarketListing]:
        """Load and normalize every market advertised by this CCXT exchange."""

        raw_markets = await self._load_markets(self.reload_markets)
        listings = [self._normalize_market(raw) for raw in raw_markets.values()]
        if query is not None:
            listings = [listing for listing in listings if query.matches(listing)]
        return sorted(listings, key=lambda listing: listing.instrument.symbol)

    async def resolve_market(self, symbol: str) -> MarketListing:
        """Resolve one exact CCXT unified symbol into normalized market metadata."""

        if not symbol.strip():
            raise ValueError("symbol must not be empty")
        raw_markets = await self._load_markets(self.reload_markets)
        raw = raw_markets.get(symbol)
        if raw is None:
            words = f"{self.name} has no exact unified market symbol {symbol!r}"
            near = get_close_matches(symbol.upper(), raw_markets, n=3, cutoff=0.7)
            if near:
                words += f"; near it: {', '.join(near)}"
            raise MarketNotFoundError(words)
        return self._normalize_market(raw)

    def _normalize_bar(self, raw: Sequence[object], request: BarRequest) -> Bar:
        if len(raw) < 6:
            raise CcxtDataError("OHLCV record must contain at least six fields")
        return Bar(
            instrument=request.instrument,
            timestamp_ms=_timestamp(raw[0]),
            open=_number(raw[1], "open"),
            high=_number(raw[2], "high"),
            low=_number(raw[3], "low"),
            close=_number(raw[4], "close"),
            volume=_number(raw[5], "volume"),
            source=self.name,
        )

    async def _ask_bars(
        self, request: BarRequest, since_ms: int, limit: int, end_ms: int | None
    ) -> list[Bar]:
        params = self.ohlcv_params if end_ms is None else {**self.ohlcv_params, "until": end_ms}
        ask = partial(
            self._exchange.fetch_ohlcv,
            request.instrument.symbol,
            request.timeframe,
            since_ms,
            limit,
            params,
        )
        return [self._normalize_bar(raw, request) for raw in await self._patiently(ask) or ()]

    async def _left_out(
        self, request: BarRequest, cursor: int, first_ms: int, limit: int, timeframe_ms: int
    ) -> bool:
        """Whether the exchange has bars right in front of the first one that it gave."""
        since_ms = max(cursor, first_ms - (limit + 1) * timeframe_ms + 1)
        try:
            answer = await self._ask_bars(request, since_ms, limit, first_ms - 1)
        except Exception as error:
            if _asked_too_often(error) or _passes(error):
                raise
            return False  # This exchange takes no end.
        return any(since_ms <= bar.timestamp_ms < first_ms for bar in answer)

    def _timeframe_ms(self, timeframe: str) -> int:
        timeframe_seconds = self._exchange.parse_timeframe(timeframe)
        timeframe_ms = int(_number(timeframe_seconds, "timeframe seconds") * 1_000)
        if timeframe_ms <= 0:
            raise CcxtDataError("timeframe duration must be positive")
        return timeframe_ms

    def _final(self, request: BarRequest) -> tuple[int, int]:
        """Up to when bars are final, and how long the one that has just ended isn't yet.

        An exchange can still add trades to a bar in the first seconds behind its end.
        """
        timeframe_ms = self._timeframe_ms(request.timeframe)
        now_ms = self._exchange.milliseconds()
        ended_ms = _newest_end(request.timeframe, timeframe_ms, min(request.end_ms, now_ms))
        waiting_ms = max(0, ended_ms + _SETTLE_MS - now_ms)
        if ended_ms - timeframe_ms < request.start_ms or timeframe_ms <= _SETTLE_MS:
            # That bar begins before the request does, or bars are so short that one always just ended.
            waiting_ms = 0
        return min(request.end_ms, now_ms - _SETTLE_MS), waiting_ms

    def final_until(self, request: BarRequest) -> int:
        """Up to when bars are final: the request's end, or half a minute back from now."""
        return self._final(request)[0]

    def seconds_until_final(self, request: BarRequest) -> float:
        """How long the request's newest bar isn't final yet, although it has ended; else 0."""
        return self._final(request)[1] / 1_000

    async def fetch_bars(self, request: BarRequest) -> Sequence[Bar]:
        """Fetch paginated, deduplicated, confirmed OHLCV bars.

        A bar that ended less than half a minute ago isn't among them, and a warning says so.
        ``seconds_until_final()`` tells how long to wait for it.
        """

        self._validate_instrument_venue(request.instrument)
        self._require_capability("fetchOHLCV")
        timeframe_ms = self._timeframe_ms(request.timeframe)
        observed_at_ms, waiting_ms = self._final(request)
        cursor = request.start_ms
        window = _WINDOWS.get(self.exchange_id, _Window())
        if window.by_date and request.timeframe not in ("1m", "5m", "15m", "30m", "1h"):
            raise CcxtCapabilityError(
                "bitbank gives bars longer than one hour by the year, and CCXT asks for "
                "a single day. Ask for bars of 1h or shorter."
            )
        page = self.page_limit
        if cursor < observed_at_ms:
            await self._load_markets(False)
            page = self._page(request.instrument.symbol, timeframe_ms, window)
            if not window.by_date:
                # The first question begins like all later ones, 1 ms behind a bar: some exchanges
                # leave out a bar that begins exactly when asked. A start of zero means the latest
                # bars at some, and none has bars from 1 January 1970. Only a request that ends on
                # that day, as in somebody's own tests, begins there.
                earliest = _DAY_MS if observed_at_ms > _DAY_MS else 0
                cursor = max(earliest, request.start_ms - timeframe_ms + 1)
        careful = _SMALLEST_PAGE if self.ohlcv_params else window.compared
        may_leave_out = not window.by_date and "until" not in self.ohlcv_params
        with_end = False
        most_at_once = 0  # So many bars came for one question without one left out in front.
        by_timestamp: dict[int, Bar] = {}
        in_a_pause = False
        while cursor < observed_at_ms:
            remaining = None if request.limit is None else request.limit - len(by_timestamp)
            if remaining is not None and remaining <= 0:
                break
            if in_a_pause:
                batch_limit = max(page, 2)
            elif remaining is None:
                batch_limit = page
            else:
                batch_limit = min(page, remaining)
            behind_ms = cursor + batch_limit * timeframe_ms
            end_ms = min(behind_ms, observed_at_ms) if with_end else None
            answer = await self._ask_bars(request, cursor, batch_limit, end_ms)

            there = sorted(bar.timestamp_ms for bar in answer if bar.timestamp_ms >= cursor)
            if may_leave_out and len(there) > most_at_once:
                late = there[0] >= cursor + timeframe_ms
                if late and await self._left_out(
                    request, cursor, there[0], batch_limit, timeframe_ms
                ):
                    # Some exchanges give their newest bars when a question names its start alone,
                    # some the last ones of a window. So name an end, then ask for fewer at once.
                    if not with_end:
                        with_end = True
                        continue
                    if len(there) < page:
                        page = len(there)
                        continue
                most_at_once = len(there)

            newest_ms = cursor - 1
            for bar in answer:
                if (window.discard_later or with_end) and bar.timestamp_ms >= behind_ms:
                    continue
                newest_ms = max(newest_ms, bar.timestamp_ms)
                if (
                    request.start_ms <= bar.timestamp_ms < request.end_ms
                    and bar.timestamp_ms + timeframe_ms <= observed_at_ms
                ):
                    by_timestamp[bar.timestamp_ms] = bar

            # Nothing at or behind the cursor is no end: the market may pause or begin later.
            in_a_pause = newest_ms < cursor
            if in_a_pause and window.by_date:
                cursor = (cursor // _DAY_MS + 1) * _DAY_MS
            elif in_a_pause:
                # The last bar that the exchange has looked at begins one bar less behind the
                # cursor. So a question for a single bar leads nowhere; the next one is larger.
                looked_at = min(batch_limit, careful)
                cursor += (looked_at - 1) * timeframe_ms
            else:
                cursor = newest_ms + 1

        bars = sorted(by_timestamp.values(), key=lambda bar: bar.timestamp_ms)[: request.limit]
        cut_by_limit = len(bars) == request.limit
        coverage = bar_coverage(
            bars,
            timeframe_ms=timeframe_ms,
            start_ms=request.start_ms,
            end_ms=observed_at_ms,
            cut_by_limit=cut_by_limit,
        )
        if waiting_ms and not cut_by_limit:
            seconds = ceil(waiting_ms / 1_000)
            warnings.warn(
                IncompleteBarsWarning(
                    f"{self.name} {request.instrument.symbol} {request.timeframe}: the bar that "
                    "has just ended isn't among these bars, because the exchange can still add "
                    f"trades to it. Ask again in {seconds} second{'s' * (seconds > 1)}."
                ),
                stacklevel=2,
            )
        if coverage.warning:
            warnings.warn(
                IncompleteBarsWarning(
                    f"{self.name} {request.instrument.symbol} {request.timeframe}: "
                    f"{coverage.warning}"
                ),
                stacklevel=2,
            )
        return bars

    def _page(self, symbol: str, timeframe_ms: int, window: _Window) -> int:
        """Keep the first bars in reach even when the exchange gives only the last ones."""
        feature_value = getattr(self._exchange, "feature_value", None)
        known = feature_value(symbol, "fetchOHLCV", "limit") if callable(feature_value) else None
        cap = known if type(known) is int and known > 0 else _SMALLEST_PAGE
        if window.limit is not None:
            cap = min(cap, window.limit) if self.ohlcv_params else window.limit
        if window.max_days is not None:
            cap = min(cap, max(1, window.max_days * _DAY_MS // timeframe_ms))
        return min(cap, self.page_limit)

    def _trade_key(self, raw: Mapping[str, object], tick: TradeTick) -> tuple[object, ...]:
        trade_id = raw.get("id")
        if trade_id is not None and str(trade_id):
            return ("id", str(trade_id))
        return ("values", tick.timestamp_ms, tick.price, tick.quantity, raw.get("side"))

    def _normalize_trade(
        self,
        raw: Mapping[str, object],
        subscription: TradeSubscription,
        sequence: int,
    ) -> TradeTick:
        quantity = _number(raw.get("amount"), "amount")
        contract = subscription.instrument.contract
        if (
            contract is not None
            and contract.contract_size is not None
            and subscription.instrument.volume_unit == "base"
        ):
            # CCXT counts contracts in a trade also where the same market's bars count coins.
            quantity = float(Decimal(str(quantity)) * Decimal(str(contract.contract_size)))
        return TradeTick(
            instrument=subscription.instrument,
            timestamp_ms=_timestamp(raw.get("timestamp")),
            sequence=sequence,
            price=_number(raw.get("price"), "price"),
            quantity=quantity,
            source=self.name,
        )

    async def stream_trades(self, subscription: TradeSubscription) -> AsyncIterator[TradeTick]:
        """Poll CCXT public trades and emit a strictly ordered local sequence."""

        self._validate_instrument_venue(subscription.instrument)
        self._require_capability("fetchTrades")
        since = (
            subscription.start_ms
            if subscription.start_ms is not None
            else self._exchange.milliseconds()
        )
        sequence = subscription.start_sequence
        seen_order: deque[tuple[object, ...]] = deque()
        seen: set[tuple[object, ...]] = set()

        while True:
            poll_since = since
            ask = partial(
                self._exchange.fetch_trades,
                subscription.instrument.symbol,
                since,
                self.page_limit,
                self.trade_params,
            )
            raw_trades = await self._patiently(ask)
            ordered = sorted(raw_trades, key=lambda raw: _timestamp(raw.get("timestamp")))
            for raw in ordered:
                candidate = self._normalize_trade(raw, subscription, sequence + 1)
                if candidate.timestamp_ms < poll_since:
                    continue
                since = max(since, candidate.timestamp_ms)
                key = self._trade_key(raw, candidate)
                if key in seen:
                    continue
                sequence += 1
                tick = TradeTick(
                    candidate.instrument,
                    candidate.timestamp_ms,
                    sequence,
                    candidate.price,
                    candidate.quantity,
                    candidate.source,
                )
                seen.add(key)
                seen_order.append(key)
                if len(seen_order) > self.dedup_window:
                    seen.remove(seen_order.popleft())
                yield tick

            await asyncio.sleep(self.poll_interval_ms / 1_000)

    async def close(self) -> None:
        """Close an exchange constructed by this provider."""

        if self._owns_exchange:
            await self._exchange.close()

    async def __aenter__(self) -> CcxtProvider:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()
