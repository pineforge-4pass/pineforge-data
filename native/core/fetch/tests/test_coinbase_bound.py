"""A trade can establish a lower bound; a missing candle in another size cannot."""
import importlib.util
import os
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from pineforge_data.fetch import house


@pytest.mark.parametrize("case", ["early", "seven", "absent", "broken", "before", "floor"])
def test_isolated_minute(monkeypatch, tmp_path, case):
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
    probe = "/products/MIST-USD/trades?limit=1&after=2"
    minute = int(datetime(2015, 1, 8, 1, 24, tzinfo=UTC).timestamp())
    later = int(datetime(2015, 2, 1, tzinfo=UTC).timestamp())
    rows = {60: [minute, later], 3600: [later], 86400: [later]}
    trade = minute - 35 * 86400 if case == "early" else minute + 56
    timestamp = datetime.fromtimestamp(trade, UTC).strftime("%Y-%m-%dT%H:%M:%S.500Z")
    item = {"trade_id": 7 if case == "seven" else 1, "time": timestamp}
    answers = {"absent": (404, {"message": "NotFound"}), "broken": (200, [{}])}
    replies = {"/products": (200, [market]), probe: answers.get(case, (200, [item]))}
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
    end = minute if case == "before" else minute + 60
    req = dict(market="COINBASE:MISTUSD", size="1m", start_ms=(minute-60)*1000,
               end_ms=end*1000, output=str(path))
    with loopback.server(replies) as calls:
        if case == "before":
            with pytest.raises(core.FetchError) as exc:
                core.fetch(req, adapter)
            assert exc.value.exit_code == 2
            assert "Its first trade was at 2015-01-08 01:24 (UTC)" in str(exc.value)
            assert calls == ["/products", probe] and not list(tmp_path.iterdir())
            return
        result = core.fetch(req, adapter)
    assert calls[:2] == ["/products", probe] and calls.count(probe) == 1
    assert result["bars"] == 1 and result["first_ms"] == minute * 1000
    assert result["missing_bars"] == 1
    assert path.read_text().splitlines() == [
        "timestamp,open,high,low,close,volume", f"{minute*1000},3,5,1,4,{(minute//60)%19+1}",
    ]
    if case == "floor":
        assert trace == [(60, minute, end)]
        assert result["gaps"] == [dict(a=(minute-60)*1000, b=minute*1000, count=1, kind="outside")]
    else:
        assert trace == [(60, minute-60, end)] * 2
        assert result["gaps"] == []
