"""Exercise saved and newly settled ends over a private loopback catalogue clock."""
import importlib.util
import io
import json
import os
import zipfile
from email.utils import formatdate
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from pineforge_data.fetch import house

MINUTE = 60_000
OLD = 1_738_368_000_000  # A month boundary.
START = OLD - 301 * MINUTE
LATER = OLD + 10 * MINUTE


@pytest.fixture
def origin(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    import loopback

    spec = importlib.util.spec_from_file_location("pineforge_data._core", os.environ["FETCH_LIB"])
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    return core, loopback


@pytest.mark.parametrize("case", [
    "first", "last", "twice", "published", "ended", "named", "quiet", "rollback", "unverified",
])
def test_resume_end(monkeypatch, tmp_path, origin, case, coinbase_opening):
    core, loopback = origin
    adapter = house("COINBASE")
    source = adapter.source
    monkeypatch.setattr(source, "HOSTS", ["localhost"])
    monkeypatch.setattr(source, "_PRODUCTS", "https://localhost/products")
    monkeypatch.setattr(source, "PER_MINUTE", 6000)
    now = OLD

    def clock(handler, timestamp=None):
        return formatdate(now // 1000 + 35, usegmt=True)

    monkeypatch.setattr(loopback.Origin, "date_time_string", clock)
    product = dict(id="MIST-USD", base_currency="MIST", quote_currency="USD",
                   quote_increment="0.01", base_increment="0.001")
    opening = coinbase_opening(START)
    replies = {"/products": (200, [product]), **opening}
    retired = OLD - MINUTE
    if case == "ended":
        listing = adapter.read_markets

        def ended(*args):
            result = listing(*args)
            result["items"][0]["end_ms"] = retired
            return result

        monkeypatch.setattr(adapter, "read_markets", ended)
    path = tmp_path / "download.csv"
    part = tmp_path / "download.csv.fetching"
    note = tmp_path / "download.csv.fetching.json"
    req = dict(market="COINBASE:MISTUSD", size="1m", start_ms=START,
               end_ms=OLD if case == "named" else None, output=str(path))
    gap = OLD + 4 * MINUTE if case == "quiet" else None
    for a in (START, START + 299 * MINUTE, OLD):
        for b in (START + 299 * MINUTE, retired, OLD, LATER):
            if not a < b <= a + 299 * MINUTE:
                continue
            url = urlsplit(source._url("MIST-USD", MINUTE, a, b))
            rows = [[t // 1000, 1, 5, 2, 4, (t - START) // MINUTE + 1]
                    for t in range(a, b, MINUTE) if t != gap]
            replies[url.path + "?" + url.query] = (200, rows)

    def cut(update):
        if case == "first" or update["next_ms"] == (retired if case == "ended" else OLD):
            raise KeyboardInterrupt

    with loopback.server(replies) as calls:
        with pytest.raises(KeyboardInterrupt):
            core.fetch(req, adapter, cut)
        assert not path.exists()
        original = part.read_bytes(), note.read_bytes()
        envelope = json.loads(original[1])
        record = envelope["fetch_v1"]
        assert record["checkpoint"]["end_ms"] == OLD
        assert record["checkpoint"]["plan_complete"] == (case != "first")
        # A clock correction moves the settled minute back, but the saved close has passed.
        now = OLD - 10_000 if case == "rollback" else LATER
        if case == "twice":
            def interrupt(*args):
                raise KeyboardInterrupt

            with monkeypatch.context() as patch:
                patch.setattr(adapter, "questions", interrupt)
                with pytest.raises(KeyboardInterrupt):
                    core.fetch(req, adapter)
            assert (part.read_bytes(), note.read_bytes()) == original
        calls.clear()
        if case in ("published", "unverified"):
            if case == "published":
                record["publishing"] = True
            else:
                record["checkpoint"]["plan_complete"] = False
            digest = sha256(json.dumps(record, sort_keys=True, separators=(",", ":")).encode())
            envelope["sha256"] = digest.hexdigest()
            note.write_bytes(json.dumps(envelope).encode())
            if case == "unverified":
                saved = note.read_bytes()
                with pytest.raises(core.FetchError, match="can't safely go on"):
                    core.fetch(req, adapter)
                assert calls == ["/products", *opening] and not path.exists()
                assert (part.read_bytes(), note.read_bytes()) == (original[0], saved)
                return
            part.rename(path)
            before = path.stat()
        result = core.fetch(req, adapter)
        assert not part.exists() and not note.exists()
        if case in ("published", "rollback"):
            assert calls == ["/products", *opening] and path.read_bytes() == original[0]
            if case == "published":
                after = path.stat()
                assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)
            assert result["end_ms"] == OLD
            return
        fresh = tmp_path / "fresh.csv"
        other = core.fetch(dict(req, output=str(fresh)), adapter)
        assert result["end_ms"] == (OLD if case == "named" else LATER)
        assert result["bars"] == (301 if case == "named" else 300 if case == "ended"
                                  else 310 if case == "quiet" else 311)
        assert result["missing_bars"] == (11 if case == "ended" else int(case == "quiet"))
        for field in ("end_ms", "stop_ms", "bars", "missing_bars", "gaps", "sha256"):
            assert result[field] == other[field]
        assert path.read_bytes() == fresh.read_bytes()


def test_resume_across_archives(monkeypatch, tmp_path, origin):
    core, loopback = origin
    adapter = house("BINANCE")
    source = adapter.source
    spot, perp = "https://localhost/api/v3/", "https://localhost/fapi/v1/"
    monkeypatch.setattr(source, "HOSTS", ["localhost"])
    monkeypatch.setattr(source, "_SPOT", spot)
    monkeypatch.setattr(source, "_PERP", perp)
    monkeypatch.setattr(source, "_FILES", "https://localhost/data/")
    monkeypatch.setattr(source, "_KLINES", {"spot": spot + "klines", "perpetual": perp + "klines"})
    monkeypatch.setattr(source, "PER_MINUTE", 6000)
    item = dict(symbol="MISTUSD", baseAsset="MIST", quoteAsset="USD", status="TRADING",
                isSpotTradingAllowed=True, filters=[dict(filterType="PRICE_FILTER", tickSize="1"),
                                                   dict(filterType="LOT_SIZE", stepSize="1")])
    start = OLD - 11 * MINUTE
    cut_at = OLD - MINUTE
    now = cut_at

    def clock(handler, timestamp=None):
        return formatdate(now // 1000 + 35, usegmt=True)

    monkeypatch.setattr(loopback.Origin, "date_time_string", clock)
    rows = [[t, "3", "5", "1", "4", str(i + 1), t + MINUTE - 1, "4", 1, "1", "4", "0"]
            for i, t in enumerate(range(start, LATER, MINUTE))]
    monthly = "/data/spot/monthly/klines/MISTUSD/1m/MISTUSD-1m-2025-"
    jan, feb = monthly + "01.zip", monthly + "02.zip"
    base = "/api/v3/klines?symbol=MISTUSD&interval=1m&startTime="
    replies = {
        "/api/v3/exchangeInfo": (200, {"symbols": [item]}),
        "/fapi/v1/exchangeInfo": (200, {"symbols": []}),
        base + "0&limit=1": (200, rows[:1]), jan: (404, {}), feb: (404, {}),
    }
    for a, b in [(start, cut_at), (cut_at, OLD), (start, OLD), (OLD, LATER)]:
        page = f"{base}{a}&endTime={b - 1}&limit={(b - a) // MINUTE}"
        replies[page] = 200, [row for row in rows if a <= row[0] < b]

    binary = {}
    get = loopback.Origin.do_GET

    def serve(handler):
        if handler.path not in binary:
            return get(handler)
        handler.server.calls.append(handler.path)
        body = binary[handler.path]
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(body)

    monkeypatch.setattr(loopback.Origin, "do_GET", serve)
    path = tmp_path / "resumed.csv"
    fresh = tmp_path / "fresh.csv"
    req = dict(market="BINANCE:MISTUSD", size="1m", start_ms=start, end_ms=None, output=str(path))

    def cut(update):
        assert update["next_ms"] == cut_at
        raise KeyboardInterrupt

    with loopback.server(replies) as calls:
        with pytest.raises(KeyboardInterrupt):
            core.fetch(req, adapter, cut)
        assert jan in calls and not path.exists()
        calls.clear()
        now = LATER
        # January's archive is published between the two invocations.
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr(Path(jan).stem + ".csv", "".join(
                ",".join(map(str, row)) + "\n" for row in rows if row[0] < OLD
            ))
        binary[jan] = buf.getvalue()
        digest = sha256(binary[jan]).hexdigest()
        binary[jan + ".CHECKSUM"] = f"{digest}  {Path(jan).name}\n".encode()
        result = core.fetch(req, adapter)
        assert result["end_ms"] == LATER
        assert jan + ".CHECKSUM" in calls and feb in calls
        other = core.fetch(dict(req, output=str(fresh)), adapter)
    assert result["bars"] == len(rows)
    for field in ("end_ms", "stop_ms", "bars", "missing_bars", "gaps", "sha256"):
        assert result[field] == other[field]
    assert path.read_bytes() == fresh.read_bytes()
