"""The exchange supplies prices; the checker, not fetch, judges them."""

import importlib.util
import io
import json
import os
import zipfile
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from pineforge_data.cli import check, fetch
from pineforge_data.fetch import binance, coinbase, house, okx
from pineforge_data.fetch import bybit as bybit_source
from pineforge_data.fetch._types import Market

FIRST = ["1607904000000", "0", "280.35", "0", "276.95", "10905.15", "3020181.2925"]
SECOND = ["1607990400000", "276.95", "286", "270", "285", "900.50", "250000"]
HEADER = b"timestamp,open,high,low,close,volume\n"


@pytest.fixture
def core():
    spec = importlib.util.spec_from_file_location("pineforge_data._core", os.environ["FETCH_LIB"])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


OPEN_MS = 1_735_689_600_000
EXPECTED = [[OPEN_MS, "9.25", "12.75", "8.125", "10.5", "5.125"]]
# A wider row is refused there: no field proves where the others stand.
EXACT = (bybit_source, coinbase)


@pytest.fixture(params=[
    (bybit_source, [str(OPEN_MS), "9.25", "12.75", "8.125", "10.5", "5.125", "51.25"]),
    (coinbase, [OPEN_MS // 1000, 8.125, 12.75, 9.25, 10.5, 5.125]),
    (okx, [str(OPEN_MS), "9.25", "12.75", "8.125", "10.5", "5.125", "51.25", "51.25", "1"]),
    (binance, [OPEN_MS, "9.25", "12.75", "8.125", "10.5", "5.125",
               OPEN_MS + 59_999, "51.25", 3, "2", "20", "0"]),
    (binance, [OPEN_MS * 1000, "9.25", "12.75", "8.125", "10.5", "5.125",
               OPEN_MS * 1000 + 59_999_999, "51.25", 3, "2", "20", "0"]),
], ids=["bybit", "coinbase", "okx", "binance", "binance-spot-month"])
def candle(request, core):
    venue, row = request.param
    a = OPEN_MS
    b = a + 60_000
    symbol = "MIST-USDT" if venue in (coinbase, okx) else "MISTUSDT"
    market = Market(symbol, "MISTUSDT", "MIST", "USDT", "spot")
    archive = venue is binance and row[0] == OPEN_MS * 1000
    pages = venue.archive_pages if archive else venue.pages
    page, = pages(market, "1m", a, b)
    question = dict(url=page.url, a=a, b=b, tag=venue.tag(market, page))
    if archive:
        question["checksum_url"] = page.checksum_url
    layout = venue.layout(question)
    assert layout["width"] == len(row)

    def read(cells):
        if archive:
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w") as month:
                month.writestr("MISTUSDT-1m-2025-01.csv", ",".join(map(str, cells)) + "\n")
            body = stream.getvalue()
        else:
            rows = [cells]
            for key in reversed(layout["path"]):
                rows = {key: rows}
            body = json.dumps(rows).encode()
        return core.decode(body, layout, a, b, 60_000, b)

    return venue, row, read


def test_candle_width(core, candle):
    venue, row, read = candle
    width = len(row)
    assert read(row) == EXPECTED
    for i in range(width):
        with pytest.raises(core.FetchError, match=f"expected {width} fields, found {width - 1}"):
            read(row[:i] + row[i + 1:])

    unusual = row.copy()
    unusual[2] = "7"
    assert read(unusual) == [[OPEN_MS, "9.25", "7", "8.125", "10.5", "5.125"]]

    if venue is okx:
        assert read([*row[:-1], "0", "extra"]) == []
        assert read([*row[:-1], "2"]) == []
        with pytest.raises(core.FetchError, match="expected 9 fields, found 10"):
            read([*row[:-1], "2", row[-1]])
        # Even a plausible flag must not hide a price shift in an open row.
        with pytest.raises(core.FetchError, match="expected 9 fields, found 10"):
            read([row[0], "20", *row[1:7], "0", "1"])


def test_trailing_candle_metadata(core, candle):
    venue, row, read = candle
    if venue in EXACT:
        # Nothing behind the volume distinguishes appended metadata from shifted numbers.
        too_wide = f"expected {len(row)} fields, found "
        with pytest.raises(core.FetchError, match=f"{too_wide}{len(row) + 1}") as error:
            read([*row, "extra"])
        assert "a newer version of pineforge-data may know them" in str(error.value)
        with pytest.raises(core.FetchError, match=f"{too_wide}{len(row) + 2}"):
            read([*row, "extra", {"source": 2}])
        return
    assert read([*row, "extra"]) == EXPECTED
    assert read([*row, "extra", {"source": 2}]) == EXPECTED
    if venue is binance:
        assert read([row[0], "0", *row[2:], "extra"]) == [
            [OPEN_MS, "0", "12.75", "8.125", "10.5", "5.125"]
        ]


def test_numeric_candle_insertions(core, candle):
    venue, row, read = candle
    width = len(row)
    too_wide = f"expected {width} fields, found {width + 1}"
    # Below, inside and above the price range, a trade count and a timestamp.
    # A new low of 7 or close of 11 still fits; a new volume never changes the bounds.
    for value in (7, 11, 13, 37, int(row[0]) + 60):
        for i in reversed(range(width + 1)):
            cells = [*row[:i], value, *row[i:]]
            try:
                decoded = read(cells)
            except core.FetchError as error:
                assert error.code == "format" and too_wide in str(error), (i, value, error)
                assert i < width or venue in EXACT, (i, value, error)
            else:
                assert venue not in EXACT, (i, value)
                assert decoded == EXPECTED, (i, value)


@pytest.mark.parametrize("candle", [
    (bybit_source, [str(OPEN_MS), "0.25", "0.25", "0.25", "0.25", "0", "0"]),
    (bybit_source, [str(OPEN_MS), "0.002", "0.003", "0.001", "0.0025", "400", "0.9"]),
], indirect=True, ids=["no-trade", "traded"])
def test_an_extra_number_in_a_cheap_market(core, candle):
    # At such prices the turnover fits the moved numbers, too.
    _, row, read = candle
    assert read(row) == [[OPEN_MS, *row[1:6]]]
    for value in ("37", "0", str(OPEN_MS + 59_999)):
        for i in range(1, 7):
            with pytest.raises(core.FetchError, match="expected 7 fields, found 8"):
                read([*row[:i], value, *row[i:]])


@pytest.fixture
def bybit(monkeypatch, core):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    import loopback

    monkeypatch.setattr(fetch, "_compiled", lambda: core)
    source = house("BYBIT").source
    monkeypatch.setattr(source, "HOSTS", ["localhost"])
    monkeypatch.setattr(source, "PER_MINUTE", 6000)
    for field in ("spot", "linear", "kline"):
        monkeypatch.setattr(source, "_" + field.upper(), "https://localhost/" + field)
    market = dict(symbol="BCHUSDT", baseCoin="BCH", quoteCoin="USDT", status="Trading",
                  contractType="LinearPerpetual", priceFilter={"tickSize": "0.01"},
                  lotSizeFilter={"qtyStep": "0.01"})

    def reply(category, rows):
        result = dict(category=category, symbol="BCHUSDT", list=rows)
        return 200, dict(retCode=0, retMsg="OK", result=result)

    replies = {"/spot": reply("spot", []), "/linear": reply("linear", [market])}
    bars = [FIRST.copy(), SECOND.copy()]
    original = loopback.Origin.do_GET

    def serve(handler):
        url = urlsplit(handler.path)
        if url.path == "/kline":
            q = parse_qs(url.query)
            assert q["interval"] == ["D"] and q["symbol"] == ["BCHUSDT"]
            start = int(q.get("start", ["0"])[0])
            rows = [row for row in reversed(bars) if start <= int(row[0]) <= int(q["end"][0])]
            replies[handler.path] = reply("linear", rows[:int(q["limit"][0])])
        original(handler)

    monkeypatch.setattr(loopback.Origin, "do_GET", serve)
    with loopback.server(replies):
        yield bars


def csv(*rows):
    return HEADER + b"".join((",".join(row[:6]) + "\n").encode() for row in rows)


def test_first_day_then_append_then_check(bybit, tmp_path, capsys):
    path = tmp_path / "bch.csv"
    args = ["BYBIT:BCHUSDT.P", "1d", "2020-12-13"]
    assert fetch.main([*args, "2020-12-15", "-o", str(path)]) == 0
    assert path.read_bytes() == csv(FIRST)
    out, err = capsys.readouterr()
    assert "zero" not in (out + err).lower() and "invalid OHLCV" not in out + err
    assert fetch.main([*args, "2020-12-16", "-o", str(path), "--append", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    expected = csv(FIRST, SECOND)
    assert path.read_bytes() == expected
    assert (report["bars"], report["added"], report["changed"]) == (2, 1, 0)
    assert report["sha256"] == sha256(expected).hexdigest()
    assert check.main([str(path), "--bar", "1D", "--json"]) == 1
    checked = json.loads(capsys.readouterr().out)
    finding, = [f for f in checked["findings"] if f["kind"] == "zero_price"]
    assert finding["count"] == 1 and finding["places"][0]["line"] == 2
    assert path.read_bytes() == expected


@pytest.mark.parametrize("zero_in", ["file", "answer"])
def test_changed_first_day_and_interrupted_append(bybit, tmp_path, zero_in):
    normal = [FIRST[0], "275", FIRST[2], "274", *FIRST[4:]]
    saved, fresh = (FIRST, normal) if zero_in == "file" else (normal, FIRST)
    bybit[0] = fresh.copy()
    path = tmp_path / "growing.csv"
    path.write_bytes(csv(saved))
    request = dict(market="BYBIT:BCHUSDT.P", size="1d", start_ms=int(FIRST[0]),
                   end_ms=int(SECOND[0]) + 86_400_000, output=str(path), append=True)
    core = fetch._compiled()
    adapter = house("BYBIT")

    def stop(update):
        if update["bars"] == 2:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        core.fetch(request, adapter, stop)
    assert path.read_bytes() == csv(saved)
    assert Path(f"{path}.fetching").read_bytes() == csv(fresh, SECOND)
    result = core.fetch(request, adapter)
    assert (result["added"], result["changed"]) == (1, 1)
    assert path.read_bytes() == csv(fresh, SECOND)
