"""Exercise the native retry boundary, including real catalogue and error parsing."""

import importlib.util
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from pineforge_data.fetch import house


@pytest.fixture
def prices(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    import loopback

    spec = importlib.util.spec_from_file_location("pineforge_data._core", os.environ["FETCH_LIB"])
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    adapter = house("BINANCE")
    source = adapter.source
    spot, perp = "https://localhost/api/v3/", "https://localhost/fapi/v1/"
    monkeypatch.setattr(source, "HOSTS", ["localhost"])
    monkeypatch.setattr(source, "_SPOT", spot)
    monkeypatch.setattr(source, "_PERP", perp)
    monkeypatch.setattr(source, "_KLINES", {"spot": spot + "klines", "perpetual": perp + "klines"})
    # Exercise one direct page, independently of the archive fallback.
    monkeypatch.setattr(source, "archive_pages", source.pages)
    monkeypatch.setattr(source, "PER_MINUTE", 6000)  # Loopback only.
    item = dict(symbol="MISTUSD", baseAsset="MIST", quoteAsset="USD", status="TRADING",
                isSpotTradingAllowed=True, filters=[dict(filterType="PRICE_FILTER", tickSize="1"),
                                                   dict(filterType="LOT_SIZE", stepSize="1")])
    step = 60_000
    start = 86_400_000
    stop = start + 1000 * step
    output = tmp_path / "bars.csv"
    request = dict(market="BINANCE:MISTUSD", size="1m", start_ms=start, end_ms=stop,
                   output=str(output))
    probe = "/api/v3/klines?symbol=MISTUSD&interval=1m&startTime=0&limit=1"
    path = "/api/v3/klines?symbol=MISTUSD&interval=1m&startTime={}&endTime={}&limit=1000"
    pages = [path.format(start - n, stop - 1) for n in range(4)]
    rows = [[t, "3", "5", "1", "4", str(i + 1), t + step - 1, "4", 1, "1", "4", "0"]
            for i, t in enumerate(range(start, stop, step))]
    listing = {"/api/v3/exchangeInfo": (200, {"symbols": [item]}),
               "/fapi/v1/exchangeInfo": (200, {"symbols": []}), probe: (200, rows[:1])}
    replies = {**listing, **dict.fromkeys(pages, (200, rows))}
    original = loopback.Origin.end_headers
    stale = set(pages[:3])

    def headers(handler):
        if handler.path in stale:
            handler.send_header("Age", "4294967295")
        original(handler)

    monkeypatch.setattr(loopback.Origin, "end_headers", headers)
    attempts = []

    def fresh(question, attempt):
        # This planner is only for the loopback: the logical window never changes.
        assert question["a"] == start and question["b"] == stop
        assert question["url"] == "https://localhost" + pages[0]
        attempts.append(attempt)
        return dict(question, url="https://localhost" + pages[attempt])

    monkeypatch.setattr(adapter, "fresh", fresh, raising=False)
    with loopback.server(replies) as calls:
        yield core, adapter, request, output, attempts, calls, pages, replies, stale


def test_stale_page_replanned_against_original_bounds(prices):
    core, adapter, request, output, attempts, calls, pages, replies, _ = prices
    replies[pages[0]][1][-1][5] = "7"
    rows = [row[:] for row in replies[pages[0]][1]]
    rows[-1][5] = "1000"
    replies[pages[3]] = 200, rows
    result = core.fetch(request, adapter)
    assert attempts == [1, 2, 3] and calls[3:] == pages and result["requests"] == len(calls)
    assert output.read_bytes() == b"timestamp,open,high,low,close,volume\n" + b"".join(
        f"{request['start_ms'] + i * 60_000},3,5,1,4,{i + 1}\n".encode() for i in range(1000)
    )


@pytest.mark.parametrize("fault", ["stale", "repeat", "tag", "bounds", "error", "none"])
def test_stale_or_changed_retry_never_commits(prices, fault):
    core, adapter, request, output, attempts, calls, pages, replies, stale = prices
    stale.add(pages[-1])
    plan = adapter.fresh

    def modified(question, attempt):
        new = plan(question, attempt)
        if fault == "repeat" and attempt == 2:
            new["url"] = "https://localhost" + pages[1]
        if fault == "tag":
            new["tag"] = "perpetual"
        if fault == "bounds":
            new["a"] -= 1
        return None if fault == "none" else new

    adapter.fresh = modified
    if fault == "error":
        replies[pages[1]] = 200, {"code": -1121, "msg": "Invalid symbol."}
    with pytest.raises(core.FetchError) as caught:
        core.fetch(request, adapter)
    expected = {"stale": "retry", "none": "retry", "error": "market"}.get(fault, "format")
    assert caught.value.code == expected
    assert attempts == list(range(1, {"stale": 4, "repeat": 3}.get(fault, 2)))
    assert calls[3:] == pages[:{"stale": 4, "repeat": 2, "error": 2}.get(fault, 1)]
    assert not output.exists()
    assert Path(str(output) + ".fetching").read_bytes() == b"timestamp,open,high,low,close,volume\n"
    assert all(parse_qs(urlsplit(url).query)["symbol"] == ["MISTUSD"] for url in calls[3:])
