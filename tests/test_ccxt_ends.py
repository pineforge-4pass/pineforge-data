"""Exchanges that answer a start alone with their newest bars, or cut the front of a window."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping, Sequence

import pytest

from pineforge_data import BarRequest, CcxtProvider, IncompleteBarsWarning, Instrument

START = 86_400_000
MINUTE = 60_000


class House:
    """Has the given minutes. What it gives for one question is ``answer``'s to say."""

    id = "house"
    table: int | None = 100

    def __init__(self, minutes: Iterable[int], now: int = 5_000) -> None:
        self.has: Mapping[str, object] = {"fetchOHLCV": True}
        self.times = [START + minute * MINUTE for minute in minutes]
        self.now = now
        self.asked: list[Mapping[str, object]] = []

    def milliseconds(self) -> int:
        return START + self.now * MINUTE + 30_000

    def parse_timeframe(self, timeframe: str) -> float:
        return 60.0

    def feature_value(self, *_names: str) -> int | None:
        return self.table

    async def load_markets(self, *_args: object) -> Mapping[str, Mapping[str, object]]:
        return {}

    def answer(self, since: int, limit: int, until: int | None) -> list[int]:
        raise NotImplementedError

    async def fetch_ohlcv(
        self, symbol: str, timeframe: str, since: int, limit: int, params: Mapping[str, object]
    ) -> Sequence[Sequence[object]]:
        self.asked.append({"since": since, "limit": limit, **params})
        until = params.get("until")
        assert until is None or isinstance(until, int)
        return [[time, 10.0, 12.0, 9.0, 11.0, 5.0] for time in self.answer(since, limit, until)]


class Newest(House):
    """HashKey, GRVT, XT and others: the newest bars between start and end."""

    most = 1_000

    def answer(self, since: int, limit: int, until: int | None) -> list[int]:
        inside = [time for time in self.times if since <= time <= (until or time)]
        return inside[-min(limit, self.most):]


class NewestThenCut(House):
    """Hibachi: the newest 1,000 without an end, and of these the first ones."""

    def answer(self, since: int, limit: int, until: int | None) -> list[int]:
        inside = [time for time in self.times if since <= time <= (until or time)]
        return inside[-1_000:][:limit]


class FirstBehindTheStart(House):
    """Binance: the first bars behind the start, however far away they are."""

    def answer(self, since: int, limit: int, until: int | None) -> list[int]:
        return [time for time in self.times if since <= time <= (until or time)][:limit]


class NewestWithoutEnds(House):
    """Kraken: always the newest bars, whatever was asked for."""

    def answer(self, since: int, limit: int, until: int | None) -> list[int]:
        return [time for time in self.times[-720:] if time >= since][:limit]


def _minutes(house: House, begin: int, end: int, **settings: object) -> list[int]:
    provider = CcxtProvider(house.id, exchange=house, **settings)  # type: ignore[arg-type]
    request = BarRequest(
        Instrument("BTC/USDT", venue=house.id), "1m", START + begin * MINUTE, START + end * MINUTE
    )
    return [
        (bar.timestamp_ms - START) // MINUTE for bar in asyncio.run(provider.fetch_bars(request))
    ]


@pytest.mark.parametrize("house", [Newest, NewestThenCut])
def test_old_bars_come_from_an_exchange_that_gives_its_newest_ones(house: type[House]) -> None:
    exchange = house(range(5_000))
    assert _minutes(exchange, 1_000, 1_950) == list(range(1_000, 1_950))
    assert len(exchange.asked) == 12  # One without an end, one look in front of it, ten with ends.
    assert "until" not in exchange.asked[0]
    assert all("until" in question for question in exchange.asked[1:])


def test_the_front_of_a_recent_stretch_is_not_lost() -> None:
    """The newest bars reach into the asked window, but not to its beginning."""
    exchange = Newest(range(5_000))
    exchange.table = 1_000
    assert _minutes(exchange, 3_500, 5_000) == list(range(3_500, 5_000))


@pytest.mark.parametrize("most", [2, 7, 60, 99])
def test_an_exchange_that_gives_fewer_bars_than_its_table_says(most: int) -> None:
    exchange = Newest(range(5_000))
    exchange.most = most
    assert _minutes(exchange, 1_000, 1_230) == list(range(1_000, 1_230))


@pytest.mark.parametrize("pause", [range(1_000, 1_030), range(1_040, 1_350), range(1_000, 1_250)])
@pytest.mark.filterwarnings("ignore::pineforge_data.IncompleteBarsWarning")
def test_quiet_stretches_are_no_reason_to_lose_a_bar(pause: range) -> None:
    there = [minute for minute in range(5_000) if minute not in pause]
    wanted = [minute for minute in there if 1_000 <= minute < 1_500]
    assert _minutes(Newest(there), 1_000, 1_500) == wanted
    assert _minutes(FirstBehindTheStart(there), 1_000, 1_500) == wanted


@pytest.mark.filterwarnings("ignore::pineforge_data.IncompleteBarsWarning")
def test_a_market_that_began_later_costs_one_question_more() -> None:
    exchange = FirstBehindTheStart(range(3_000, 5_000))
    assert _minutes(exchange, 0, 3_200) == list(range(3_000, 3_200))
    assert ["until" in question for question in exchange.asked] == [False, True, False, False]


def test_an_ordinary_download_is_asked_for_as_before() -> None:
    exchange = FirstBehindTheStart(range(5_000))
    assert _minutes(exchange, 1_000, 1_300) == list(range(1_000, 1_300))
    # One millisecond behind the bar before each hundred, and once more behind the last bar.
    starts = [START + minute * MINUTE + 1 for minute in (999, 1_099, 1_199, 1_299)]
    assert exchange.asked == [{"since": since, "limit": 100} for since in starts]


def test_an_exchange_that_takes_no_end_is_left_as_it_is() -> None:
    exchange = NewestWithoutEnds(range(5_000))
    with pytest.warns(IncompleteBarsWarning, match="for the first"):
        assert _minutes(exchange, 0, 4_400) == list(range(4_280, 4_400))
    assert len(exchange.asked) == 3


def test_an_exchange_that_refuses_an_end_is_left_as_it_is() -> None:
    class Refuses(NewestWithoutEnds):
        def answer(self, since: int, limit: int, until: int | None) -> list[int]:
            if until is not None:
                raise ValueError("unknown parameter: until")
            return super().answer(since, limit, until)

    with pytest.warns(IncompleteBarsWarning, match="for the first"):
        assert _minutes(Refuses(range(5_000)), 0, 4_400) == list(range(4_280, 4_400))


@pytest.mark.filterwarnings("ignore::pineforge_data.IncompleteBarsWarning")
def test_somebody_s_own_end_is_not_touched() -> None:
    exchange = Newest(range(5_000))
    until = START + 2_000 * MINUTE
    _minutes(exchange, 1_000, 1_300, ohlcv_params={"until": until})
    assert {question["until"] for question in exchange.asked} == {until}
