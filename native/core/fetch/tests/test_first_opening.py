"""Exercise opening discovery and restart through native HTTPS and the real adapters."""
import importlib.util
import json
import os
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

from pineforge_data.fetch import house

MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 1440 * MINUTE
FEB = 1_738_368_000_000  # February 1 UTC.
FIRST = FEB - DAY + 488 * MINUTE
END = FEB + DAY + 1003 * MINUTE
LATE = FIRST + 196 * MINUTE


def test_empty_second_range_names_the_actual_second(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    import loopback

    spec = importlib.util.spec_from_file_location("pineforge_data._core", os.environ["FETCH_LIB"])
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    adapter = house("OKX")
    replies = local_market(monkeypatch, adapter.source, FIRST + 2 * 365 * DAY)
    seconds = [FIRST + 24000, FIRST + 8 * DAY, FIRST + 9 * DAY]
    original = loopback.Origin.do_GET
    trace = []

    def serve(handler):
        url = urlsplit(handler.path)
        if url.path == "/bars":
            q = dict(parse_qsl(url.query))
            if q.get("bar") == "1s" and "before" not in q:
                stop, count = int(q["after"]), int(q["limit"])
                trace.append((stop, count))
                rows = [[str(t), "3", "5", "1", "4", "2", "7", "8", "1"]
                        for t in reversed(seconds) if t < stop]
                replies[handler.path] = (200, dict(code="0", data=rows[:count]))
        original(handler)

    monkeypatch.setattr(loopback.Origin, "do_GET", serve)
    req = dict(market="OKX:MISTUSD", size="1s", start_ms=FIRST - 3650 * DAY,
               end_ms=FIRST, output=str(tmp_path / "seconds.csv"))
    with loopback.server(replies), pytest.raises(core.FetchError) as exc:
        core.fetch(req, adapter)
    assert exc.value.code == "option" and exc.value.exit_code == 2
    assert "Its first one is of 2025-01-31 08:08:24 (UTC)" in str(exc.value)
    assert trace[:2] == [(req["start_ms"], 1), (FIRST, 1)]
    assert trace[-2:] == [(FIRST + 25000, 300), (FIRST + 24000, 1)]
    assert len(trace) <= 25 and not list(tmp_path.iterdir())


def local_market(monkeypatch, source, listed):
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
                quoteCcy="USD", tickSz="0.01", lotSz="0.001", listTime=str(listed))
    return {"/spot": (200, dict(code="0", data=[item])), "/swap": (200, dict(code="0", data=[]))}


@pytest.mark.parametrize("fault", ["capped", "off-grid"])
def test_inconclusive_opening_downloads_every_minute(monkeypatch, tmp_path, fault):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    import loopback

    spec = importlib.util.spec_from_file_location("pineforge_data._core", os.environ["FETCH_LIB"])
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    adapter = house("OKX")
    replies = local_market(monkeypatch, adapter.source, FIRST)
    expected_calls = list(replies)
    stop = FIRST + 200 * MINUTE
    middle = FIRST + 100 * MINUTE
    minutes = [[str(t), "3.00", "5.10", "1", "4.03", f"{i}.007"]
               for i, t in enumerate(range(FIRST, stop, MINUTE), 1)]

    def answer(end, limit, rows, start=None):
        path = f"/bars?instId=MIST-USD&bar=1m&after={end}"
        if start is not None:
            path += f"&before={start - 1}"
        path += f"&limit={limit}"
        data = [[*row, "7", "8", "1"] for row in reversed(rows)]
        replies[path] = (200, dict(code="0", data=data))
        return path

    if fault == "capped":
        # Every page, including the ordinary data page, returns at most 100 rows.
        expected_calls.extend([
            answer(FIRST, 1, []),
            answer(stop, 1, minutes[-1:]),
            answer(stop, 300, minutes[100:]),
            answer(middle, 1, minutes[99:100]),
            answer(stop, 200, minutes[100:], FIRST),
            answer(middle, 100, minutes[:100], FIRST),
        ])
        # Let the buggy trim finish too: it writes only the newest 100.
        answer(stop, 100, minutes[100:], middle)
    else:
        odd = [str(FIRST - 1), *minutes[0][1:]]
        expected_calls.extend([answer(FIRST, 1, [odd]), answer(stop, 200, minutes, FIRST)])

    path = tmp_path / "bars.csv"
    req = dict(market="OKX:MISTUSD", size="1m", start_ms=FIRST, end_ms=stop, output=str(path))
    with loopback.server(replies) as calls:
        result = core.fetch(req, adapter)
    assert result["bars"] == 200
    assert result["missing_bars"] == 0 and result["gaps"] == []
    raw = b"timestamp,open,high,low,close,volume\n" + b"".join(
        (",".join(row) + "\n").encode() for row in minutes
    )
    assert path.read_bytes() == raw
    assert result["sha256"] == sha256(raw).hexdigest()
    assert calls == expected_calls


@pytest.mark.parametrize("venue,limit,start,stop,legacy,retry", [
    pytest.param(venue, limit, start, stop, legacy, False, id=f"{case}-{venue}")
    for venue, limit in [("BYBIT", 1000), ("OKX", 300), ("COINBASE", 299)]
    for case, start, stop, legacy in [
        ("years-before", FEB - 4 * 365 * DAY, END, None),
        ("opening-day", FEB - DAY, END, None),
        ("after", FEB + DAY + MINUTE, END, None),
        ("wholly-before", FEB - 2 * DAY, FEB - DAY, None),
        ("old-listed", FEB + DAY + MINUTE, END, "listed"),
        ("old-null", FEB - DAY, END, "null"),
    ]
] + [
    pytest.param("COINBASE", 299, FEB - 601 * DAY + 3 * MINUTE, FEB - DAY, None, False,
                 id="two-full-day-pages-COINBASE"),
    pytest.param("OKX", 300, FEB - DAY, END, "late", False, id="old-late-listing-OKX"),
    pytest.param("OKX", 300, FEB - DAY, END, None, True, id="contradiction-OKX"),
    pytest.param("BYBIT", 1000, FEB - DAY, END, None, True, id="contradiction-BYBIT"),
])
def test_first_opening(monkeypatch, tmp_path, venue, limit, start, stop, legacy, retry):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    import loopback

    spec = importlib.util.spec_from_file_location("pineforge_data._core", os.environ["FETCH_LIB"])
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    adapter = house(venue)
    # An instrument's catalogue date can be years newer than its minutes.
    listed = LATE if legacy == "late" else FIRST + 2 * 365 * DAY + 6000
    replies = local_market(monkeypatch, adapter.source, listed)
    trace = []
    opening = FIRST
    contradict = False
    original = loopback.Origin.do_GET
    # Also serve minutes beyond the request. Walking backwards from the
    # reported listing exhausts the old 32 probes before reaching this span.
    available_end = END + 8 * DAY if venue == "OKX" else END
    minutes = {
        t: ([str(t), "3", "5", "1", "4", str(i)] if venue == "COINBASE"
            else [str(t), "3.00", "5.10", "1", "4.03", f"{i}.007"])
        for i, t in enumerate(range(FIRST - MINUTE, available_end, MINUTE), 1)
    }

    def serve(handler):
        url = urlsplit(handler.path)
        if handler.path == "/products/MIST-USD/trades?limit=1&after=2":
            trace.append(("trade", opening))
            stamp = datetime.fromtimestamp(opening // 1000 + 6, UTC).isoformat()
            replies[handler.path] = (200, [{"time": stamp, "trade_id": 1}])
        elif url.path == "/products/MIST-USD/candles":
            query = dict(parse_qsl(url.query))
            interval = query["granularity"]
            a = int(datetime.fromisoformat(query["start"]).timestamp()) * 1000
            b = int(datetime.fromisoformat(query["end"]).timestamp()) * 1000 + 1000
            trace.append((interval, a, b))
            if interval == "60":
                # Changing the reported trade must not move the candles:
                # a minute can exist before that trade on the same day.
                stamps = (t for t in minutes if t >= FIRST)
            else:
                stamps = {"3600": [FEB - 2 * HOUR], "86400": [FEB - DAY, FEB]}[interval]
            data = [[t // 1000, 1, 5, 3, 4, int(minutes[t][-1]) if interval == "60" else 7]
                    for t in stamps if a <= t < b]
            within_budget = len(trace) <= 1 + len(history) + len(pages)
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
            stamps = {minute: minutes, month: [], day: [], hour: []}[interval]
            rows = [minutes[t] for t in stamps if t >= opening
                    and (a is None or a <= t) and (b is None or t < b)][-count:]
            if contradict and a is None and count == limit:
                # The venue just returned the upper row, now denies it exists.
                rows = []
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
    saved_opening = {"listed": FIRST, "null": None, "late": LATE}.get(legacy)
    bound = FIRST - FIRST % DAY if venue == "COINBASE" else FIRST
    first = max(start, saved_opening or start) if legacy else max(start, bound)
    width = limit * MINUTE
    month, day, hour, minute = {
        "BYBIT": ("M", "D", "60", "1"), "OKX": ("1Mutc", "1Dutc", "1H", "1m"),
        "COINBASE": (None, "86400", "3600", "60"),
    }[venue]
    pages = [(minute, a, min(a + width, stop)) for a in range(first, stop, width)]
    if venue != "COINBASE":
        pages = [(key, a, b, (b - a) // MINUTE) for key, a, b in pages]
    else:
        # Coinbase reads each quiet or partially empty page twice.
        pages = [page for page in pages for _ in range(2 if page[1] < FIRST else 1)]

    def before_trade(trade):
        midnight = trade - trade % DAY
        return [(key, a, min(a + 300 * step, midnight))
                for key, step in ((day, DAY), (hour, HOUR))
                for a in range(start - start % step, midnight, 300 * step)]

    history = before_trade(FIRST) if venue == "COINBASE" else []

    def check_probes(probes):
        if venue == "COINBASE":
            assert probes == [("trade", opening), *before_trade(opening)]
            return
        assert 1 <= len(probes) <= 32
        assert probes[0] == (minute, None, start, 1)
        if start > opening:
            assert len(probes) == 1
            return
        assert probes[1] == (minute, None, stop, 1)
        if stop <= opening:
            assert probes[2][:2] == (minute, None)
            assert probes[2][2] > opening and probes[2][3] == 1
            lo, hi = stop, available_end
            probes = probes[1:]
        else:
            lo, hi = start, stop
        # Minutes are continuous from opening to END, so a successful
        # predecessor query here returns the minute just before the bound.
        page = next(i for i, probe in enumerate(probes) if probe[3] == limit)
        for key, left, mid, count in probes[2:page]:
            assert (key, left, count) == (minute, None, 1)
            assert hi - lo > width and lo < mid < hi and mid % MINUTE == 0
            assert abs((mid - lo) - (hi - mid)) <= MINUTE
            if mid > opening:
                hi = mid
            else:
                lo = mid
        assert lo <= opening < hi and hi - lo <= width
        proof = [(minute, None, hi, limit)]
        if lo < opening:
            proof.append((minute, None, opening, 1))
        assert probes[page:] == proof

    def expected(stop):
        return b"timestamp,open,high,low,close,volume\n" + b"".join(
            (",".join(row) + "\n").encode()
            for t, row in minutes.items() if max(first, FIRST) <= t < stop
        )

    def cut(update):
        raise KeyboardInterrupt

    def old_catalogue(old, bound):
        old.delattr(adapter.source, "oldest")
        read = adapter.read_markets

        def listed(*args):
            catalogue = read(*args)
            for item in catalogue["items"]:
                item["first_ms"] = bound
            return catalogue

        old.setattr(adapter, "read_markets", listed)

    with loopback.server(replies):
        if stop <= FIRST:
            refusal = "has no bars of MISTUSD on these days"
            with pytest.raises(core.FetchError, match=refusal) as exc:
                core.fetch(req, adapter)
            assert exc.value.code == "option" and exc.value.exit_code == 2
            phrase = "Its first trade was at" if venue == "COINBASE" else "Its first one is of"
            assert f"{phrase} 2025-01-31 08:08 (UTC)" in str(exc.value)
            assert not path.exists() and not part.exists() and not journal.exists()
            check_probes(trace)
            return
        after_launch = start > FIRST
        with monkeypatch.context() as old:
            if legacy:
                old_catalogue(old, saved_opening)
            with pytest.raises(KeyboardInterrupt):
                core.fetch(req, adapter, cut)
        checkpoint = json.loads(journal.read_bytes())["fetch_v1"]["checkpoint"]
        known = bound if venue == "COINBASE" or not after_launch else None
        assert checkpoint["opening_ms"] == (saved_opening if legacy else known)
        assert checkpoint["next_ms"] == first + width < END
        assert not path.exists() and part.read_bytes() == expected(first + width)
        if legacy == "null":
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
        first_calls = 2 if venue == "COINBASE" and first < FIRST else 1
        assert trace[-first_calls:] == pages[:first_calls]
        probes = trace[:-first_calls]
        if legacy:
            assert not probes
        else:
            check_probes(probes)

        # Starting the store would truncate this uncommitted tail. A newly
        # discovered earlier minute makes the saved trim unsafe.
        with part.open("ab") as stream:
            stream.write(b"unfinished row")
        if legacy == "late" or (venue == "COINBASE" and legacy == "listed"):
            # A saved listing or trade-bar bound is later than today's bound.
            # Refuse before opening the store, even with an uncommitted tail.
            saved = part.read_bytes(), journal.read_bytes()
            trace.clear()
            with pytest.raises(core.FetchError, match="another first bar"):
                core.fetch(req, adapter)
            assert not path.exists() and (part.read_bytes(), journal.read_bytes()) == saved
            check_probes(trace)
            return
        resumed_pages = first_calls
        if retry:
            saved = part.read_bytes(), journal.read_bytes()
            trace.clear()
            contradict = True
            with pytest.raises(core.FetchError) as exc:
                core.fetch(req, adapter)
            contradict = False
            assert exc.value.code == "option" and exc.value.exit_code == 2
            assert str(exc.value) == (
                f"{adapter.source.TITLE} can't confirm the first bar with which this "
                "download began. Try again in a minute. What has come stays where it is."
            )
            page = next(i for i, probe in enumerate(probes) if probe[3] == limit)
            assert trace == probes[:page + 1]
            assert not path.exists() and (part.read_bytes(), journal.read_bytes()) == saved
        elif start < bound:
            saved = part.read_bytes(), journal.read_bytes()
            trace.clear()
            opening -= DAY if venue == "COINBASE" else MINUTE
            with pytest.raises(core.FetchError, match="another first bar"):
                core.fetch(req, adapter)
            check_probes(trace)
            assert not path.exists()
            assert (part.read_bytes(), journal.read_bytes()) == saved

            # No bound at all cannot justify skipping a prefix either.
            with monkeypatch.context() as old:
                old_catalogue(old, None)
                with pytest.raises(core.FetchError, match="can't confirm the first bar"):
                    core.fetch(req, adapter)
                assert not path.exists() and (part.read_bytes(), journal.read_bytes()) == saved

            # A later opening cannot invalidate the older, wider coverage.
            # Interrupt again to verify that the stored bound never advances.
            opening = FIRST + MINUTE
            trace.clear()
            with pytest.raises(KeyboardInterrupt):
                core.fetch(req, adapter, cut)
            second_calls = 2 if venue == "COINBASE" and first + width < FIRST else 1
            check_probes(trace[:-second_calls])
            assert trace[-second_calls:] == pages[first_calls:first_calls + second_calls]
            checkpoint = json.loads(journal.read_bytes())["fetch_v1"]["checkpoint"]
            assert checkpoint["opening_ms"] == bound
            assert part.read_bytes() == expected(first + 2 * width)
            resumed_pages += second_calls

        opening = FIRST
        trace.clear()
        result = core.fetch(req, adapter)
        if legacy:
            probes = trace[:1]
            check_probes(probes)
        assert trace == probes + pages[resumed_pages:]
        assert not part.exists() and not journal.exists()
        trace.clear()
        fresh = tmp_path / "fresh.csv"
        core.fetch(dict(req, output=str(fresh)), adapter)
        assert trace == probes + pages
    raw = expected(END)
    assert path.read_bytes() == fresh.read_bytes() == raw
    assert result["sha256"] == sha256(raw).hexdigest()
    assert result["bars"] == (END - max(first, FIRST)) // MINUTE
    missing = (first - start) // MINUTE
    assert result["missing_bars"] == (max(first, FIRST) - start) // MINUTE
    outside = dict(a=start, b=first, count=missing, kind="outside")
    assert result["gaps"] == ([outside] if missing else [])
