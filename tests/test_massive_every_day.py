"""The guide's own programs: a file that grows every day, and the function that sends a question."""

import asyncio
import json
import re
import time
from datetime import UTC, date, datetime, timedelta
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from zoneinfo import ZoneInfo

import pytest

from pineforge_data.page import Refusal, provider

MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
QUARTER = 15 * MINUTE
NEW_YORK = ZoneInfo("America/New_York")
BEGIN = date(2026, 10, 26)  # Monday; New York changes its clocks on Sunday, the first of November
GUIDE = Path(__file__).parents[1] / "docs/providers/massive.md"


def _ms(day, hour=0, zone=UTC):
    return int(datetime(day.year, day.month, day.day, hour, tzinfo=zone).timestamp()) * 1000


FIRST = _ms(BEGIN)


@pytest.fixture(scope="module")
def guide():
    env = {}
    for block in GUIDE.read_text(encoding="utf-8").split("```python\n")[1:]:
        exec(compile(block.split("```")[0], "massive.md", "exec"), env)
    return env


def _evening(now):
    """The free plan has a trading day from a quarter past eight in the evening on, not before."""
    day = datetime.fromtimestamp(now / 1000, NEW_YORK).date()
    ends = (_ms(day - timedelta(n), 20, NEW_YORK) for n in (0, 1))
    return next(end for end in ends if end + QUARTER <= now)


class Market:
    """A share from 4:00 to 20:00 in New York. What Massive says of it depends on the moment."""

    def __init__(self, days=45):
        self.right = {}  # each bar's opening, and from when on its cancelled trades are out
        for day in (BEGIN + timedelta(n) for n in range(days)):
            if day.weekday() < 5:
                morning = day + timedelta(3 if day.weekday() == 4 else 1)
                opening = _ms(day, 4, NEW_YORK)
                for at in range(opening, opening + 16 * HOUR, QUARTER):
                    self.right[at] = _ms(morning, 12, NEW_YORK)
        self.split = None
        self.asked = []
        self.clock_requests = []
        self.price_ends = []
        self.busy = 0
        self.silent_after = None

    def says(self, now, first, end):
        """Each bar with its price and volume. After a split of ten to one all of them change."""
        price = 80 if self.split is None or now < self.split else 8

        def volume(at):
            if now < at + QUARTER + 14 * MINUTE:
                return 1
            return 2 if now < self.right[at] else 3

        return [(at, price, volume(at)) for at in self.right if first <= at < end and at <= now]

    def answers(
        self, monkeypatch, now, *, header=True, status="OK", free=False, since=0, clock=True,
    ):
        """A function that answers as Massive does at that moment, and the moment of its prices."""
        monkeypatch.setattr(time, "time_ns", lambda: now * 1_000_000)
        monkeypatch.setattr(time, "time", lambda: now / 1000)
        seen = now - QUARTER if status == "DELAYED" else now
        price_end = None

        async def request(method, url, headers, body):
            nonlocal price_end
            if url == "https://api.massive.com/v1/marketstatus/now":
                self.clock_requests.append((method, price_end))
                if not clock:
                    return 403, {}, b""
                stamp = datetime.fromtimestamp(now / 1000, NEW_YORK).isoformat()
                return 200, {}, json.dumps({"serverTime": stamp}).encode()
            path = url.partition("?")[0].split("/")
            first, last = int(path[-2]), int(path[-1])
            price_end = last + 1
            self.price_ends.append(price_end)
            self.asked.append(first)
            if self.busy:
                self.busy -= 1
                return 429, {"retry-after": "40"}, b""
            if first < since or (free and last >= _evening(now)):
                return 403, {}, b""
            rows = [dict(t=at, o=p, h=p + 1, l=p - 1, c=p, v=v)
                    for at, p, v in self.says(seen, first, last + 1)]
            if self.silent_after is not None and len(self.asked) > self.silent_after:
                rows = []
            page = dict(status=status, ticker=path[6], adjusted=True, results=rows,
                        queryCount=len(rows), resultsCount=len(rows))
            told = {"date": formatdate(now / 1000, usegmt=True)} if header else {}
            return 200, told, json.dumps(page).encode()

        return request, seen

    def at(self, monkeypatch, now, **how):
        request, seen = self.answers(monkeypatch, now, **how)
        return provider("massive", request=request), seen


def _file(path):
    names, *rows = path.read_text().splitlines()
    assert names == "timestamp,open,high,low,close,volume"
    cells = [row.split(",") for row in rows]
    return [(int(row[0]), int(row[1]), int(row[5])) for row in cells]


def _check_file(path, expected):
    assert _file(path) == expected
    assert all(volume > 1 for _, _, volume in expected)
    lines = [f"{at},{p},{p + 1},{p - 1},{p},{v}\n" for at, p, v in expected]
    assert path.read_bytes() == ("timestamp,open,high,low,close,volume\n" + "".join(lines)).encode()


@pytest.mark.parametrize("clock", [True, False])
def test_quiet_share_at_nine_in_new_york(guide, monkeypatch, tmp_path, clock):
    market, path = Market(), tmp_path / "xmpl.csv"
    day = BEGIN + timedelta(2)
    last = _ms(day, 16, NEW_YORK)
    evening = _ms(day, 20, NEW_YORK)
    market.right = {at: fixed for at, fixed in market.right.items() if at <= last}
    source, seen = market.at(monkeypatch, evening + HOUR, header=False, clock=clock, free=True)
    parts = asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", FIRST, evening))
    end = evening if clock else last - QUARTER
    assert parts[-1]["covered_through_ms"] == end
    _check_file(path, market.says(seen, FIRST, end))
    assert _file(path)[-1][0] == (last if clock else last - 2 * QUARTER)
    assert market.clock_requests == [("GET", evening)]


def test_old_months_need_no_clock_even_without_a_header(guide, monkeypatch, tmp_path):
    market, path = Market(), tmp_path / "xmpl.csv"
    source, seen = market.at(monkeypatch, FIRST + 42 * DAY, header=False)
    end = FIRST + 36 * DAY
    parts = asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", FIRST, end))
    assert parts[-1]["covered_through_ms"] == end
    _check_file(path, market.says(seen, FIRST, end))
    assert not market.clock_requests


@pytest.mark.parametrize("header,status,clock", [
    (True, "OK", True), (False, "OK", True), (False, "OK", False),
    (True, "DELAYED", True), (False, "DELAYED", True), (False, "DELAYED", False),
])
@pytest.mark.parametrize("start", [6 * MINUTE, 10 * HOUR, 22 * HOUR])
def test_after_every_start_the_file_is_what_massive_says_then(
    guide, monkeypatch, tmp_path, start, header, status, clock,
):
    market, path = Market(), tmp_path / "xmpl.csv"
    # No time passes between the price and clock answers in this market.
    monkeypatch.setattr(time, "monotonic_ns", lambda: 0)
    monkeypatch.setattr(time, "monotonic", lambda: 0.0)
    for n in [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 14, 15, 24, 25, 36, 37, 38, 39, 40, 41, 42]:
        now = FIRST + n * DAY + start
        market.clock_requests.clear()
        market.price_ends.clear()
        source, seen = market.at(monkeypatch, now, header=header, status=status, clock=clock)
        parts = asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", FIRST))
        until = parts[-1]["covered_through_ms"]
        # No hole, no bar that is still open, and none that Massive has put right since.
        _check_file(path, market.says(seen, FIRST, until))
        assert until <= seen - QUARTER
        if status == "OK" and (header or clock):
            assert until == now // QUARTER * QUARTER - QUARTER
        if header:
            assert not market.clock_requests
        else:
            (method, price_end), = market.clock_requests
            # A date near a month boundary can look more than a day old
            # on a machine 26 hours fast. Ask on the first eligible answer.
            first_recent = next(end for end in market.price_ends if end > now - 2 * DAY)
            assert method == "GET" and price_end == first_recent <= now
        assert [part["to_ms"] for part in parts[:-1]] == [part["from_ms"] for part in parts[1:]]
        assert FIRST + n * DAY + start - until <= 4 * DAY
    assert [entry.name for entry in tmp_path.iterdir()] == ["xmpl.csv"]


def test_only_the_last_week_is_asked_for_again(guide, monkeypatch, tmp_path):
    market, path = Market(), tmp_path / "xmpl.csv"
    for n in (18, 19):
        source, _ = market.at(monkeypatch, FIRST + n * DAY + 22 * HOUR)
        asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", FIRST))
        if n == 18:
            last = _file(path)[-1][0]
            market.asked.clear()
    assert market.asked == [last - 7 * DAY]


@pytest.mark.parametrize("status", ["OK", "DELAYED"])
@pytest.mark.parametrize("hour,minute", [(9, 0), (20, 14), (20, 15), (23, 50)])
def test_the_free_plan_is_asked_only_for_days_that_it_has(
    guide, monkeypatch, tmp_path, hour, minute, status,
):
    market, path = Market(), tmp_path / "xmpl.csv"
    for n in range(1, 44):
        now = _ms(BEGIN + timedelta(n), hour, NEW_YORK) + minute * MINUTE
        source, seen = market.at(monkeypatch, now, status=status, free=True)
        until = guide["last_evening"]()
        assert until == _evening(now)
        parts = asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", FIRST, until))
        reached = parts[-1]["covered_through_ms"]
        assert reached == until or (status == "DELAYED" and until - reached <= 4 * DAY)
        assert _file(path) == market.says(seen, FIRST, reached)
    with pytest.raises(Refusal) as error:
        asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", FIRST))
    assert error.value.code == "plan"


def test_after_a_split_everything_comes_anew(guide, monkeypatch, tmp_path):
    market, path = Market(), tmp_path / "xmpl.csv"
    market.split = _ms(BEGIN + timedelta(16), 4, NEW_YORK)
    prices = []
    for n in (15, 16, 17):
        market.asked.clear()
        source, seen = market.at(monkeypatch, FIRST + n * DAY + 22 * HOUR)
        parts = asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", FIRST))
        assert _file(path) == market.says(seen, FIRST, parts[-1]["covered_through_ms"])
        prices.append({price for _, price, _ in _file(path)})
        assert (FIRST in market.asked) == (n != 17)
    assert prices == [{80}, {8}, {8}]


LATER = _ms(BEGIN + timedelta(21))


# The second one: the bars of the first evening are all others on the next day, without a split.
@pytest.mark.parametrize("starts", [
    [(20 * DAY + 22 * HOUR, FIRST), (29 * DAY, LATER), (31 * DAY, LATER), (32 * DAY, LATER)],
    [(DAY + 6 * MINUTE, FIRST), (2 * DAY + 22 * HOUR, FIRST + DAY), (4 * DAY, FIRST + 4 * DAY)],
])
def test_a_later_first_day_takes_no_bar_away(guide, monkeypatch, tmp_path, starts):
    market, path = Market(), tmp_path / "xmpl.csv"
    market.split = _ms(BEGIN + timedelta(30), 4, NEW_YORK)
    for moment, first in starts:
        source, seen = market.at(monkeypatch, FIRST + moment)
        parts = asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", first))
        assert _file(path) == market.says(seen, FIRST, parts[-1]["covered_through_ms"])


def test_a_split_behind_the_reach_of_the_plan_leaves_the_file_alone(guide, monkeypatch, tmp_path):
    market, path, new = Market(), tmp_path / "xmpl.csv", tmp_path / "new.csv"
    market.split = _ms(BEGIN + timedelta(30), 4, NEW_YORK)
    source, _ = market.at(monkeypatch, FIRST + 29 * DAY)
    asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", FIRST))
    before = path.read_bytes()
    source, seen = market.at(monkeypatch, FIRST + 31 * DAY, since=LATER)
    with pytest.raises(Refusal) as error:
        asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", LATER))
    assert error.value.code == "plan" and path.read_bytes() == before
    parts = asyncio.run(guide["grow"](source, new, "stock", "XMPL", "15m", LATER))
    assert _file(new) == market.says(seen, LATER, parts[-1]["covered_through_ms"])


def test_an_earlier_end_takes_no_bar_away(guide, monkeypatch, tmp_path):
    market, path = Market(), tmp_path / "xmpl.csv"
    source, _ = market.at(monkeypatch, FIRST + 18 * DAY + 22 * HOUR)
    asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", FIRST))
    before = path.read_bytes()
    until = guide["last_evening"]()
    assert until < _file(path)[-1][0]
    asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", FIRST, until))
    assert path.read_bytes() == before


def test_a_quiet_share_goes_on_when_its_last_bar_was_taken_out(guide, monkeypatch, tmp_path):
    market, path = Market(), tmp_path / "xmpl.csv"
    bars = [_ms(BEGIN + timedelta(n), 10, NEW_YORK) for n in (0, 14, 16)]
    market.right = dict.fromkeys(bars, 0)
    for n, gone, left in [(14, None, bars[:2]), (15, bars[1], bars[:2]), (16, None, bars[::2])]:
        market.right.pop(gone, None)
        source, _ = market.at(monkeypatch, FIRST + n * DAY + 22 * HOUR)
        growing = guide["grow"](source, path, "stock", "XMPL", "15m", FIRST)
        if gone:
            with pytest.raises(RuntimeError, match="Nothing was written"):
                asyncio.run(growing)
        else:
            asyncio.run(growing)
        assert [at for at, _, _ in _file(path)] == left


@pytest.mark.parametrize("gone", ["the last week", "everything", "all but the week of a split"])
def test_an_empty_answer_takes_nothing_away(guide, monkeypatch, tmp_path, gone):
    market, path = Market(), tmp_path / "xmpl.csv"
    now = FIRST + 18 * DAY + 22 * HOUR
    source, _ = market.at(monkeypatch, now)
    asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", FIRST))
    before = path.read_bytes()
    if gone == "all but the week of a split":
        market.split, market.silent_after = now, len(market.asked) + 1
    else:
        since = now - 8 * DAY if gone == "the last week" else 0
        market.right = {at: moment for at, moment in market.right.items() if at < since}
    source, _ = market.at(monkeypatch, now + DAY)
    with pytest.raises(RuntimeError, match="Nothing was written"):
        asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", FIRST))
    assert path.read_bytes() == before


def test_it_waits_as_long_as_massive_says(guide, monkeypatch, tmp_path):
    waited = []

    async def sleep(seconds):
        waited.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    market, path = Market(), tmp_path / "xmpl.csv"
    market.busy = 2
    source, seen = market.at(monkeypatch, FIRST + 3 * DAY)
    parts = asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", FIRST))
    assert waited == [40, 40]
    assert _file(path) == market.says(seen, FIRST, parts[-1]["covered_through_ms"])


def test_a_refusal_leaves_the_file_alone(guide, monkeypatch, tmp_path):
    path = tmp_path / "xmpl.csv"
    path.write_text(f"timestamp,open,high,low,close,volume\n{FIRST + DAY},80,81,79,80,3\n")
    before = path.read_bytes()
    monkeypatch.setattr(time, "time_ns", lambda: (FIRST + 3 * DAY) * 1_000_000)

    async def request(method, url, headers, body):
        return 403, {}, b""

    with pytest.raises(Refusal) as error:
        asyncio.run(guide["grow"](
            provider("massive", request=request), path, "stock", "XMPL", "15m", FIRST))
    assert error.value.code == "plan" and path.read_bytes() == before


def test_an_unknown_symbol_makes_no_file(guide, monkeypatch, tmp_path):
    market = Market()
    market.right = {}
    source, _ = market.at(monkeypatch, FIRST + 3 * DAY)
    with pytest.raises(RuntimeError, match=r"xmpl: no bars came .* letter for letter"):
        asyncio.run(guide["grow"](source, tmp_path / "x.csv", "stock", "xmpl", "15m", FIRST))
    assert not list(tmp_path.iterdir())


def test_the_lines_to_copy_run_as_they_stand(monkeypatch, tmp_path):
    """Without the made-up example in front of them, whose names they don't have."""
    text = GUIDE.read_text(encoding="utf-8")
    part = text[text.index("## Before you test with a share"):text.index("## Is something missing")]
    env = {}
    for block in re.findall(r"```python\n(.*?)```", part, re.DOTALL):
        exec(compile(block, "massive.md", "exec"), env)
    market, key = Market(), "typed-in"
    answer, seen = market.answers(monkeypatch, FIRST + 19 * DAY + 10 * HOUR)  # a Saturday

    async def send(method, url, headers, body):
        assert headers == {"Authorization": f"Bearer {key}"}
        return await answer(method, url, headers, body)

    env["send"] = send
    monkeypatch.setattr("getpass.getpass", lambda words: key)
    monkeypatch.chdir(tmp_path)
    whole, regular, free = re.findall(r"```text\n(.*?)```", part, re.DOTALL)
    exec(compile(whole, "massive.md", "exec"), env)
    every = _file(Path("xmpl.csv"))
    assert every == market.says(seen, FIRST, every[-1][0] + 1) and len(every) == 15 * 64
    exec(compile(regular, "massive.md", "exec"), env)
    assert len(_file(Path("xmpl-day.csv"))) == 15 * 26
    exec(compile(free, "massive.md", "exec"), env)
    assert _file(Path("xmpl.csv")) == every
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["xmpl-day.csv", "xmpl.csv"]


def test_send_brings_every_answer_back_and_follows_no_redirect(guide):
    asked = []

    class Server(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append((self.path, self.headers["Authorization"]))
            status = {"/whole": 200, "/moved": 302, "/refused": 401, "/busy": 429}[self.path]
            self.send_response(status)
            self.send_header("Location", "/whole")
            self.send_header("Retry-After", "7")
            self.end_headers()
            self.wfile.write(b"answer")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Server)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        for path, status in [("/whole", 200), ("/moved", 302), ("/refused", 401), ("/busy", 429)]:
            got, hints, content = asyncio.run(guide["send"](
                "GET", f"http://127.0.0.1:{server.server_port}{path}",
                {"Authorization": "Bearer made-up"}, None,
            ))
            assert (got, content, hints["retry-after"]) == (status, b"answer", "7")
            assert "date" in hints and all(name == name.lower() for name in hints)
    finally:
        server.shutdown()
        server.server_close()
    assert asked == [(path, "Bearer made-up") for path in ("/whole", "/moved", "/refused", "/busy")]
