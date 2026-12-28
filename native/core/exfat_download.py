"""Run the installed Binance command on the default disk or the one at TMPDIR."""

import hashlib
import io
import json
import os
import tempfile
from contextlib import chdir, redirect_stderr, redirect_stdout
from decimal import Decimal
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
from unittest.mock import patch

from loopback import server

from pineforge_data import _core
from pineforge_data.cli import fetch
from pineforge_data.fetch import binance

# The last 1,000 minutes of January and the first of February 1970. Neither month's file is there,
# so Binance REST is asked for each. The market is two minutes older than the request.
STEP = 60_000
BORN = 31 * 86_400_000 - 1002 * STEP
START, END = "1970-01-31T07:20Z", "1970-02-01T00:01Z"
JANUARY, FEBRUARY = (
    f"/data/spot/monthly/klines/MISTUSD/1m/MISTUSD-1m-1970-{month}.zip" for month in ("01", "02")
)
SPOT, PERP = "/api/v3/exchangeInfo", "/fapi/v1/exchangeInfo"
PRICES, FACTS = Path("bars.csv"), Path("market.json")
PREFIX, JOURNAL = Path("bars.csv.fetching"), Path("bars.csv.fetching.json")
INTERRUPTED = "Ctrl-C"


def catalogue(*, spot=True, base="MIST", quote="USD", tick="0.02", lot="0.005"):
    item = dict(symbol="MISTUSD", baseAsset=base, quoteAsset=quote, status="TRADING",
                filters=[dict(filterType="PRICE_FILTER", tickSize=tick),
                         dict(filterType="LOT_SIZE", stepSize=lot)])
    if spot:
        item.update(isSpotTradingAllowed=True)
    else:
        item.update(contractType="PERPETUAL", marginAsset=quote)
    return {"symbols": [item]}


def values(i):
    # Distinct OHLCV on every opening, with significant spelling (including trailing zeros).
    zeros = "0" * (i % 3)
    return (f"{2 * i + 6}.1{zeros}", f"{5 * i + 9}.20{zeros}", f"{i + 5}.32{zeros}",
            f"{3 * i + 7}.400{zeros}", f"{4 * i + 14}.005{zeros}")


def at(i):
    return BORN + i * STEP


def page(start, stop):
    path = (f"/api/v3/klines?symbol=MISTUSD&interval=1m&startTime={at(start)}"
            f"&endTime={at(stop) - 1}&limit={stop - start}")
    rows = []
    for i in range(start, stop):
        fields = values(i)
        close, volume = fields[3:]
        quote = str(Decimal(close) * Decimal(volume))
        rows.append([at(i), *fields, at(i + 1) - 1, quote, 1, "1", close, "0"])
    return path, rows


def trial():
    probe = "/api/v3/klines?symbol=MISTUSD&interval=1m&startTime=0&limit=1"
    first, rows = page(2, 1002)
    last, tail = page(1002, 1003)
    replies = {SPOT: (200, catalogue()), PERP: (200, catalogue(spot=False)),
               probe: (200, page(0, 1)[1]), first: (200, rows), last: (200, tail)}
    expected_rows = [f"{at(i)},{','.join(values(i))}\n".encode() for i in range(2, 1003)]
    prefix = b"timestamp,open,high,low,close,volume\n" + b"".join(expected_rows[:-1])
    complete = prefix + expected_rows[-1]
    args = ["BINANCE:MISTUSD", "1m", START, END, "-o", str(PRICES), "--json"]

    def run(expected, status=0, message="", *, overwrite=True, market=True):
        calls.clear()
        out, err = io.StringIO(), io.StringIO()
        options = ["--market-file", str(FACTS)] if market else []
        if overwrite:
            options.append("--overwrite")
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = fetch.main([*args, *options])
            except KeyboardInterrupt:  # said already; the process would end by the signal now
                code = INTERRUPTED
        output, errors = out.getvalue(), err.getvalue()
        assert code == status and calls == expected, (code, calls, errors)
        if status:
            assert not output and message in errors, (message, errors)
            return None
        leftovers = list(Path(".").glob("*.fetching*"))
        assert not leftovers, leftovers
        prices = PRICES.read_bytes()
        assert prices == complete, "CSV bytes differ from the expected candles"
        report = json.loads(output)
        requests = report.pop("requests")
        digest = hashlib.sha256(complete).hexdigest()
        assert requests == (10 if first not in calls else 7)
        assert "opening_ms" not in report
        assert report["bars"] == 1001 and report["sha256"] == digest
        return prices, report, FACTS.read_bytes()

    with server(replies) as calls:
        head = [SPOT, PERP, probe]
        whole = [*head, JANUARY, first, FEBRUARY, last]
        fresh = run(whole, overwrite=False)
        assert (fresh[1]["price_step"], fresh[1]["size_step"]) == ("0.02", "0.005")
        market = fresh[1]["market"]
        assert (market["price_step"], market["size_step"]) == ("0.02", "0.005")
        assert (market["base"], market["quote"]) == ("MIST", "USD")
        facts = json.loads(fresh[2], parse_float=Decimal)
        steps = Decimal("0.02"), Decimal("0.005")
        assert (facts["mintick"], facts["mincontract"]) == steps
        assert (facts["basecurrency"], facts["currency"]) == ("MIST", "USD")
        run([], 2, "--overwrite", overwrite=False)
        files = PRICES.read_bytes(), FACTS.read_bytes()
        assert files == (complete, fresh[2])
        # Exercise the native price-file check even when no market file was requested.
        run(head, 2, "--overwrite", overwrite=False, market=False)
        files = PRICES.read_bytes(), FACTS.read_bytes()
        assert files == (complete, fresh[2])
        PRICES.write_bytes(b"old prices")
        FACTS.write_bytes(b"old facts")
        overwritten = run(whole)
        assert overwritten == fresh

        # Where the exchange refuses only the perpetuals' list, spot markets still load.
        refused = 451, {"code": 0, "msg": "Service unavailable from a restricted location."}
        with patch.dict(replies, {PERP: refused}):
            assert run(whole) == fresh
        files = PRICES.read_bytes(), FACTS.read_bytes()
        with patch.dict(replies, {SPOT: refused}):
            run([SPOT, PERP], 2, "restricted location")
        assert files == (PRICES.read_bytes(), FACTS.read_bytes())

        # Interrupt an overwrite after the first page is durable.
        PRICES.write_bytes(b"old prices")
        FACTS.write_bytes(b"old facts")
        replies[SPOT] = 200, catalogue(tick="0.01", lot="0.001")
        with patch.object(fetch._Progress, "__call__", side_effect=KeyboardInterrupt):
            run([*head, JANUARY, first], INTERRUPTED, "stopped")
        saved = JOURNAL.read_bytes()
        journal = json.loads(saved)
        (version,) = journal.keys() & {"fetch_v1", "fetch_v2"}
        state = journal[version]["checkpoint"]
        assert state["bars"] == 1000 and state["next_ms"] == at(1002)
        assert state["opening_ms"] == at(0)
        assert (state["price_step"], state["size_step"]) == ("0.01", "0.001")

        def unchanged():
            files = PRICES.read_bytes(), FACTS.read_bytes()
            pending = PREFIX.read_bytes(), JOURNAL.read_bytes()
            assert files == (b"old prices", b"old facts")
            assert pending == (prefix, saved)

        unchanged()
        replies[SPOT] = 200, catalogue()
        missing = catalogue()
        del missing["symbols"][0]["filters"][0]["tickSize"]
        suffix = [*head, FEBRUARY, last]
        # Compare before clipping: an earlier opening must still be refused.
        with patch.dict(replies, {probe: (200, page(-1, 0)[1])}):
            run(head, 2, "names another first bar")
        unchanged()
        for path, reply, status, reason in (
            (SPOT, (200, catalogue(base="MIS", quote="TUSD")), 2, "currency has changed"),
            (SPOT, (200, missing), 2, "tickSize"),
            (last, (409, tail), 1, "HTTP 409"),
            (last, (200, {"code": -1121, "msg": "unknown MISTUSD"}), 2, "unknown MISTUSD"),
        ):
            with patch.dict(replies, {path: reply}):
                run([SPOT, PERP] if path == SPOT else suffix, status, reason)
            unchanged()
            print(f"Refused ({status}): {reason}; both old files and checkpoint intact")
        # A later opening preserves the wider coverage of the saved prefix.
        with patch.dict(replies, {probe: (200, page(1, 2)[1])}):
            resumed = run(suffix)
        assert resumed == fresh, "resumed prices, report or market file differ"


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run this trial without -O: it requires assertions.")
    compiled = _core.__file__.endswith(tuple(EXTENSION_SUFFIXES))
    assert compiled, _core.__file__
    spot, perp = "https://localhost/api/v3/", "https://localhost/fapi/v1/"
    with (
        tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as directory,
        chdir(directory),
        patch.multiple(binance, HOSTS=["localhost"], _SPOT=spot, _PERP=perp,
                       _FILES="https://localhost/data/",
                       _KLINES={"spot": spot + "klines", "perpetual": perp + "klines"}),
    ):
        trial()
    print("PASS: installed Binance CLI download, overwrite, refusals and resume with new steps")
