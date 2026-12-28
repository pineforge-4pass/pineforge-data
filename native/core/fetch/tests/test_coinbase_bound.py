"""Coinbase must not skip candles that precede trade number one."""
import importlib.util
import os
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from pineforge_data.fetch import house

DAY = 86400
PROBE = "/products/MIST-USD/trades?limit=1&after=2"


@pytest.fixture
def coinbase(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    import loopback

    spec = importlib.util.spec_from_file_location("pineforge_data._core", os.environ["FETCH_LIB"])
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    adapter = house("COINBASE")
    monkeypatch.setattr(adapter.source, "HOSTS", ["localhost"])
    monkeypatch.setattr(adapter.source, "_PRODUCTS", "https://localhost/products")
    monkeypatch.setattr(adapter.source, "PER_MINUTE", 6000)
    market = dict(id="MIST-USD", base_currency="MIST", quote_currency="USD",
                  quote_increment="0.01", base_increment="0.001")
    return core, adapter, loopback, {"/products": (200, [market])}


@pytest.mark.parametrize("case", ["early", "seven", "absent", "broken", "before", "floor"])
def test_isolated_minute(monkeypatch, tmp_path, coinbase, case):
    core, adapter, loopback, replies = coinbase
    minute = int(datetime(2015, 1, 8, 1, 24, tzinfo=UTC).timestamp())
    later = int(datetime(2015, 2, 1, tzinfo=UTC).timestamp())
    rows = {60: [minute, later], 3600: [later], 86400: [later]}
    trade = minute - 35 * 86400 if case == "early" else minute + 56
    timestamp = datetime.fromtimestamp(trade, UTC).strftime("%Y-%m-%dT%H:%M:%S.500Z")
    item = {"trade_id": 7 if case == "seven" else 1, "time": timestamp}
    answers = {"absent": (404, {"message": "NotFound"}), "broken": (200, [{}])}
    replies[PROBE] = answers.get(case, (200, [item]))
    trace = []
    original = loopback.Origin.do_GET

    def serve(handler):
        url = urlsplit(handler.path)
        if url.path == "/products/MIST-USD/candles":
            args = parse_qs(url.query)
            step = int(args["granularity"][0])
            a = int(datetime.fromisoformat(args["start"][0]).timestamp())
            b = int(datetime.fromisoformat(args["end"][0]).timestamp()) + 1
            trace.append((step, a, b))
            data = [[t, 1, 5, 3, 4, (t // 60) % 19 + 1] for t in rows[step] if a <= t < b]
            replies[handler.path] = (200, data) if len(trace) < 40 else (400, {})
        original(handler)

    monkeypatch.setattr(loopback.Origin, "do_GET", serve)
    path = tmp_path / "mist.csv"
    end = minute // DAY * DAY if case == "before" else minute + 60
    start = end - 60 if case == "before" else minute - 60
    req = dict(market="COINBASE:MISTUSD", size="1m", start_ms=start*1000,
               end_ms=end*1000, output=str(path))
    with loopback.server(replies) as calls:
        if case == "before":
            with pytest.raises(core.FetchError) as exc:
                core.fetch(req, adapter)
            assert exc.value.exit_code == 2
            assert "Its first trade was at 2015-01-08 01:24 (UTC)" in str(exc.value)
            assert calls == ["/products", PROBE, candles(DAY, end - DAY, end),
                             candles(3600, end - 3600, end)]
            assert not list(tmp_path.iterdir())
            return
        result = core.fetch(req, adapter)
    assert calls[:2] == ["/products", PROBE] and len(calls) == len(trace) + 2
    assert result["bars"] == 1 and result["first_ms"] == minute * 1000
    assert result["missing_bars"] == 1
    assert path.read_text().splitlines() == [
        "timestamp,open,high,low,close,volume", f"{minute*1000},3,5,1,4,{(minute//60)%19+1}",
    ]
    assert trace == [(60, minute-60, end)] * 2
    assert result["gaps"] == []


def candles(step, a, b):
    def stamp(t):
        return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    query = urlencode(dict(granularity=step, start=stamp(a), end=stamp(b - 1)))
    return f"/products/MIST-USD/candles?{query}"


def test_stop_during_hour_checks_preserves_the_saved_prefix(monkeypatch, tmp_path, coinbase):
    core, adapter, loopback, replies = coinbase
    day = int(datetime(2021, 6, 16, tzinfo=UTC).timestamp())
    start = day - 301 * 3600 + 60
    end = day + 301 * 60
    replies[PROBE] = (200, [dict(trade_id=1, time="2021-06-16T03:19:40Z")])
    history = [candles(DAY, start // DAY * DAY, day),
               candles(3600, day - 301 * 3600, day - 3600),
               candles(3600, day - 3600, day)]
    for url in history:
        replies[url] = (200, [])
    rows = [[t, 1, 5, 3, 4, t - day + 1] for t in range(day, end, 60)]
    pages = [candles(60, day, day + 299 * 60), candles(60, day + 299 * 60, end)]
    replies[pages[0]] = (200, rows[:299][::-1])
    replies[pages[1]] = (200, rows[299:][::-1])
    path = tmp_path / "mist.csv"
    part = tmp_path / "mist.csv.fetching"
    journal = tmp_path / "mist.csv.fetching.json"
    request = dict(market="COINBASE:MISTUSD", size="1m", start_ms=start * 1000,
                   end_ms=end * 1000, output=str(path))
    classify = adapter.classify

    def stop_on_hour(question, *args):
        if question["url"].endswith(history[1]):
            raise KeyboardInterrupt
        return classify(question, *args)

    def cut(progress):
        raise KeyboardInterrupt

    with loopback.server(replies) as calls:
        with pytest.raises(KeyboardInterrupt):
            core.fetch(request, adapter, cut)
        assert calls == ["/products", PROBE, *history, pages[0]]
        saved = part.read_bytes(), journal.read_bytes()
        calls.clear()
        with monkeypatch.context() as interrupted:
            interrupted.setattr(adapter, "classify", stop_on_hour)
            with pytest.raises(KeyboardInterrupt):
                core.fetch(request, adapter)
        assert calls == ["/products", PROBE, *history[:2]]
        assert not path.exists() and (part.read_bytes(), journal.read_bytes()) == saved
        calls.clear()
        core.fetch(request, adapter)
        assert calls == ["/products", PROBE, *history, pages[1]]
        fresh = tmp_path / "fresh.csv"
        core.fetch(dict(request, output=str(fresh)), adapter)
    raw = b"timestamp,open,high,low,close,volume\n" + b"".join(
        f"{t * 1000},3,5,1,4,{volume}\n".encode() for t, *_, volume in rows
    )
    assert path.read_bytes() == fresh.read_bytes() == raw


@pytest.mark.parametrize("case", [
    "one-minute", "no-minute", "filled", "partial-day", "after-request", "malformed",
    "minutes-across-empty-page",
])
def test_days_before_trade_one(tmp_path, coinbase, case, monkeypatch):
    core, adapter, loopback, replies = coinbase
    day = int(datetime(2015, 1, 8, tzinfo=UTC).timestamp())
    replies[PROBE] = (200, [dict(trade_id=1, time="2023-01-08T01:24:56.500Z")])
    expected = ["/products", PROBE]

    def answer(step, a, b, data, times=1):
        url = candles(step, a, b)
        replies[url] = (200, data)
        expected.extend([url] * times)

    start = day
    stop = day + 3 * 60
    rows = [(day + 60, 7)]
    days = [[day, 1, 5, 3, 4, 7]]
    if case == "minutes-across-empty-page":
        # An empty page of days need not mean empty minutes. Align the
        # next day page with a minute-page boundary so even a downloader
        # that skips the first stretch gets a valid (but incomplete) file.
        monkeypatch.setattr(adapter.source, "PER_MINUTE", 60_000)
        start = day - (300 * DAY // (299 * 60)) * (299 * 60)
        answer(DAY, start // DAY * DAY, day, [])
        rows = [(start, 0), (day - 60, 0), (day, 0), (day + 120, 0)]
        days = [[day, 1, 5, 3, 4, 0]]
    elif case in ("one-minute", "no-minute"):
        start = day - 60
        if case == "no-minute":
            rows = []
    elif case == "filled":
        days = [[day + i * DAY, 1, 1, 1, 1, 0] for i in reversed(range(300))]
        stop = day + 601 * 60
        rows = [(t, 0) for t in range(day, stop, 60)]
    elif case == "partial-day":
        start = day + 14 * 3600
        stop = start + 3 * 60
        rows = [(start, 2), (start + 120, 5)]
    elif case == "after-request":
        # Even a witness beyond our end disproves the trade-based refusal.
        days = [[day + DAY, 1, 5, 3, 4, 7]]
    elif case == "malformed":
        # Keeping just the well-formed row would discard the last minute
        # before midnight. The entire page is inconclusive.
        start = day + DAY - 60
        stop = start + 3 * 60
        rows = [(start, 7)]
        days = [[day + DAY, 1, 5, 3, 4, 7], [day + 1, 1, 5, 3, 4, 7]]
    cursor = day if case == "minutes-across-empty-page" else start // DAY * DAY
    answer(DAY, cursor, cursor + 300 * DAY, days)

    low, high, op, close = (1, 1, 1, 1) if case == "filled" else (1, 5, 3, 4)
    for a in range(start, stop, 299 * 60):
        b = min(a + 299 * 60, stop)
        data = [[t, low, high, op, close, v] for t, v in reversed(rows) if a <= t < b]
        # Quiet and zero-volume pages are read twice by the native downloader.
        answer(60, a, b, data, times=2)
        # A short nonempty retry needs one more answer for the unseen suffix.
        if data and data[0][0] + 60 < b:
            answer(60, data[0][0] + 60, b, [])

    path = tmp_path / "mist.csv"
    req = dict(market="COINBASE:MISTUSD", size="1m", start_ms=start * 1000,
               end_ms=stop * 1000, output=str(path))
    with loopback.server(replies) as calls:
        result = core.fetch(req, adapter)
    assert result["bars"] == len(rows)
    assert calls == expected
    assert result["missing_bars"] == (stop - start) // 60 - len(rows)
    assert result["gaps"] == []
    assert result["first_ms"] == (rows[0][0] * 1000 if rows else None)
    assert result["last_ms"] == (rows[-1][0] * 1000 if rows else None)
    raw = b"timestamp,open,high,low,close,volume\n" + b"".join(
        f"{t * 1000},{op},{high},{low},{close},{v}\n".encode() for t, v in rows
    )
    assert path.read_bytes() == raw
    assert result["sha256"] == sha256(raw).hexdigest()
