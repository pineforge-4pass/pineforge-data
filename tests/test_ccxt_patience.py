"""An exchange that has been asked too often is asked again later. The download goes on."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence

import pytest

from pineforge_data import BarRequest, CcxtProvider, Instrument, TradeSubscription

START = 86_400_000
MINUTE = 60_000
WAITS = [1, 2, 5, 10, 20, 30, 60]


class NetworkError(Exception):
    """CCXT's own names. The provider knows them without importing CCXT."""


class RateLimitExceeded(NetworkError):
    pass


class DDoSProtection(NetworkError):
    pass


class RequestTimeout(NetworkError):
    pass


class ExchangeNotAvailable(NetworkError):
    pass


class OnMaintenance(ExchangeNotAvailable):
    pass


class ExchangeError(Exception):
    pass


BULLISH = 'bullish {"errorCode":96100,"errorCodeName":"RATE_LIMIT_EXCEEDED"}'
DYDX = 'dydx {"code":429,"msg":"We\'re sorry, but you have been rate limited"}'


class BusyExchange:
    """Gives one bar a minute, ten for a question, and refuses the questions that it is told to."""

    id = "busy"

    def __init__(self, refuse: Callable[[int], Exception | None]) -> None:
        self.has: Mapping[str, object] = {"fetchOHLCV": True, "fetchTrades": True}
        self.refuse = refuse
        self.questions = 0
        self.asked: list[int] = []

    def milliseconds(self) -> int:
        return START + 10_000 * MINUTE

    def parse_timeframe(self, timeframe: str) -> float:
        return 60.0

    def feature_value(self, *_names: str) -> int:
        return 10

    def _question(self) -> None:
        self.questions += 1
        error = self.refuse(self.questions)
        if error:
            raise error

    async def load_markets(
        self, reload: bool = False, params: Mapping[str, object] | None = None
    ) -> Mapping[str, Mapping[str, object]]:
        self._question()
        return {}

    async def fetch_ohlcv(
        self, symbol: str, timeframe: str, since: int | None, limit: int | None,
        params: Mapping[str, object],
    ) -> Sequence[Sequence[object]]:
        self._question()
        start = since or 0
        self.asked.append(start)
        first = -(-start // MINUTE)
        return [[minute * MINUTE, 10.0, 12.0, 9.0, 11.0, 5.0]
                for minute in range(first, first + min(limit or 10, 10))]

    async def fetch_trades(
        self, symbol: str, since: int | None, limit: int | None, params: Mapping[str, object]
    ) -> Sequence[Mapping[str, object]]:
        self._question()
        return [{"id": "a", "timestamp": START, "price": 10.0, "amount": 1.0}]

    async def close(self) -> None: ...


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Nothing here waits for real. Pauses between two questions are listed, too."""
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr("pineforge_data.providers.ccxt.asyncio.sleep", sleep)
    return slept


def _minutes(exchange: BusyExchange, count: int = 95) -> list[int]:
    provider = CcxtProvider("busy", exchange=exchange)
    request = BarRequest(Instrument("BTC/USDT", venue="busy"), "1m", START, START + count * MINUTE)
    bars = asyncio.run(provider.fetch_bars(request))
    return [(bar.timestamp_ms - START) // MINUTE for bar in bars]


@pytest.mark.parametrize("error", [
    RateLimitExceeded("429 Too Many Requests"), DDoSProtection("418"), ExchangeError(BULLISH),
    ExchangeError(DYDX),
])
def test_a_download_goes_on_behind_a_refusal(
    error: Exception, waits: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    exchange = BusyExchange(lambda number: error if number in (5, 6) else None)
    with caplog.at_level(logging.WARNING, logger="pineforge_data"):
        assert _minutes(exchange) == list(range(95))
    assert waits[:2] == [1, 2]
    assert len(set(exchange.asked)) == len(exchange.asked)
    assert "ccxt:busy asks to wait" in caplog.text


def test_behind_a_refusal_the_questions_come_slower(waits: list[float]) -> None:
    exchange = BusyExchange(lambda number: RateLimitExceeded("") if number in (4, 7) else None)
    assert _minutes(exchange) == list(range(95))
    assert waits[:4] == [1, 0.5, 0.5, 1]  # Refused, two questions behind a pause, refused again.
    assert len(waits) > 4 and set(waits[4:]) == {1.0}


def test_without_a_refusal_nothing_is_slower(waits: list[float]) -> None:
    assert _minutes(BusyExchange(lambda number: None)) == list(range(95))
    assert waits == []


def test_an_exchange_that_keeps_refusing_is_left_with_its_own_error(waits: list[float]) -> None:
    exchange = BusyExchange(lambda number: RateLimitExceeded("no more") if number > 3 else None)
    with pytest.raises(RateLimitExceeded, match="no more"):
        _minutes(exchange)
    assert [pause for pause in waits if pause in WAITS] == WAITS


def test_an_exchange_says_itself_how_long_to_wait(waits: list[float]) -> None:
    exchange = BusyExchange(lambda number: RateLimitExceeded("") if number == 3 else None)
    exchange.last_response_headers = {"Retry-After": "17"}  # type: ignore[attr-defined]
    assert _minutes(exchange) == list(range(95))
    assert waits[0] == 17


@pytest.mark.parametrize("header", ["Wed, 21 Oct 2026 07:28:00 GMT", "-3", "0", ""])
def test_an_answer_on_waiting_that_is_no_number_is_passed_over(
    header: str, waits: list[float]
) -> None:
    exchange = BusyExchange(lambda number: RateLimitExceeded("") if number == 3 else None)
    exchange.last_response_headers = {"retry-after": header}  # type: ignore[attr-defined]
    assert _minutes(exchange) == list(range(95))
    assert waits[0] == 1


def test_an_exchange_that_shuts_one_out_is_not_asked_again(
    waits: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    """Binance lengthens a ban for everybody who goes on asking."""
    exchange = BusyExchange(lambda number: DDoSProtection("418") if number == 3 else None)
    exchange.last_response_headers = {"Retry-After": "3600"}  # type: ignore[attr-defined]
    with pytest.raises(DDoSProtection), caplog.at_level(logging.WARNING, logger="pineforge_data"):
        _minutes(exchange)
    assert waits == [] and exchange.questions == 3
    assert "asks to wait 3600 seconds" in caplog.text


@pytest.mark.parametrize("error", [
    RequestTimeout("late"),
    ExchangeNotAvailable("busy GET https://busy.example/bars 502 Bad Gateway <html>"),
    RequestTimeout("busy GET https://busy.example/bars 408 Request Timeout"),
])
def test_a_passing_failure_is_tried_three_times_more(error: Exception, waits: list[float]) -> None:
    exchange = BusyExchange(lambda number: error if number in (3, 4, 5) else None)
    assert _minutes(exchange) == list(range(95))
    assert waits == [1, 2, 5]
    with pytest.raises(type(error)):
        _minutes(BusyExchange(lambda number: error if number > 2 else None))


@pytest.mark.parametrize("error", [
    OnMaintenance("closed"), ExchangeError("bad symbol"), ValueError("rate"), KeyError("limit"),
    ExchangeNotAvailable("busy GET https://busy.example/bars 451  restricted location"),
    ExchangeNotAvailable("busy GET https://busy.example/bars 403 Forbidden <html>"),
])
def test_other_errors_come_at_once(error: Exception, waits: list[float]) -> None:
    exchange = BusyExchange(lambda number: error if number == 3 else None)
    with pytest.raises(type(error)):
        _minutes(exchange)
    assert waits == [] and exchange.questions == 3


def test_the_list_of_markets_is_asked_for_again_too(waits: list[float]) -> None:
    exchange = BusyExchange(lambda number: RateLimitExceeded("") if number == 1 else None)
    assert asyncio.run(CcxtProvider("busy", exchange=exchange).list_markets()) == []
    assert waits == [1]


def test_a_stream_of_trades_outlives_a_refusal(waits: list[float]) -> None:
    async def first() -> int:
        exchange = BusyExchange(lambda number: RateLimitExceeded("") if number == 1 else None)
        provider = CcxtProvider("busy", exchange=exchange)
        stream = provider.stream_trades(
            TradeSubscription(Instrument("BTC/USDT", venue="busy"), start_ms=START)
        )
        tick = await anext(stream)
        await stream.aclose()
        return tick.timestamp_ms

    assert asyncio.run(first()) == START
    assert waits == [1]
