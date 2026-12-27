"""Exercise opening discovery and restart through native HTTPS and the real adapters."""
import importlib.util
import json
import os
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

from pineforge_data.fetch import house

MINUTE = 60_000
DAY = 1440 * MINUTE
FEB = 1_738_368_000_000  # February 1 UTC. Neither coarse series includes January.
FIRST = FEB - DAY + 488 * MINUTE
END = FEB + 1003 * MINUTE


def local_market(monkeypatch, source):
    root = "https://localhost"
    monkeypatch.setattr(source, "HOSTS", ["localhost"])
    monkeypatch.setattr(source, "PER_MINUTE", 6000)
    if source.NAME == "COINBASE":
        monkeypatch.setattr(source, "_PRODUCTS", root + "/products")
        item = dict(id="MIST-USD", base_currency="MIST", quote_currency="USD",
                    quote_increment="0.01", base_increment="0.001")
        return {"/products": (200, [item])}
    if source.NAME == "BYBIT":
        monkeypatch.setattr(source, "_SPOT", root + "/spot")
        monkeypatch.setattr(source, "_LINEAR", root + "/linear")
        monkeypatch.setattr(source, "_KLINE", root + "/bars")
        item = dict(symbol="MISTUSD", baseCoin="MIST", quoteCoin="USD", status="Trading",
                    priceFilter={"tickSize": "0.01"}, lotSizeFilter={"basePrecision": "0.001"})
        return {
            "/spot": (200, dict(retCode=0, retMsg="OK", result=dict(category="spot", list=[item]))),
            "/linear": (200, dict(retCode=0, retMsg="OK", result=dict(category="linear", list=[]))),
        }
    monkeypatch.setattr(source, "_INSTRUMENTS", {root + "/spot": "SPOT", root + "/swap": "SWAP"})
    monkeypatch.setattr(source, "_HISTORY", root + "/bars")
    item = dict(instId="MIST-USD", instType="SPOT", state="live", baseCcy="MIST",
                quoteCcy="USD", tickSz="0.01", lotSz="0.001")
    return {"/spot": (200, dict(code="0", data=[item])), "/swap": (200, dict(code="0", data=[]))}


@pytest.mark.parametrize("venue,limit", [("BYBIT", 1000), ("OKX", 300), ("COINBASE", 299)])
@pytest.mark.parametrize("start", [FEB - 4 * 365 * DAY, FEB - DAY, FEB],
                         ids=["years-before", "opening-day", "after"])
def test_first_opening(monkeypatch, tmp_path, venue, limit, start):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    import loopback

    spec = importlib.util.spec_from_file_location("pineforge_data._core", os.environ["FETCH_LIB"])
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    adapter = house(venue)
    replies = local_market(monkeypatch, adapter.source)
    trace = []
    opening = FIRST
    original = loopback.Origin.do_GET
    minutes = {
        t: ([str(t), "3", "5", "1", "4", str(i)] if venue == "COINBASE"
            else [str(t), "3.00", "5.10", "1", "4.03", f"{i}.007"])
        for i, t in enumerate(range(FIRST, END, MINUTE), 1)
    }

    def serve(handler):
        url = urlsplit(handler.path)
        if url.path == "/products/MIST-USD/candles":
            query = dict(parse_qsl(url.query))
            interval = query["granularity"]
            a = int(datetime.fromisoformat(query["start"]).timestamp()) * 1000
            b = int(datetime.fromisoformat(query["end"]).timestamp()) * 1000 + 1000
            trace.append((interval, a, b))
            stamps = (t for t in minutes if t >= opening) if interval == "60" else [FEB]
            data = [[t // 1000, 1, 5, 3, 4, int(minutes[t][-1])] for t in stamps if a <= t < b]
            replies[handler.path] = (200, data[::-1]) if len(trace) <= 32 else (400, {})
        elif url.path == "/bars":
            query = dict(parse_qsl(url.query))
            interval = query.get("interval", query.get("bar"))
            a, b = 0, END
            if interval not in ("M", "1Mutc"):
                if venue == "BYBIT":
                    a, b = int(query["start"]), int(query["end"]) + 1
                else:
                    a, b = int(query["before"]) + 1, int(query["after"])
            trace.append((interval, a, b))
            if interval in ("1", "1m"):
                rows = [row for t, row in minutes.items() if max(opening, a) <= t < b]
            else:
                rows = [minutes[FEB]] if a <= FEB < b else []
            if venue == "BYBIT":
                result = dict(category="spot", symbol="MISTUSD",
                              list=[[*row, "7"] for row in reversed(rows)])
                data = dict(retCode=0, retMsg="OK", result=result)
            else:
                data = dict(code="0", data=[[*row, "7", "8", "1"] for row in reversed(rows)])
            replies[handler.path] = (200, data) if len(trace) <= 16 else (400, {})
        original(handler)

    monkeypatch.setattr(loopback.Origin, "do_GET", serve)
    path = tmp_path / "bars.csv"
    part = tmp_path / "bars.csv.fetching"
    journal = tmp_path / "bars.csv.fetching.json"
    req = dict(market=f"{venue}:MISTUSD", size="1m", start_ms=start, end_ms=END, output=str(path))
    first = max(start, FIRST)
    width = limit * MINUTE
    month, day, minute = {
        "BYBIT": ("M", "D", "1"), "OKX": ("1Mutc", "1Dutc", "1m"),
        "COINBASE": (None, "86400", "60"),
    }[venue]
    pages = [(minute, a, min(a + width, END)) for a in range(first, END, width)]

    def expected(stop):
        return b"timestamp,open,high,low,close,volume\n" + b"".join(
            (",".join(row) + "\n").encode() for t, row in minutes.items() if first <= t < stop
        )

    def cut(update):
        raise KeyboardInterrupt

    with loopback.server(replies):
        with pytest.raises(KeyboardInterrupt):
            core.fetch(req, adapter, cut)
        checkpoint = json.loads(journal.read_bytes())["fetch_v1"]["checkpoint"]
        assert checkpoint["opening_ms"] == FIRST
        assert checkpoint["next_ms"] == first + width < END
        assert not path.exists() and part.read_bytes() == expected(first + width)
        assert trace[-1:] == pages[:1]
        probes = trace[:-1]
        if venue == "COINBASE":
            assert 3 <= len(probes) <= 18
            split = next(i for i, q in enumerate(probes) if q[0] == minute)
            assert all(q[0] == day for q in probes[:split])
        else:
            assert 3 <= len(probes) <= 7
            assert [q[0] for q in probes[:2]] == [month, day]
            split = 2
        assert probes[split - 1][1] <= FEB < probes[split - 1][2]
        assert all(q[0] == minute for q in probes[split:])
        assert probes[-1][1] <= FIRST < probes[-1][2]

        # Starting the store would truncate this uncommitted tail. A changed
        # opening must be refused even when the request starts after both.
        with part.open("ab") as stream:
            stream.write(b"unfinished row")
        saved = part.read_bytes(), journal.read_bytes()
        trace.clear()
        opening += MINUTE
        with pytest.raises(core.FetchError, match="another first bar"):
            core.fetch(req, adapter)
        assert trace == probes and not path.exists()
        assert (part.read_bytes(), journal.read_bytes()) == saved

        opening = FIRST
        trace.clear()
        result = core.fetch(req, adapter)
        assert trace == probes + pages[1:]
        assert not part.exists() and not journal.exists()
        trace.clear()
        fresh = tmp_path / "fresh.csv"
        core.fetch(dict(req, output=str(fresh)), adapter)
        assert trace == probes + pages
    raw = expected(END)
    assert path.read_bytes() == fresh.read_bytes() == raw
    assert result["sha256"] == sha256(raw).hexdigest()
    assert result["bars"] == (END - first) // MINUTE
    missing = (first - start) // MINUTE
    assert result["missing_bars"] == missing
    outside = dict(a=start, b=first, count=missing, kind="outside")
    assert result["gaps"] == ([outside] if missing else [])
