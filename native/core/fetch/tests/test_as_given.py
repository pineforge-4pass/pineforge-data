"""The exchange supplies prices; the checker, not fetch, judges them."""

import importlib.util
import json
import os
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from pineforge_data.cli import check, fetch
from pineforge_data.fetch import binance
from pineforge_data.fetch import bybit as bybit_source
from pineforge_data.fetch import coinbase, house, okx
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


@pytest.mark.parametrize(("venue", "symbol", "row"), [
    (bybit_source, "BCHUSDT", [FIRST[0], "9", "12", "8", "10", "5", "50"]),
    (coinbase, "BCH-USDT", [int(FIRST[0]) // 1000, 8, 12, 9, 10, 5]),
    # A shift moves "0" into the flag: check prices before dropping an open row.
    (okx, "BCH-USDT", [FIRST[0], "9", "12", "8", "10", "5", "50", "0", "1"]),
    (binance, "BCHUSDT", [int(FIRST[0]), "9", "12", "8", "10", "5",
                          int(FIRST[0]) + 59_999, "50", 3, "2", "20", "0"]),
], ids=["bybit", "coinbase", "okx", "binance"])
def test_json_candle_width(core, venue, symbol, row):
    a = int(FIRST[0])
    b = a + 60_000
    market = Market(symbol, "BCHUSDT", "BCH", "USDT", "spot")
    page, = venue.pages(market, "1m", a, b)
    layout = venue.layout(dict(url=page.url, a=a, b=b, tag=venue.tag(market, page)))
    width = len(row)
    assert layout["width"] == width

    def read(cells):
        body = [cells]
        for key in reversed(layout["path"]):
            body = {key: body}
        return core.decode(json.dumps(body).encode(), layout, a, b, 60_000, b)

    known = read(row)
    assert known == [[a, "9", "12", "8", "10", "5"]]
    assert read([*row, "extra"]) == known
    assert read([*row, "extra", {"source": 2}]) == known

    for i in range(width):
        with pytest.raises(core.FetchError, match=f"expected {width} fields, found {width - 1}"):
            read(row[:i] + row[i + 1:])

    # Bybit and Coinbase cannot detect a number inserted just before volume.
    too_wide = f"expected {width} fields, found {width + 1}"
    for i, value in enumerate([row[0], 20, 1, 20, 20]):
        with pytest.raises(core.FetchError, match=too_wide):
            read([*row[:i], value, *row[i:]])

    unusual = row.copy()
    unusual[2] = "7"
    assert read(unusual) == [[a, "9", "7", "8", "10", "5"]]

    if venue is okx:
        assert read([*row[:-1], "0", "extra"]) == []
        assert read([*row[:-1], "2"]) == []
        with pytest.raises(core.FetchError, match=too_wide):
            read([*row[:-1], "2", row[-1]])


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
