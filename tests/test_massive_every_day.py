"""The guide's own programs: a file that grows every day, and the function that sends a question."""

import asyncio
import json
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


def _ms(day, hour=0, zone=UTC):
    return int(datetime(day.year, day.month, day.day, hour, tzinfo=zone).timestamp()) * 1000


FIRST = _ms(BEGIN)


@pytest.fixture(scope="module")
def guide():
    text = (Path(__file__).parents[1] / "docs/providers/massive.md").read_text(encoding="utf-8")
    env = {}
    for block in text.split("```python\n")[1:]:
        exec(compile(block.split("```")[0], "massive.md", "exec"), env)
    return env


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
        self.busy = 0

    def says(self, now, first, end):
        """Each bar with its price and volume. After a split of ten to one all of them change."""
        price = 80 if self.split is None or now < self.split else 8

        def volume(at):
            if now < at + QUARTER + 14 * MINUTE:
                return 1
            return 2 if now < self.right[at] else 3

        return [(at, price, volume(at)) for at in self.right if first <= at < end and at <= now]

    def at(self, monkeypatch, now, *, header=True, status="OK"):
        monkeypatch.setattr(time, "time_ns", lambda: now * 1_000_000)
        monkeypatch.setattr(time, "time", lambda: now / 1000)
        seen = now - QUARTER if status == "DELAYED" else now

        async def request(method, url, headers, body):
            path = url.partition("?")[0].split("/")
            first, last = int(path[-2]), int(path[-1])
            self.asked.append(first)
            if self.busy:
                self.busy -= 1
                return 429, {"retry-after": "40"}, b""
            rows = [dict(t=at, o=p, h=p + 1, l=p - 1, c=p, v=v)
                    for at, p, v in self.says(seen, first, last + 1)]
            page = dict(status=status, ticker=path[6], adjusted=True, results=rows,
                        queryCount=len(rows), resultsCount=len(rows))
            told = {"date": formatdate(now / 1000, usegmt=True)} if header else {}
            return 200, told, json.dumps(page).encode()

        return provider("massive", request=request), seen


def _file(path):
    names, *rows = path.read_text().splitlines()
    assert names == "timestamp,open,high,low,close,volume"
    cells = [row.split(",") for row in rows]
    return [(int(row[0]), int(row[1]), int(row[5])) for row in cells]


@pytest.mark.parametrize("header,status", [(True, "OK"), (False, "OK"), (True, "DELAYED")])
@pytest.mark.parametrize("start", [6 * MINUTE, 10 * HOUR, 22 * HOUR])
def test_after_every_start_the_file_is_what_massive_says_then(
    guide, monkeypatch, tmp_path, start, header, status,
):
    market, path = Market(), tmp_path / "xmpl.csv"
    for n in [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 14, 15, 24, 25, 36, 37, 38, 39, 40, 41, 42]:
        source, seen = market.at(monkeypatch, FIRST + n * DAY + start, header=header, status=status)
        parts = asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", FIRST))
        until = parts[-1]["covered_through_ms"]
        # No hole, no bar that is still open, and none that Massive has put right since.
        assert _file(path) == market.says(seen, FIRST, until)
        assert all(volume > 1 for _, _, volume in _file(path))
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


@pytest.mark.parametrize("gone", ["the last week", "everything"])
def test_an_empty_answer_takes_nothing_away(guide, monkeypatch, tmp_path, gone):
    market, path = Market(), tmp_path / "xmpl.csv"
    now = FIRST + 18 * DAY + 22 * HOUR
    source, _ = market.at(monkeypatch, now)
    asyncio.run(guide["grow"](source, path, "stock", "XMPL", "15m", FIRST))
    before = path.read_bytes()
    since = now - 8 * DAY if gone == "the last week" else 0
    market.right = {at: moment for at, moment in market.right.items() if at < since}
    source, _ = market.at(monkeypatch, now + DAY)
    with pytest.raises(RuntimeError, match="stays as it is"):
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
    path.write_text("timestamp,open,high,low,close,volume\n%d,80,81,79,80,3\n" % (FIRST + DAY))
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
    with pytest.raises(RuntimeError, match="xmpl: no bars came"):
        asyncio.run(guide["grow"](source, tmp_path / "x.csv", "stock", "xmpl", "15m", FIRST))
    assert not list(tmp_path.iterdir())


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
