"""A price page without Date can use Massive's later answer, never its later time."""

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta, timezone
from email.utils import formatdate

import pytest

from pineforge_data.page import provider

MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
START = 1_735_689_600_000
NOW = START + 10 * DAY + 2 * HOUR
STATUS = "https://api.massive.com/v1/marketstatus/now"


class Market:
    def __init__(self, monkeypatch, *, skew=0, delay=0, header=False, status="OK"):
        self.now = NOW
        self.skew, self.delay, self.header, self.status = skew, delay, header, status
        self.nap = self.slept = 0  # how long it sleeps over an answer, and slept in all
        self.calls = []
        self.trades = [NOW - 8 * HOUR, NOW - 5 * HOUR, NOW]
        # These are independent: time spent in requests also advances the source clock.
        monkeypatch.setattr(time, "time_ns", lambda: (self.now + self.skew) * 1_000_000)
        monkeypatch.setattr(
            time, "monotonic_ns", lambda: (self.now - START - self.slept) * 1_000_000,
        )
        self.source = provider("massive", request=self.request)

    async def request(self, method, url, headers, body):
        self.calls.append(url)
        if url == STATUS:
            self.now += self.delay
            zone = timezone(-timedelta(hours=5))
            stamp = datetime.fromtimestamp(self.now / 1000, zone).isoformat()
            return 200, {}, json.dumps({"serverTime": stamp}).encode()
        path = url.partition("?")[0].split("/")
        start, last = map(int, path[-2:])
        rows = [dict(t=t, o=2, h=3, l=1, c=2, v=1 if t >= NOW else 2)
                for t in self.trades if start <= t <= last]
        page = dict(status=self.status, ticker=path[6], adjusted=not path[6].startswith("X:"),
                    results=rows, resultsCount=len(rows), queryCount=len(rows))
        headers = {"date": formatdate(self.now / 1000, usegmt=True)} if self.header else {}
        self.now += self.delay + self.nap
        self.slept += self.nap
        self.nap = 0
        return 200, headers, json.dumps(page).encode()

    def read(self, end, *, coin=False):
        market = ("spot", "X:ABCUSD") if coin else ("stock", "XMPL")
        return asyncio.run(self.source.month(*market, "1m", START, end))


@pytest.mark.parametrize("skew", [0, 5 * HOUR, -5 * HOUR, 26 * HOUR])
def test_quiet_share_through_eight_new_york(monkeypatch, skew):
    market = Market(monkeypatch, skew=skew)
    end = NOW - HOUR  # 21:00 in New York, asking until 20:00.
    data, facts = market.read(end)
    assert facts["covered_through_ms"] == end
    assert facts["settled_through_ms"] == NOW - 7 * DAY
    assert [int(row.split(b",")[0]) for row in data.splitlines()[1:]] == market.trades[:2]
    assert market.calls[1] == STATUS and market.calls.count(STATUS) == 1
    if skew < 0:
        # The first question stopped at the apparent present. The rest of
        # the evening must actually be fetched before it counts as covered.
        assert len(market.calls) == 3
        assert market.calls[2].partition("?")[0].endswith(f"/{NOW + skew}/{end - 1}")
    else:
        assert len(market.calls) == 2


@pytest.mark.parametrize("coin", [True, False])
@pytest.mark.parametrize("skew", [5 * HOUR, -5 * HOUR, 26 * HOUR])
def test_use_send_time_even_when_both_replies_take_ten_minutes(monkeypatch, coin, skew):
    market = Market(monkeypatch, skew=skew, delay=10 * MINUTE)
    market.trades = [NOW - 16 * MINUTE, NOW - 15 * MINUTE, NOW - MINUTE, NOW]
    data, facts = market.read(NOW + 2 * HOUR, coin=coin)
    assert facts["covered_through_ms"] == NOW - 15 * MINUTE
    assert facts["settled_through_ms"] == NOW - 7 * DAY
    assert data.splitlines()[1:] == [f"{NOW - 16 * MINUTE},2,3,1,2,2".encode()]
    assert market.calls.count(STATUS) == 1


def test_slow_computer_thinks_the_entire_request_is_in_the_future(monkeypatch):
    market = Market(monkeypatch, skew=-5 * HOUR)
    market.trades = [NOW - HOUR, NOW - MINUTE, NOW]
    data, facts = asyncio.run(market.source.month(
        "stock", "XMPL", "1m", NOW - 2 * HOUR, NOW + MINUTE,
    ))
    assert market.calls[1:] == [STATUS]
    assert facts["covered_through_ms"] == NOW - 15 * MINUTE
    assert data.splitlines()[1:] == [f"{NOW - HOUR},2,3,1,2,2".encode()]


@pytest.mark.parametrize("header", [True, False])
@pytest.mark.parametrize("status", ["OK", "DELAYED"])
def test_clock_limit_wins_even_if_prices_have_future_openings(monkeypatch, header, status):
    market = Market(monkeypatch, header=header, status=status, skew=5 * HOUR)
    market.trades = [NOW - 2 * HOUR, NOW - 15 * MINUTE, NOW, NOW + HOUR]
    data, facts = market.read(NOW + 2 * HOUR)
    assert facts["covered_through_ms"] == NOW - 15 * MINUTE
    assert data.splitlines()[1:] == [f"{NOW - 2 * HOUR},2,3,1,2,2".encode()]
    assert market.calls.count(STATUS) == (0 if header else 1)


@pytest.mark.parametrize("header", [True, False])
def test_delayed_clock_proves_an_hour_ago_for_a_quiet_market(monkeypatch, header):
    market = Market(monkeypatch, header=header, status="DELAYED")
    data, facts = market.read(NOW)
    assert facts["covered_through_ms"] == NOW - HOUR
    assert len(data.splitlines()) == 3
    assert market.calls.count(STATUS) == (0 if header else 1)


def test_one_clock_for_two_years_then_advance_monotonically(monkeypatch):
    market = Market(monkeypatch)
    dates = [datetime(year, month, 1, tzinfo=UTC)
             for year in (2023, 2024, 2025) for month in range(1, 13)][1:25]
    starts = [int(day.timestamp()) * 1000 for day in dates]
    args = ("stock", "XMPL", "1m")
    cost = asyncio.run(market.source.reckon(*args, starts[0], NOW))
    assert cost["months"] == 24 and not market.calls
    for a, b in zip(starts, [*starts[1:], NOW], strict=True):
        asyncio.run(market.source.month(*args, a, b))
    assert market.calls.count(STATUS) == 1 and market.calls[-1] == STATUS
    assert len(market.calls) == cost["questions"]
    market.now += 2 * HOUR
    _, later = market.read(market.now)
    assert later["covered_through_ms"] == market.now - 15 * MINUTE
    assert market.calls.count(STATUS) == 1
    # Somebody sets the clock on the wall: one question more, and the same rows.
    market.skew = -5 * HOUR
    _, again = market.read(market.now)
    assert again["covered_through_ms"] == market.now - 15 * MINUTE
    assert market.calls.count(STATUS) == 2
    market.header = True
    market.now += 10 * MINUTE
    _, after = market.read(market.now)
    assert after["covered_through_ms"] == market.now - 15 * MINUTE
    assert market.calls.count(STATUS) == 2


def test_a_page_left_open_overnight_asks_for_the_time_again(monkeypatch):
    market = Market(monkeypatch)
    market.read(NOW)
    market.now += 8 * HOUR
    market.slept = 8 * HOUR - 10 * MINUTE  # The running clock stands still meanwhile.
    market.trades.append(NOW + 3 * HOUR)
    data, facts = market.read(market.now)
    assert facts["covered_through_ms"] == market.now - 15 * MINUTE
    assert data.splitlines()[-1].startswith(b"%d," % (NOW + 3 * HOUR))
    assert market.calls.count(STATUS) == 2
    market.now += 10 * MINUTE
    market.read(market.now)
    assert market.calls.count(STATUS) == 2


@pytest.mark.parametrize("asked_before", [True, False])
def test_prices_that_came_before_the_sleep_are_as_old_as_they_are(monkeypatch, asked_before):
    market = Market(monkeypatch)
    market.trades = [NOW - HOUR, NOW - MINUTE]
    if asked_before:
        market.read(NOW)
    market.nap = 8 * HOUR
    data, facts = market.read(NOW)
    assert facts["covered_through_ms"] == NOW - 15 * MINUTE
    assert data.splitlines()[1:] == [f"{NOW - HOUR},2,3,1,2,2".encode()]
    assert market.calls.count(STATUS) == 1 + asked_before
