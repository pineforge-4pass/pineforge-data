"""A missing daily candle does not rule out an hour, or an earlier intraday bar."""
import importlib.util
import os
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from pineforge_data.fetch import house

DAY = 86_400


def seconds(stamp):
    return int(datetime.fromisoformat(stamp).replace(tzinfo=UTC).timestamp())


@pytest.mark.parametrize("symbol,begin,trade", [
    ("DOT-GBP", "2021-05-30", "2021-06-16T16:19:40"),
    ("PYUSD-USD", "2024-04-11", "2024-04-13T17:48:23"),
])
@pytest.mark.parametrize("size,step", [
    ("1m", 60), ("5m", 300), ("15m", 900), ("1h", 3600), ("6h", 21_600), ("1d", DAY),
])
def test_each_size_keeps_its_own_early_bars(
    monkeypatch, tmp_path, symbol, begin, trade, size, step,
):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    import loopback

    spec = importlib.util.spec_from_file_location("pineforge_data._core", os.environ["FETCH_LIB"])
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    adapter = house("COINBASE")
    monkeypatch.setattr(adapter.source, "HOSTS", ["localhost"])
    monkeypatch.setattr(adapter.source, "_PRODUCTS", "https://localhost/products")
    monkeypatch.setattr(adapter.source, "PER_MINUTE", 60_000)
    base, quote = symbol.split("-")
    product = dict(id=symbol, base_currency=base, quote_currency=quote,
                   quote_increment="0.01", base_increment="0.001")
    probe = f"/products/{symbol}/trades?limit=1&after=2"
    replies = {
        "/products": (200, [product]),
        probe: (200, [dict(product_id=symbol, trade_id=1, time=trade + "Z")]),
    }
    start, at = seconds(begin), seconds(trade)
    day = at // DAY * DAY
    end = day + DAY
    # Invented prices and volumes. For the daily size midnight is already
    # the opening of the candle containing trade one.
    rows = [(at // step * step, 17)]
    hours = []
    if symbol == "DOT-GBP":
        hours = [(seconds("2021-06-01"), 23), (seconds("2021-06-14"), 29)]
        if step == 3600:
            rows[:0] = hours
        elif step < 3600:
            # A harder case than the observed hours: even the stretch
            # before the first such hour can contain a smaller candle.
            rows[:0] = [(start + step, 11), (hours[-1][0] + step, 13)]
    if symbol == "PYUSD-USD" and step < DAY:
        rows.insert(0, (day, 0))
    trace = []
    original = loopback.Origin.do_GET

    def serve(handler):
        url = urlsplit(handler.path)
        if url.path == f"/products/{symbol}/candles":
            args = parse_qs(url.query)
            width = int(args["granularity"][0])
            a = int(datetime.fromisoformat(args["start"][0]).timestamp())
            b = int(datetime.fromisoformat(args["end"][0]).timestamp()) + 1
            trace.append((width, a, b))
            # No day before trade one's UTC day has a daily candle.
            available = rows if width == step else hours if width == 3600 else [(day, 41)]
            data = [[t, 31, 43, 37, 39, volume] for t, volume in reversed(available) if a <= t < b]
            replies[handler.path] = (200, data)
        original(handler)

    monkeypatch.setattr(loopback.Origin, "do_GET", serve)
    path = tmp_path / "bars.csv"
    req = dict(market=f"COINBASE:{base}{quote}", size=size, start_ms=start * 1000,
               end_ms=end * 1000, output=str(path))
    with loopback.server(replies) as calls:
        result = core.fetch(req, adapter)

    raw = b"timestamp,open,high,low,close,volume\n" + b"".join(
        f"{t * 1000},37,43,31,39,{volume}\n".encode() for t, volume in rows
    )
    assert path.read_bytes() == raw
    assert result["sha256"] == sha256(raw).hexdigest()
    assert result["bars"] == len(rows)
    assert result["missing_bars"] == (end - start) // step - len(rows)
    assert (result["first_ms"], result["last_ms"]) == (rows[0][0] * 1000, rows[-1][0] * 1000)
    assert calls[0] == "/products"
    if step < 3600:
        assert calls[1] == probe and len(calls) == len(trace) + 2
        assert trace.pop(0) == (DAY, start, day)
        # For DOT the first 300 hours already disprove the bound. Do not
        # probe a second page just to find the other stray hour.
        assert trace.pop(0) == (3600, start, min(day, start + 300 * 3600))
        first = start if hours else day
    else:
        assert probe not in calls and len(calls) == len(trace) + 1
        first = start
    outside = dict(a=start * 1000, b=first * 1000, count=(first - start) // step, kind="outside")
    assert result["gaps"] == ([outside] if first > start else [])
    assert trace[0] == (step, first, min(first + 299 * step, end))
    assert all(width == step and first <= a < b <= end for width, a, b in trace)
    for a in range(first, end, 299 * step):
        assert (step, a, min(a + 299 * step, end)) in trace
