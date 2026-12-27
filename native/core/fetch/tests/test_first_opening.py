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
HOUR = 60 * MINUTE
DAY = 1440 * MINUTE
FEB = 1_738_368_000_000  # February 1 UTC. Neither coarse series includes January.
FIRST = FEB - DAY + 488 * MINUTE
END = FEB + DAY + 1003 * MINUTE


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
@pytest.mark.parametrize("start,stop,legacy", [
    (FEB - 4 * 365 * DAY, END, False), (FEB - DAY, END, False),
    (FEB + DAY + MINUTE, END, False), (FEB - 2 * DAY, FEB - DAY, False),
    (FEB + DAY + MINUTE, END, True), (FEB - DAY, END, True),
], ids=["years-before", "opening-day", "after", "wholly-before", "old-listed", "old-null"])
def test_first_opening(monkeypatch, tmp_path, venue, limit, start, stop, legacy):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    import loopback

    spec = importlib.util.spec_from_file_location("pineforge_data._core", os.environ["FETCH_LIB"])
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    adapter = house(venue)
    replies = local_market(monkeypatch, adapter.source)
    trace = []
    opening = FIRST
    # With two daily candles missing, a forward search from February would
    # wrongly discard all 952 minutes of the January launch.
    first_day = FEB + DAY if start < FEB - DAY and venue != "COINBASE" else FEB
    original = loopback.Origin.do_GET
    minutes = {
        t: ([str(t), "3", "5", "1", "4", str(i)] if venue == "COINBASE"
            else [str(t), "3.00", "5.10", "1", "4.03", f"{i}.007"])
        for i, t in enumerate(range(FIRST - MINUTE, END, MINUTE), 1)
    }

    def serve(handler):
        url = urlsplit(handler.path)
        if url.path == "/products/MIST-USD/candles":
            query = dict(parse_qsl(url.query))
            interval = query["granularity"]
            a = int(datetime.fromisoformat(query["start"]).timestamp()) * 1000
            b = int(datetime.fromisoformat(query["end"]).timestamp()) * 1000 + 1000
            trace.append((interval, a, b))
            if interval == "60":
                stamps = (t for t in minutes if t >= opening)
            else:
                stamps = {"3600": [FEB - 2 * HOUR], "86400": [FEB]}[interval]
            data = [[t // 1000, 1, 5, 3, 4, int(minutes[t][-1])] for t in stamps if a <= t < b]
            within_budget = len(trace) <= 32 + len(pages)
            replies[handler.path] = (200, data[::-1]) if within_budget else (400, {})
        elif url.path == "/bars":
            query = dict(parse_qsl(url.query))
            interval = query.get("interval", query.get("bar"))
            if venue == "BYBIT":
                a = int(query["start"]) if "start" in query else None
                b = int(query["end"]) + 1 if "end" in query else None
            else:
                a = int(query["before"]) + 1 if "before" in query else None
                b = int(query["after"]) if "after" in query else None
            count = int(query["limit"])
            trace.append((interval, a, b, count))
            stamps = {minute: minutes, month: [FEB], day: [first_day], hour: [first_day]}[interval]
            rows = [minutes[t] for t in stamps if t >= opening
                    and (a is None or a <= t) and (b is None or t < b)][-count:]
            if venue == "BYBIT":
                result = dict(category="spot", symbol="MISTUSD",
                              list=[[*row, "7"] for row in reversed(rows)])
                data = dict(retCode=0, retMsg="OK", result=result)
            else:
                data = dict(code="0", data=[[*row, "7", "8", "1"] for row in reversed(rows)])
            replies[handler.path] = (200, data) if len(trace) <= 32 + len(pages) else (400, {})
        original(handler)

    monkeypatch.setattr(loopback.Origin, "do_GET", serve)
    path = tmp_path / "bars.csv"
    part = tmp_path / "bars.csv.fetching"
    journal = tmp_path / "bars.csv.fetching.json"
    req = dict(market=f"{venue}:MISTUSD", size="1m", start_ms=start, end_ms=stop, output=str(path))
    first = start if legacy else max(start, FIRST)
    width = limit * MINUTE
    month, day, hour, minute = {
        "BYBIT": ("M", "D", "60", "1"), "OKX": ("1Mutc", "1Dutc", "1H", "1m"),
        "COINBASE": (None, "86400", "3600", "60"),
    }[venue]
    pages = [(minute, a, min(a + width, stop)) for a in range(first, stop, width)]
    if venue != "COINBASE":
        pages = [(key, a, b, (b - a) // MINUTE) for key, a, b in pages]

    def check_probes(probes):
        assert 1 <= len(probes) <= 32
        if venue == "COINBASE":
            midnight = start // DAY * DAY
            assert probes[0] == (day, midnight - 299 * DAY, midnight)
            if start > FIRST:
                assert len(probes) == 1
                return
            days = [(day, t, t + 299 * DAY)
                    for t in range(1_420_070_400_000, FEB + 1, 299 * DAY)]
            earliest_hour = FEB - 2 * HOUR
            fine = [(minute, t, t + width)
                    for t in range(earliest_hour - DAY, opening + 1, width)]
            assert probes[1:] == [*days, (hour, FEB - 12 * DAY, FEB), *fine]
            return
        assert probes[0] == (minute, None, start, 1)
        if start > FIRST:
            assert len(probes) == 1
            return
        assert probes[1] == (month, None, None, limit)
        # Cover February and March in one question. Only the backwards
        # minute pages can recover the missing January history.
        assert probes[2][:2] == (day, FEB)
        assert 59 <= probes[2][3] == (probes[2][2] - FEB) // DAY <= 62
        assert probes[3] == (hour, first_day, first_day + DAY, 24)
        cursor = first_day + HOUR
        backwards = []
        while cursor > opening:
            backwards.append((minute, None, cursor, limit))
            cursor = max(opening, cursor - width)
        assert probes[4:] == [*backwards, (minute, None, opening, limit)]

    def expected(stop):
        return b"timestamp,open,high,low,close,volume\n" + b"".join(
            (",".join(row) + "\n").encode()
            for t, row in minutes.items() if max(first, FIRST) <= t < stop
        )

    def cut(update):
        raise KeyboardInterrupt

    with loopback.server(replies):
        if stop <= FIRST:
            refusal = "has no bars of MISTUSD on these days"
            with pytest.raises(core.FetchError, match=refusal) as exc:
                core.fetch(req, adapter)
            assert exc.value.code == "option" and exc.value.exit_code == 2
            assert "Its first one is of 2025-01-31 08:08 (UTC)" in str(exc.value)
            assert not path.exists() and not part.exists() and not journal.exists()
            check_probes(trace)
            return
        # A previous adapter recorded the listing even if it preceded the
        # request. The new one instead finds an earlier row and returns None.
        after_launch = start > FIRST
        with monkeypatch.context() as old:
            if legacy:
                old.delattr(adapter.source, "oldest")
            if legacy and after_launch:
                read = adapter.read_markets

                def listed(*args):
                    catalogue = read(*args)
                    for item in catalogue["items"]:
                        item["first_ms"] = FIRST
                    return catalogue

                old.setattr(adapter, "read_markets", listed)
            with pytest.raises(KeyboardInterrupt):
                core.fetch(req, adapter, cut)
        checkpoint = json.loads(journal.read_bytes())["fetch_v1"]["checkpoint"]
        assert checkpoint["opening_ms"] == (FIRST if after_launch == legacy else None)
        assert checkpoint["next_ms"] == first + width < END
        assert not path.exists() and part.read_bytes() == expected(first + width)
        if legacy and not after_launch:
            # A page before launch is queried twice, including at an upgrade.
            assert trace[0] == pages[0]
            assert checkpoint["bars"] == max(0, (first + width - FIRST) // MINUTE)
            trace.clear()
            with pytest.raises(KeyboardInterrupt):
                core.fetch(req, adapter, cut)
            again = json.loads(journal.read_bytes())["fetch_v1"]["checkpoint"]
            assert again["opening_ms"] is None and again["next_ms"] == first + 2 * width
            assert part.read_bytes() == expected(first + 2 * width)
            trace.clear()
            result = core.fetch(req, adapter)
            trace.clear()
            fresh = tmp_path / "fresh.csv"
            core.fetch(dict(req, output=str(fresh)), adapter)
            assert path.read_bytes() == fresh.read_bytes() == expected(END)
            assert result["missing_bars"] == (FIRST - start) // MINUTE
            assert not part.exists() and not journal.exists()
            return
        assert trace[-1:] == pages[:1]
        probes = trace[:-1]
        if legacy:
            assert not probes
        else:
            check_probes(probes)

        # Starting the store would truncate this uncommitted tail. A newly
        # discovered earlier minute makes the saved trim unsafe.
        with part.open("ab") as stream:
            stream.write(b"unfinished row")
        if start < FIRST:
            saved = part.read_bytes(), journal.read_bytes()
            trace.clear()
            opening -= MINUTE
            with pytest.raises(core.FetchError, match="another first bar"):
                core.fetch(req, adapter)
            check_probes(trace)
            assert not path.exists()
            assert (part.read_bytes(), journal.read_bytes()) == saved

            # No bound at all cannot justify skipping a prefix either.
            with monkeypatch.context() as old:
                old.delattr(adapter.source, "oldest")
                with pytest.raises(core.FetchError, match="another first bar"):
                    core.fetch(req, adapter)
                assert not path.exists() and (part.read_bytes(), journal.read_bytes()) == saved

            # A later opening cannot invalidate the older, wider coverage.
            # Interrupt again to verify that the stored bound never advances.
            opening = FIRST + MINUTE
            trace.clear()
            with pytest.raises(KeyboardInterrupt):
                core.fetch(req, adapter, cut)
            check_probes(trace[:-1])
            assert trace[-1:] == pages[1:2]
            checkpoint = json.loads(journal.read_bytes())["fetch_v1"]["checkpoint"]
            assert checkpoint["opening_ms"] == FIRST
            assert part.read_bytes() == expected(first + 2 * width)

        opening = FIRST
        trace.clear()
        result = core.fetch(req, adapter)
        if legacy:
            probes = trace[:1]
            check_probes(probes)
        assert trace == probes + pages[2 if start < FIRST else 1:]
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
