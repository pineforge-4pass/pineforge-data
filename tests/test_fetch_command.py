"""The command for downloads: what a person types, and what the last lines say. No network."""

from __future__ import annotations

import hashlib
import io
import json
import os
import signal
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pineforge_data import fetch
from pineforge_data.cli import backtest
from pineforge_data.cli import fetch as command

DAY = 86_400_000
FIRST = 1_609_459_200_000  # 1 January 2021
FACTS = {
    "name": "BINANCE", "title": "Binance",
    "sizes": {"1m": 60_000, "4h": 14_400_000, "1d": DAY, "1w": 7 * DAY},
    "anchor_ms": {"1w": 4 * DAY}, "terms": "https://example.org/terms", "quiet": False,
    "notes": [], "hosts": ["example.org"], "per_minute": 60, "concurrency": 1,
    "volume_unit": "base",
}
LISTING = {
    "id": "BTCUSDT", "tv": "BTCUSDT.P", "base": "BTC", "quote": "USDT", "kind": "perpetual",
    "price_step": "0.10", "size_step": "0.001",
}


class CoreError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.code, self.message, self.exit_code, self.details = code, message, exit_code, {}


class Core:
    """Stands in for the compiled module: keeps the request and gives what a test wants."""

    FetchError = CoreError

    def __init__(self, **result: object) -> None:
        self.asked: list[dict[str, Any]] = []
        self.query: str | None = None
        self.error: BaseException | None = None
        self.steps: list[dict[str, object]] = []
        self.result: dict[str, object] = {
            "file": "btc.csv", "sha256": "ab" * 32, "bars": 2880, "first_ms": FIRST,
            "last_ms": FIRST + 2 * DAY - 60_000, "missing_bars": 0, "gaps": [], "requests": 3,
            "notes": [], "terms": "https://example.org/terms", "price_step": "0.10",
            "size_step": "0.001", "volume_unit": "base", "market": LISTING,
            "empty_bars": 0, "empty_runs": [], "mended": [], **result,
        }

    def fetch(self, request: dict[str, Any], _house: object, progress: Any) -> dict[str, object]:
        self.asked.append(request)
        for step in self.steps:
            progress(step)
        if self.error is not None:
            raise self.error
        return self.result

    def markets(self, _house: object, query: str) -> list[dict[str, object]]:
        self.query = query
        return [LISTING, {**LISTING, "tv": "BTCUSDT", "kind": "spot", "size_step": "0.00001"}]


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Core:
    monkeypatch.chdir(tmp_path)
    fake = Core()
    monkeypatch.setattr(command, "_compiled", lambda: fake)
    source = fetch.house("BINANCE")
    monkeypatch.setattr(source, "describe", lambda: dict(FACTS))
    monkeypatch.setattr(command, "house", lambda name: source)
    monkeypatch.setattr(command, "_now", lambda: FIRST + 10 * DAY + 1)
    return fake


def run(line: str) -> int:
    return command.main(line.split())


@pytest.mark.parametrize("extra", ["", " --json"])
@pytest.mark.parametrize(("bars", "words"), [(262_080, "262,080 bars are"), (1, "1 bar is")])
def test_resume_notice(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    extra: str, bars: int, words: str,
) -> None:
    def fetch_saved(request: object, source: object, progress: Any) -> dict[str, object]:
        progress.resumed(bars, FIRST + DAY - 60_000)
        return core.result

    monkeypatch.setattr(core, "fetch", fetch_saved)
    assert run("BINANCE:BTCUSDT.P 1m 2020-01-01 2021-01-03 -o btc.csv" + extra) == 0
    said = capsys.readouterr()
    if extra:
        assert not said.err and json.loads(said.out) == core.result
    else:
        assert said.err == (
            f"{words} here already, up to 2021-01-01 23:59 (UTC). Going on from there.\n"
        )


def test_size_list_marks_the_spot_interval_without_changing_requests(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(command, "house", fetch.house)
    assert run("BINANCE:CLOUDUSD.P 1M 2021-01-01") == 2
    assert core.asked == []
    assert "pineforge-fetch has no bars of 1M at Binance. It has 1s (spot only), 1m, " in (
        capsys.readouterr().err
    )
    assert run("BINANCE:CLOUDUSD 1s 2021-01-01") == 0
    assert core.asked[0]["size"] == "1s"


@pytest.mark.parametrize(("symbol", "wanted", "load", "script", "pine"), [
    ("BINANCE:INKUSD.P", "1w", "1d", "1W", "1W"),
    ("BINANCE:INKUSD", "7m", "1m", "7", "7"),
    ("BINANCE:INKUSD", "10s", "1s", "10S", "10S"),
    ("OKX:INKUSD.P", "8h", "4h", "8h", "480"),
    ("OKX:INKUSD.P", "15S", "1s", "15S", "15S"),
    ("COINBASE:INKUSD", "4h", "1h", "4h", "240"),
    ("COINBASE:INKUSD", "90", "15m", "90", "90"),
    ("BYBIT:INKUSD.P", "45m", "15m", "45", "45"),
    ("BYBIT:INKUSD", "3D", "1d", "3D", "3D"),
])
def test_unsupported_size_suggests_a_load_and_a_valid_backtest(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    symbol: str, wanted: str, load: str, script: str, pine: str,
) -> None:
    monkeypatch.setattr(command, "house", fetch.house)
    venue, market = symbol.split(":")
    source = fetch.house(venue)
    facts = source.describe()
    choices = ", ".join(source.size_label(size) for size in facts["sizes"])
    assert run(f"{symbol} {wanted} 2021-01-01") == 2
    assert core.asked == []
    said = capsys.readouterr().err
    assert said == (
        f"error: pineforge-fetch has no bars of {wanted} at {facts['title']}. It has {choices}. "
        f"Load {load} and let the backtest make them: --timeframe {load} "
        f"--script-timeframe {script}.\n"
    )
    args = backtest.build_parser().parse_args([
        "--pine", "ink.pine", "--venue", venue, "--symbol", market, "--start", "0", "--end", "1",
        *said.split("make them: ")[1].rstrip(".\n").split(),
    ])
    assert (args.timeframe, args.script_timeframe) == (load, pine)
    assert run(f"{symbol} {args.timeframe} 2021-01-01") == 0
    assert core.asked[0]["size"] == load


@pytest.mark.parametrize(("symbol", "wanted"), [
    ("BINANCE:INKUSD.P", "1s"), ("BINANCE:inkusd.p", "10s"), ("BYBIT:INKUSD", "10s"),
    ("COINBASE:INKUSD", "90s"), ("OKX:INKUSD", "0m"), ("BINANCE:INKUSD", "1M"),
    ("COINBASE:INKUSD", "2x"), ("BYBIT:INKUSD", "1.5h"),
])
def test_no_backtest_suggestion_without_a_supported_divisor(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    symbol: str, wanted: str,
) -> None:
    monkeypatch.setattr(command, "house", fetch.house)
    source = fetch.house(symbol.split(":")[0])
    facts = source.describe()
    choices = ", ".join(source.size_label(size) for size in facts["sizes"])
    assert run(f"{symbol} {wanted} 2021-01-01 --json") == 2
    assert core.asked == []
    said = capsys.readouterr()
    assert not said.out
    assert said.err == (
        f"error: pineforge-fetch has no bars of {wanted} at {facts['title']}. It has {choices}.\n"
    )


@pytest.mark.parametrize("size", ["8h", "480", "00000000000000000480"])
def test_eight_hours_are_a_direct_download_at_binance(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    size: str,
) -> None:
    monkeypatch.setattr(command, "house", fetch.house)
    assert run(f"BINANCE:INKUSD.P {size} 2021-01-01") == 0
    assert core.asked[0]["size"] == "8h"
    assert not capsys.readouterr().err


@pytest.mark.parametrize("symbol", ["MISTUSDT.P", "MISTUSDT", "mistusdt.p"])
def test_archive_help_for_unknown_perpetuals_only(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], symbol: str,
) -> None:
    monkeypatch.setattr(command, "house", fetch.house)
    message = f"unknown market '{symbol}'. Similar names: FOGUSDT.P"
    core.error = CoreError("market", message, 2)
    assert run(f"BINANCE:{symbol} 1m 2021-01-01") == 2
    if symbol.upper().endswith(".P"):
        message += (
            ". Is it a perpetual that isn't traded any more? Those don't stand in Binance's list. "
            "How to load them: https://github.com/pineforge-4pass/pineforge-data/blob/main/"
            "docs/fetch.md#binance"
        )
    stop = "" if symbol.upper().endswith(".P") else "."
    assert capsys.readouterr().err == f"error: {message}{stop}\n"
    core.error = CoreError("market", f"{symbol}: missing LOT_SIZE", 2)
    assert run(f"BINANCE:{symbol} 1m 2021-01-01") == 2
    assert capsys.readouterr().err == f"error: {symbol}: missing LOT_SIZE.\n"


@pytest.mark.parametrize("names", [
    "10000RAINUSD.P, RAINUSD (spot), RAINUSDC.P", "RAINUSD (spot)", "10000RAINUSD.P",
])
def test_a_matching_name_is_more_useful_than_the_archive(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], names: str,
) -> None:
    monkeypatch.setattr(command, "house", fetch.house)
    message = f"unknown market 'RAINUSD.P'. Similar names: {names}"
    core.error = CoreError("market", message, 2)
    assert run("BINANCE:RAINUSD.P 1m 2021-01-01") == 2
    expected = names.replace("RAINUSD (spot)", "BINANCE:RAINUSD (spot)")
    assert capsys.readouterr().err == (
        f"error: unknown market 'RAINUSD.P'. Similar names: {expected}.\n"
    )


@pytest.mark.parametrize(("kind", "tv"), [("spot", "INKUSDT"), ("perpetual", "INKUSDT.P")])
def test_bybit_names_the_market_that_was_downloaded(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    kind: str, tv: str,
) -> None:
    monkeypatch.setattr(command, "house", fetch.house)
    core.result.update(market=dict(LISTING, id="INKUSDT", tv=tv, base="INK", kind=kind),
                       bars=48, last_ms=FIRST + 2 * DAY - 3_600_000)
    line = f"BYBIT:{tv} 1h 2021-01-01 2021-01-03 -o ink.csv"
    assert run(line) == 0
    assert capsys.readouterr().out.startswith(f"ink.csv: 48 bars of 1h, BYBIT:{tv} ({kind}), from ")
    assert run(line + " --json") == 0
    assert capsys.readouterr().out == json.dumps(core.result, separators=(",", ":")) + "\n"


def test_bybit_lists_the_validated_coin_even_when_the_name_omits_it(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(command, "house", fetch.house)
    source = fetch.house("BYBIT")
    rows = [
        dict(symbol=symbol, baseCoin="INK", quoteCoin=coin, settleCoin=coin, status="Trading",
             contractType="LinearPerpetual", priceFilter={"tickSize": "0.01"},
             lotSizeFilter={"qtyStep": "0.5"})
        for symbol, coin in [("INKPERP", "USDC"), ("INKUSDT", "USDT")]
    ]
    body = json.dumps({"retCode": 0, "retMsg": "OK",
                       "result": {"category": "linear", "list": rows}}).encode()
    page = source.read_markets(source.markets()[1], {}, body)
    monkeypatch.setattr(core, "markets", lambda source, query: page["items"])
    assert run("--markets BYBIT:INK") == 0
    assert capsys.readouterr().out == (
        "BYBIT:INKPERP.P  perpetual in USDC, price step 0.01, size step 0.5\n"
        "BYBIT:INKUSDT.P  perpetual in USDT, price step 0.01, size step 0.5\n"
    )


def test_okx_usd_quote_alone_does_not_establish_the_settlement_coin(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    listing = dict(LISTING, tv="INKUSD_UM.P", id="INK-USD_UM-SWAP", base="INK", quote="USD")
    monkeypatch.setattr(core, "markets", lambda source, query: [listing])
    assert run("--markets OKX:INK") == 0
    assert capsys.readouterr().out == (
        "OKX:INKUSD_UM.P  perpetual, price step 0.10, size step 0.001\n"
    )


def test_checksum_failure_names_the_actual_archive(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(command, "house", fetch.house)
    name = "MISTUSDT-1s-2021-01-01.zip"
    core.error = CoreError("format", f"SHA-256 mismatch for {name}")
    assert run("BINANCE:MISTUSDT 1s 2021-01-01") == 1
    assert capsys.readouterr().err == (
        f"error: {name} doesn't match the checksum that Binance publishes for it. "
        "Try again later.\n"
    )


@pytest.mark.parametrize("kind", ["hardlink", "symlink", "pipe", "directory", "separate"])
def test_market_destination_changes_while_prices_arrive(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str,
) -> None:
    prices, market = Path("btc.csv"), Path("btc.json")
    data = b"timestamp,open,high,low,close,volume\n1609459200000,3,5,2,4,7\n"

    def download(request: dict[str, Any], house: object, progress: Any) -> dict[str, object]:
        csv = Path(request["output"])
        csv.write_bytes(data)
        if kind == "hardlink":
            market.hardlink_to(csv)
        elif kind == "symlink":
            try:
                market.symlink_to("other.json")
            except OSError:
                pytest.skip("no symbolic links")
        elif kind == "pipe":
            if not hasattr(os, "mkfifo"):
                pytest.skip("no named pipes")
            os.mkfifo(market)
        elif kind == "directory":
            market.mkdir()
        return {**core.result, "file": str(csv), "bars": 1, "last_ms": FIRST,
                "sha256": hashlib.sha256(csv.read_bytes()).hexdigest()}

    monkeypatch.setattr(core, "fetch", download)
    status = run("BINANCE:BTCUSDT 1m 2021-01-01 -o btc.csv --market-file btc.json --overwrite")
    said = capsys.readouterr()
    assert prices.read_bytes() == data and hashlib.sha256(data).hexdigest() in said.out
    if kind == "separate":
        assert status == 0 and json.loads(market.read_bytes())["mintick"] == 0.1
        return
    assert status == 2 and "btc.csv is ready, but btc.json" in said.err
    assert "The steps stand above." in said.err and "Price step 0.10" in said.out
    if kind == "hardlink":
        assert market.samefile(prices) and "another name of the same file" in said.err
    elif kind == "symlink":
        assert market.is_symlink()
    elif kind == "pipe":
        assert market.is_fifo()
    else:
        assert market.is_dir()


@pytest.mark.parametrize("length", [250, 300])
def test_long_price_or_sidecar_name_has_a_named_error(
    core: Core, capsys: pytest.CaptureFixture[str], length: int,
) -> None:
    name = "n" * length
    core.error = CoreError("io", 'io: File name too long (os error 36) at path "hidden"')
    assert run(f"BINANCE:BTCUSDT 1m 2021-01-01 -o {name}") in (1, 2)
    words = capsys.readouterr().err
    assert name in words and "os error" not in words and "hidden" not in words
    assert "stays beside" not in words


@pytest.mark.skipif(os.name == "nt", reason="uses Unix permissions")
@pytest.mark.parametrize("mode", [0, 0o555])
def test_folder_without_rights(core: Core, capsys: pytest.CaptureFixture[str], mode: int) -> None:
    folder = Path("private")
    folder.mkdir()
    folder.chmod(mode)
    try:
        if os.access(folder, os.W_OK | os.X_OK):
            pytest.skip("this account bypasses permissions")
        assert run("BINANCE:BTCUSDT 1m 2021-01-01 -o private/data.csv") == 2
        assert "private/data.csv" in capsys.readouterr().err and not core.asked
    finally:
        folder.chmod(0o700)


@pytest.mark.parametrize("bars", [0, 1])
@pytest.mark.parametrize("encoding", ["cp1252", "utf-8"])
def test_redirected_report_and_market_names(
    core: Core, monkeypatch: pytest.MonkeyPatch, encoding: str, bars: int,
) -> None:
    name = "café中文"
    shown = name.encode(encoding, "backslashreplace").decode(encoding)
    core.result.update(bars=bars, market={**LISTING, "tv": name}, file=name)
    monkeypatch.setattr(core, "markets", lambda source, query: [core.result["market"]])
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding=encoding, errors="strict", write_through=True)
    monkeypatch.setattr(sys, "stdout", stream)
    line = f"BINANCE:{name} 1m 2021-01-01 -o {name}"
    assert run(line) == 0
    assert run("--markets BINANCE") == 0
    report = raw.getvalue().decode(encoding)
    assert report.startswith(shown + ":") and report.count("BINANCE:" + shown) == 2
    assert f"sha256 {core.result['sha256']}" in report
    assert run(line + " --json") == 0
    assert json.loads(raw.getvalue().decode(encoding).splitlines()[-1]) == core.result
    assert sys.stdout is stream and stream.errors == "strict" and stream.encoding == encoding


def test_the_line_that_people_know_from_our_script(
    core: Core, capsys: pytest.CaptureFixture[str],
) -> None:
    assert run("BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv") == 0
    assert core.asked == [{
        "market": "BINANCE:BTCUSDT.P", "size": "1m", "start_ms": FIRST, "end_ms": FIRST + 2 * DAY,
        "output": "btc.csv", "overwrite": False,
    }]
    said = capsys.readouterr()
    assert said.err == ""
    assert said.out == (
        "btc.csv: 2,880 bars of 1m, BINANCE:BTCUSDT.P (perpetual), from 2021-01-01 00:00 "
        "to 2021-01-02 23:59 (UTC, the last bar's beginning).\n"
        "Nothing is missing.\n"
        "Price step 0.10, size step 0.001. A backtest of this file has to know both (--syminfo); "
        "with --market-file NAME.json this command writes them down for it.\n"
        "Binance's terms say what you may do with these prices: https://example.org/terms\n"
        f"sha256 {'ab' * 32}\n"
    )


@pytest.mark.parametrize(("typed", "size"), [
    ("1", "1m"), ("240", "4h"), ("4H", "4h"), ("D", "1d"), ("1D", "1d"), ("W", "1w"),
])
def test_sizes_in_the_words_of_the_chart(core: Core, typed: str, size: str) -> None:
    assert run(f"binance:btcusdt.p {typed} 2021-01-04 2021-01-11") == 0
    assert core.asked[0]["size"] == size
    assert core.asked[0]["market"] == "BINANCE:btcusdt.p"


def test_without_a_name_and_without_an_end(core: Core) -> None:
    assert run("BINANCE:BTC/USDT.P 1d 2021-01-01") == 0
    assert core.asked[0]["end_ms"] is None
    assert core.asked[0]["output"] == "BINANCE-BTC-USDT.P-1d-2021-01-01.csv"


def test_days_inside_a_week_begin_with_the_next_whole_bar(
    core: Core, capsys: pytest.CaptureFixture[str],
) -> None:
    assert run("BINANCE:BTCUSDT.P W 2021-01-01 2021-01-11") == 0
    asked = core.asked[0]
    assert (asked["start_ms"], asked["end_ms"]) == (FIRST + 3 * DAY, FIRST + 10 * DAY)
    assert capsys.readouterr().err == (
        "note: bars of 1w begin on 2021-01-04 00:00 (UTC); the days before belong to a bar that "
        "began earlier\n"
    )


@pytest.mark.parametrize(("line", "words"), [
    ("BTCUSDT 1m 2021-01-01", "expected a market such as BINANCE:BTCUSDT.P"),
    ("BINANCE:BTCUSDT 7m 2021-01-01",
     "pineforge-fetch has no bars of 7m at Binance. It has 1m, 4h, 1d, 1w"),
    ("BINANCE:BTCUSDT 1M 2021-01-01",
     "pineforge-fetch has no bars of 1M at Binance. It has 1m, 4h, 1d, 1w"),
    ("BINANCE:BTCUSDT 1m 2021-01-03 2021-01-01",
     "the second day has to come after the first. That day itself is not in the file any more."),
    ("BINANCE:BTCUSDT 1m 2021-01-01 2021-01-01",
     "the second day has to come after the first. That day itself is not in the file any more."),
    ("BINANCE:BTCUSDT 1w 2021-01-01 2021-01-02", "no whole bar of 1w lies between these days"),
    ("BINANCE:BTCUSDT 1m", "a market, a size and a first day are needed"),
])
def test_used_wrongly_nothing_is_asked(
    core: Core, capsys: pytest.CaptureFixture[str], line: str, words: str,
) -> None:
    assert run(line) == 2
    assert words in capsys.readouterr().err
    assert core.asked == []


def test_whether_a_day_has_come_is_the_exchanges_clock_to_say(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(command, "_now", lambda: FIRST - DAY)  # This computer is days behind.
    core.steps = [{"next_ms": FIRST + DAY, "bars": 1440, "requests": 1}]
    assert run("BINANCE:BTCUSDT.P 1m 2021-01-01 -o btc.csv") == 0
    assert capsys.readouterr().err == "2021-01-02: 1,440 bars\n"
    assert run("BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv") == 0
    assert capsys.readouterr().err == "2021-01-02: 1,440 bars, 50 %\n"
    assert [asked["end_ms"] for asked in core.asked] == [None, FIRST + 2 * DAY]


@pytest.mark.parametrize("day", ["yesterday", "2021-13-01", "2021-01-01T08:00"])
def test_a_day_that_is_none(core: Core, capsys: pytest.CaptureFixture[str], day: str) -> None:
    with pytest.raises(SystemExit) as stop:
        run(f"BINANCE:BTCUSDT 1m {day}")
    assert stop.value.code == 2
    assert "2021-01-31" in capsys.readouterr().err
    assert core.asked == []


def test_a_house_that_we_do_not_have(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(command, "_compiled", Core)
    assert run("KRAKEN:BTCUSD 1m 2021-01-01") == 2
    assert capsys.readouterr().err == (
        "error: Unknown venue: KRAKEN. This version has BINANCE, BYBIT, COINBASE, OKX.\n"
    )


@pytest.mark.parametrize("end", [FIRST + 2 * DAY, None])
def test_saved_command_is_readable(core: Core, capsys: pytest.CaptureFixture[str],
                                   end: int | None) -> None:
    request = dict(market="BINANCE:ETHUSDT.P", size="15m", start_ms=FIRST, end_ms=end,
                   overwrite=False, output="btc.csv")
    owner = json.dumps({"request": request, "step": 900000})
    core.error = CoreError("lock", f"conflict: download started by {owner}", 2)
    assert run("BINANCE:BTCUSDT 1m 2021-01-01 -o btc.csv") == 2
    words = capsys.readouterr().err
    assert "BINANCE:ETHUSDT.P 15m, 2021-01-01 to " + ("2021-01-03" if end else "now") in words
    assert "Start that one again, or name another file." in words and "{" not in words


@pytest.mark.parametrize("kind", ["thin", "uncompared"])
def test_distinguish_thin_bars_from_unchecked_hours(
    core: Core, capsys: pytest.CaptureFixture[str], kind: str,
) -> None:
    unit = 60_000 if kind == "thin" else 3_600_000
    runs = [[FIRST, FIRST + unit, 2, kind], [FIRST + 5 * unit, FIRST + 5 * unit, 1, kind],
            [FIRST + DAY, FIRST + DAY, 1, kind]]
    core.result["doubtful"] = runs
    line = "BINANCE:BTCUSDT 1m 2021-01-01 2021-01-03"
    assert run(line) == 0
    said = capsys.readouterr().out
    assert ("Nothing is missing" in said) == (kind == "uncompared")
    if kind == "thin":
        for start, day, bars in (
            ("Trades", "2021-01-01", "3 bars there lie"),
            ("Even so, trades", "2021-01-02", "1 bar there lies"),
        ):
            assert (
                f"{start} can be missing on {day}: {bars} in an hour for which "
                "Binance's own hourly bar has more volume."
            ) in said
        core.result["mended"] = [[FIRST, FIRST, 1, "archive"]]
        assert run(line) == 0
        assert "Even so, trades can be missing on 2021-01-01" in capsys.readouterr().out
    else:
        assert "4 hours couldn't be compared with Binance's hours." in said
    assert run(line + " --json") == 0
    assert json.loads(capsys.readouterr().out)["doubtful"] == runs


@pytest.mark.parametrize("count", [1, 3])
def test_direct_comparison_counts_bars_not_hours(
    core: Core, capsys: pytest.CaptureFixture[str], count: int,
) -> None:
    core.result["uncompared_bars"] = count
    line = "BINANCE:BTCUSDT 4h 2021-01-01 2021-01-03"
    assert run(line) == 0
    said = capsys.readouterr().out
    unit = "bar" if count == 1 else "bars"
    assert f"{count} {unit} couldn't be compared" in said and "Nothing is missing." in said
    assert "archive" in said and "hours" not in said
    assert run(line + " --json") == 0
    assert json.loads(capsys.readouterr().out)["uncompared_bars"] == count


def test_comparisons_use_the_market_source_spelling(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(command, "house", lambda name: SimpleNamespace(
        describe=lambda: {**FACTS, "name": name, "title": "TradeX"}
    ))
    core.result.update(uncompared_bars=3, doubtful=[[FIRST, FIRST, 1, "uncompared"]])
    assert run("TRADEX:X 1m 2021-01-01") == 0
    report = capsys.readouterr().out
    assert "TradeX's API" in report and "TradeX's hours" in report
    assert "TradeX's terms" in report
    assert core.asked[0]["output"] == "TRADEX-X-1m-2021-01-01.csv"


@pytest.mark.parametrize(("left", "right"), [
    ("甲USDT 1m 2021-01-01 2021-01-02", "乙USDT 1m 2021-01-01 2021-01-02"),
    ("X 1m 2021-01-01T01:00Z 2021-01-01T02:00Z", "X 1m 2021-01-01T03:00Z 2021-01-01T04:00Z"),
    ("X 1m 2021-01-01T01:00:01Z 2021-01-01T02:00Z",
     "X 1m 2021-01-01T01:00:02Z 2021-01-01T02:00Z"),
])
def test_default_files_keep_both_downloads(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    left: str, right: str,
) -> None:
    def download(request: dict[str, Any], house: object, progress: Any) -> dict[str, object]:
        path = Path(request["output"])
        body = json.dumps(request, ensure_ascii=False).encode()
        path.write_bytes(body)
        return {**core.result, "file": str(path), "sha256": hashlib.sha256(body).hexdigest(),
                "first_ms": request["start_ms"], "last_ms": request["end_ms"] - 60_000}

    monkeypatch.setattr(core, "fetch", download)
    results = []
    for wish in (left, right, left):
        assert run(f"BINANCE:{wish} --overwrite --json") == 0
        results.append(json.loads(capsys.readouterr().out))
    a, b, again = results
    assert a == again and a["file"] != b["file"]
    for result, wish in ((a, left), (b, right)):
        path = Path(result["file"])
        assert wish.split()[0] in path.name
        assert hashlib.sha256(path.read_bytes()).hexdigest() == result["sha256"]
        assert json.loads(path.read_bytes())["start_ms"] == result["first_ms"]


@pytest.mark.parametrize("field", ["price_step", "size_step"])
@pytest.mark.parametrize("value", ["1" + "0" * 310, "0." + "0" * 330 + "1", "-1"])
def test_unusable_step_preserves_prices_and_old_market(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    field: str, value: str,
) -> None:
    data = b"timestamp,open,high,low,close,volume\n1609459200000,3,5,2,4,7\n"

    def download(request: dict[str, Any], house: object, progress: Any) -> dict[str, object]:
        Path(request["output"]).write_bytes(data)
        return {**core.result, field: value, "sha256": hashlib.sha256(data).hexdigest()}

    monkeypatch.setattr(core, "fetch", download)
    Path("steps.json").write_bytes(b"old")
    assert run("BINANCE:X 1m 2021-01-01 -o x.csv --market-file steps.json --overwrite") == 2
    said = capsys.readouterr()
    assert "x.csv is ready" in said.err and "step" in said.err
    assert Path("x.csv").read_bytes() == data and Path("steps.json").read_bytes() == b"old"
    assert hashlib.sha256(data).hexdigest() in said.out


def test_leading_gap_is_not_counted_as_missing(core: Core, capsys: pytest.CaptureFixture[str]):
    first = FIRST + 60_000
    core.result.update(first_ms=first, gaps=[
        {"a": FIRST, "b": first, "count": 1, "kind": "empty"},
    ])
    assert run("BINANCE:BTCUSDT 1m 2021-01-01") == 0
    said = capsys.readouterr().out
    assert "Binance's first bar in this span is of 2021-01-01 00:01 (UTC)." in said
    assert "asked twice" not in said and "missing" not in said


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_advice_depends_on_end_of_run(
    core: Core, capsys: pytest.CaptureFixture[str], offset: int,
) -> None:
    core.result.update(empty_runs=[[FIRST + 7 * DAY - 60_000 + offset + 1, 2]])
    assert run("BINANCE:BTCUSDT 1m 2021-01-01") == 0
    assert ("once more tomorrow" in capsys.readouterr().out) == (offset >= 0)


def test_what_is_missing_is_said_by_kind(core: Core, capsys: pytest.CaptureFixture[str]) -> None:
    hole = FIRST + 4 * 3_600_000
    core.result.update(
        bars=2800, missing_bars=80, first_ms=FIRST + 60 * 60_000, gaps=[
            {"a": FIRST, "b": FIRST + 60 * 60_000, "count": 60, "kind": "outside"},
            {"a": hole, "b": hole + 60_000, "count": 1, "kind": "empty"},
            {"a": hole + DAY, "b": hole + DAY + 19 * 60_000, "count": 19, "kind": "empty"},
        ],
        empty_bars=36, empty_runs=[[FIRST + DAY + 120_000, 36]],
        notes=["The exchange's own bars can hold later trades."],
    )
    assert run("BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv") == 0
    assert capsys.readouterr().out.splitlines()[1:-3] == [
        "The market began at Binance on 2021-01-01 01:00 (UTC); there is nothing before it. "
        "An earlier listing under the same name, if there was one, isn't in the file.",
        "20 bars are missing in 2 places. The exchange was asked twice and has none there:",
        "  2021-01-01 04:00, 1 bar",
        "  2021-01-02 04:00 to 04:18, 19 bars",
        "A market that trades all the time stands still here, by the exchange's own bars:",
        "  2021-01-02 00:02 to 00:37, 36 bars",
        "The exchange's own bars can hold later trades.",
    ]


def test_bars_that_differ_between_the_exchanges_two_sources_are_said_by_day(
    core: Core, capsys: pytest.CaptureFixture[str],
) -> None:
    core.result["mended"] = [
        [FIRST + 60_000, FIRST + 74 * 60_000, 74, "interface"],
        [FIRST + 75 * 60_000, FIRST + 75 * 60_000, 1, "archive"],
        [FIRST + 600 * 60_000, FIRST + 600 * 60_000, 1, "interface"],
        [FIRST + DAY, FIRST + DAY, 1, "interface"],
    ]
    assert run("BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv") == 0
    assert capsys.readouterr().out.splitlines()[1:-3] == [
        "Nothing is missing.",
        "On 2 days Binance's archive and its API differ. Of each bar the one with more volume "
        "is in the file:",
        "  2021-01-01: 75 bars from the API, 1 bar from the archive",
        "  2021-01-02: 1 bar from the API",
    ]


def test_a_long_list_of_such_days_is_cut(
    core: Core, capsys: pytest.CaptureFixture[str],
) -> None:
    core.result["mended"] = [[FIRST + n * DAY] * 2 + [1, "interface"] for n in range(11)]
    assert run("BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[2].startswith("On 11 days ")
    assert lines[13] == "  and 1 day more; --json lists them all"


def test_a_long_list_of_holes_is_cut_and_whole_with_json(
    core: Core, capsys: pytest.CaptureFixture[str],
) -> None:
    gaps = [
        {"a": FIRST + n * 600_000, "b": FIRST + n * 600_000 + 60_000, "count": 1, "kind": "empty"}
        for n in range(25)
    ]
    core.result.update(missing_bars=25, gaps=gaps)
    assert run("BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[1].startswith("25 bars are missing in 25 places.")
    assert lines[12] == "  and 15 places more; --json lists them all"
    assert run("BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv --json") == 0
    said = capsys.readouterr().out
    assert said.count("\n") == 1
    assert json.loads(said)["gaps"] == gaps


@pytest.mark.parametrize(("missing", "line"), [
    (1, "1 minute has no bar."), (576, "576 minutes have no bar."),
])
def test_quiet_market_reports_one_count(
    core: Core, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    missing: int, line: str,
) -> None:
    monkeypatch.setattr(command, "house", fetch.house)
    core.result.update(missing_bars=missing, bars=2880 - missing, gaps=[])
    assert run("COINBASE:BTCUSD 1m 2021-01-01 2021-01-03 -o btc.csv") == 0
    said = capsys.readouterr().out
    assert said.splitlines()[1] == line
    assert "Nothing is missing" not in said and "--json lists" not in said


def test_every_download_on_the_guide_can_be_typed() -> None:
    guide = (Path(__file__).parents[1] / "docs/fetch.md").read_text(encoding="utf-8").splitlines()
    typed = [command.build_parser().parse_args(s.split()[1:])
             for s in guide if s.startswith("pineforge-fetch ")]
    downloads = [args for args in typed if args.markets is None]
    files = [str(args.output) for args in downloads if args.market_file]
    assert len(files) == len(set(files)) == len(fetch.houses())
    for args in downloads:
        venue, _ = args.market.split(":")
        assert args.size in fetch.house(venue).describe()["sizes"]
        # Only the line for every day leaves the last day open.
        assert args.end is None if args.append else args.start < args.end
    assert {args.market.split(":")[0] for args in downloads} == set(fetch.houses())


@pytest.mark.parametrize("unit", ["base", "contracts"])
def test_fetch_guide_market_facts_reach_the_backtest(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], unit: str,
) -> None:
    """Play both printed commands with synthetic candles and the image's missing-fact warning."""
    guide = (Path(__file__).parents[1] / "docs/fetch.md").read_text(encoding="utf-8").splitlines()
    download, = [s for s in guide if s.startswith("pineforge-fetch BINANCE:")
                 and "--market-file" in s]
    strategy, = [s for s in guide if s.startswith("pineforge-backtest ")]
    monkeypatch.delenv("PINEFORGE_SERVER_URL", raising=False)
    monkeypatch.setattr(command, "house", fetch.house)

    def candles(request, source, progress):
        step = source.describe()["sizes"][request["size"]]
        times = range(request["start_ms"], request["end_ms"], step)
        path = Path(request["output"])
        with path.open("w", encoding="ascii") as stream:
            stream.write("timestamp,open,high,low,close,volume\n")
            for i, stamp in enumerate(times):
                price = 10 + i % 3
                stream.write(f"{stamp},{price},{price + 1},{price - 1},{price},2\n")
        return {
            **core.result, "file": str(path),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "bars": len(times), "first_ms": times[0], "last_ms": times[-1], "volume_unit": unit,
        }

    def image(self, pine, bars, *, instrument, syminfo, **kwargs):
        facts = backtest.market_record(instrument, syminfo)["syminfo"]
        warnings = []
        if "pointvalue" not in facts:
            warnings.append({
                "code": "symbol_facts_by_default", "args": {"facts": {"pointvalue": 1}},
            })
        return {"runtime": {}, "backtest": {"diagnostics": {"warnings": warnings}}}

    monkeypatch.setattr(core, "fetch", candles)
    monkeypatch.setattr(backtest.DockerBacktestRuntime, "run", image)
    assert command.main(download.split()[1:]) == 0
    Path("btc-bars.json").write_text(json.dumps({"path": "btc.csv"}))
    Path("strategy.pine").write_text('//@version=6\nstrategy("Steps")\n')
    assert backtest.main(strategy.split()[1:]) == 0
    data = json.loads(Path("report.json").read_text())["data"]
    assert data["bars"] == 8760
    assert data["syminfo"]["ticker"] == "BTCUSDT.P"
    screen = capsys.readouterr()
    if unit == "base":
        assert "symbol_facts_by_default" not in screen.err + screen.out
        assert data["syminfo"]["pointvalue"] == 1
    else:
        assert "pointvalue 1 (symbol_facts_by_default)" in screen.err
        assert "pointvalue" not in data["syminfo"]


def test_the_market_file_for_a_backtest(core: Core, capsys: pytest.CaptureFixture[str]) -> None:
    line = "BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv --market-file btc.json"
    assert run(line) == 0
    assert json.loads(Path("btc.json").read_text()) == {
        "ticker": "BTCUSDT.P", "type": "crypto", "timezone": "UTC", "session": "24x7",
        "currency": "USDT", "basecurrency": "BTC", "mintick": 0.1, "mincontract": 0.001,
        "pointvalue": 1,
    }
    assert "btc.json has the steps of this market for a backtest: --syminfo btc.json\n" in (
        capsys.readouterr().out
    )
    Path("btc.json").write_text("mine")
    assert run(line) == 2
    assert "btc.json is there already" in capsys.readouterr().err
    assert Path("btc.json").read_text() == "mine"
    assert len(core.asked) == 1
    assert run(line + " --overwrite") == 0
    assert json.loads(Path("btc.json").read_text())["mintick"] == 0.1


@pytest.mark.parametrize("start", ["2017-01-01", "2021-06-16", "2021-06-17"])
def test_quiet_minutes_before_the_first_bar(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], start: str,
) -> None:
    monkeypatch.setattr(command, "house", fetch.house)
    before = int(datetime.fromisoformat(start).replace(tzinfo=UTC).timestamp()) * 1000
    midnight = max(before, int(datetime(2021, 6, 16, tzinfo=UTC).timestamp()) * 1000)
    monkeypatch.setattr(command, "_now", lambda: midnight + 2 * DAY)
    outside = (midnight - before) // 60_000
    gaps = [{"a": before, "b": midnight, "count": outside, "kind": "outside"}] if outside else []
    core.result.update(
        first_ms=midnight + 973 * 60_000, last_ms=midnight + DAY - 60_000,
        bars=1440 - 974, missing_bars=outside + 974, gaps=gaps, stop_ms=midnight + DAY,
    )
    end = datetime.fromtimestamp((midnight + DAY) // 1000, UTC).date()
    line = f"COINBASE:DOTUSD 1m {start} {end} -o dot.csv"
    assert run(line) == 0
    report = capsys.readouterr().out.splitlines()[1:-3]
    assert run(line + " --json") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["missing_bars"] == outside + 974 and data["gaps"] == gaps
    if outside:
        assert report == [
            "The market began at Coinbase on 2021-06-16 16:13 (UTC); there is nothing before it.",
            "1 minute has no bar.",
        ]
    else:
        assert report == ["974 minutes have no bar."]


@pytest.mark.parametrize("venue", ["Bybit", "OKX"])
def test_opening_at_the_first_bar_and_end_of_trading(core: Core, venue: str) -> None:
    facts = fetch.house(venue.upper()).describe()
    opened = FIRST + 570 * 60_000
    end = FIRST + DAY
    core.result.update(first_ms=opened, stop_ms=end, gaps=[
        {"a": FIRST, "b": opened, "count": 570, "kind": "outside"},
        {"a": end, "b": end + 60_000, "count": 1, "kind": "outside"},
    ])
    assert command._report(core.result, facts, "1m") == [
        f"The market began at {venue} on 2021-01-01 09:30 (UTC); there is nothing before it.",
        f"1 bar lies after {venue}'s last bar of this market: 2021-01-02 00:00.",
    ]


@pytest.mark.parametrize(("first", "opening", "missing"), [
    (None, "00:00", 288), (FIRST + DAY + 600_000, "00:10", 290),
])
def test_opening_with_no_bar_or_no_later_quiet_intervals(
    core: Core, first: int | None, opening: str, missing: int,
) -> None:
    core.result.update(first_ms=first, missing_bars=missing, gaps=[
        {"a": FIRST, "b": FIRST + DAY, "count": 288, "kind": "outside"},
    ])
    assert command._report(core.result, fetch.house("COINBASE").describe(), "5m") == [
        f"The market began at Coinbase on 2021-01-02 {opening} (UTC); there is nothing before it.",
    ]


@pytest.mark.parametrize("extra", ["", " --json"])
def test_forgotten_market_file_uses_only_the_catalogue(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], extra: str,
) -> None:
    prices = Path("ink.csv")
    saved = b"timestamp,open,high,low,close,volume\n1609459200000,3,5,2,4,7\n"
    prices.write_bytes(saved)
    queries: list[tuple[str, str]] = []

    def markets(source: Any, query: str) -> list[dict[str, Any]]:
        queries.append((source.describe()["name"], query))
        spot = dict(id="INKUSD", tv="INKUSD", kind="spot", base="INK", quote="USD",
                    price_step="0.025", size_step="0.5", volume_unit="base")
        return [dict(spot, tv="INKUSD.P", kind="perpetual", size_step="1"), spot]

    monkeypatch.setattr(core, "markets", markets)
    line = "BINANCE:inkusd 1m 2021-01-01 -o ink.csv --market-file ink.json"
    assert run(line + extra) == 2
    assert queries == [("BINANCE", "inkusd")] and not core.asked
    assert prices.read_bytes() == saved
    assert json.loads(Path("ink.json").read_bytes()) == {
        "ticker": "INKUSD", "type": "crypto", "timezone": "UTC", "session": "24x7",
        "currency": "USD", "basecurrency": "INK", "mintick": 0.025, "mincontract": 0.5,
        "pointvalue": 1,
    }
    said = capsys.readouterr()
    assert said.out == ""
    assert said.err == (
        "note: ink.csv is there already and stays as it is. ink.json was written. "
        "For new prices name another file, or add --overwrite.\n"
    )


@pytest.mark.parametrize("case", [
    "partial", "duplicate", "ambiguous_id", "region", "fault", "kind", "base", "volume_unit",
    "price_step", "size_step", "bad_step", "sizes", "arrived", "source_changed", "error",
    "source_edited", "journal_arrived",
])
def test_no_forgotten_file_on_an_uncertain_match_or_a_race(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str,
) -> None:
    prices, market = Path("mist.csv"), Path("mist.json")
    prices.write_bytes(b"mine")
    listing = dict(id="MIST-USD", tv="MISTUSD", base="MIST", quote="USD", kind="spot",
                   volume_unit="base", price_step="0.01", size_step="1")

    def markets(source: Any, query: str) -> list[dict[str, Any]]:
        if case == "partial":
            return [dict(listing, tv="XMISTUSD", id="XMIST-USD")]
        if case == "duplicate":
            return [listing, dict(listing, tv="mistusd")]
        if case == "ambiguous_id":
            return [listing, dict(listing, tv="MISTUSD.P", kind="perpetual")]
        if case == "region":
            return [dict(listing, region="Catalogue incomplete")]
        if case == "fault":
            return [dict(listing, fault="Bad listing")]
        if case == "kind":
            return [dict(listing, kind="perpetual")]
        if case == "bad_step":
            return [dict(listing, price_step="nan")]
        if case == "sizes":
            return [dict(listing, sizes=None)]
        if case == "arrived":
            market.write_text("someone else's")
        elif case == "journal_arrived":
            Path("mist.csv.fetching.json").write_text("checkpoint")
        elif case == "source_edited":
            prices.write_bytes(b"new")
        elif case == "source_changed":
            prices.rename("original.csv")
            prices.write_bytes(b"new")
        elif case == "error":
            raise CoreError("market", "Missing market", 2)
        else:
            del listing[case]
        return [listing]

    monkeypatch.setattr(core, "markets", markets)
    query = "MIST-USD" if case in ("ambiguous_id", "region") else "MISTUSD"
    assert run(f"BINANCE:{query} 1m 2021-01-01 -o mist.csv --market-file mist.json --json") == 2
    said = capsys.readouterr()
    assert not core.asked and said.out == "" and said.err.startswith("error: ")
    assert "was written" not in said.err
    changed = case in ("source_edited", "source_changed")
    assert prices.read_bytes() == (b"new" if changed else b"mine")
    if case == "arrived":
        assert market.read_text() == "someone else's"
    else:
        assert not market.exists()


def test_forgotten_market_file_accepts_exact_native_ids(
    core: Core, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(command, "house", fetch.house)
    source = fetch.house("COINBASE")
    body = json.dumps([dict(id="HAZE-USD", base_currency="HAZE", quote_currency="USD",
                            quote_increment="0.02", base_increment="0.003")]).encode()
    rows = source.read_markets(source.markets()[0], {}, body)["items"]
    monkeypatch.setattr(core, "markets", lambda source, query: rows)
    Path("h.csv").write_bytes(b"saved")
    assert run("COINBASE:HAZE-USD 1m 2021-01-01 -o h.csv --market-file h.json") == 2
    assert not core.asked
    saved = json.loads(Path("h.json").read_bytes())
    assert (saved["ticker"], saved["mintick"], saved["mincontract"]) == ("HAZEUSD", 0.02, 0.003)


def test_failed_forgotten_market_write_names_the_file(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    listing = dict(LISTING, volume_unit="base")
    monkeypatch.setattr(core, "markets", lambda source, query: [listing])
    prices = Path("saved.csv")
    prices.write_bytes(b"saved")
    real_open = Path.open

    def opened(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if mode == "x":
            raise OSError(28, "No space left on device")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", opened)
    assert run("BINANCE:BTCUSDT.P 1m 2021-01-01 -o saved.csv --market-file lost.json") == 2
    said = capsys.readouterr()
    assert not core.asked and not said.out and not Path("lost.json").exists()
    assert said.err == "error: lost.json can't be written: No space left on device.\n"
    assert prices.read_bytes() == b"saved"


@pytest.mark.parametrize("case", ["overwrite", "journal", "new"])
def test_forgotten_file_never_intercepts_a_download_or_final_recovery(
    core: Core, case: str,
) -> None:
    if case != "new":
        Path("ink.csv").write_bytes(b"saved")
    if case == "journal":
        Path("ink.csv.fetching.json").write_bytes(b"checkpoint")
    extra = " --overwrite" if case == "overwrite" else ""
    assert run("BINANCE:BTCUSDT.P 1m 2021-01-01 -o ink.csv --market-file ink.json" + extra) == 0
    assert len(core.asked) == 1 and core.query is None
    assert json.loads(Path("ink.json").read_bytes())["ticker"] == "BTCUSDT.P"


@pytest.mark.parametrize("other", [
    "ink.csv", "INK.CSV", "ink.csv.fetching", "ink.csv.fetching.json", "ink.csv.fetching.lock",
    "linked.json", "hard.json", "existing.json",
])
def test_forgotten_file_refuses_protected_names_before_lookup(core: Core, other: str) -> None:
    Path("ink.csv").write_bytes(b"saved")
    if other == "linked.json":
        try:
            Path(other).symlink_to("absent.json")
        except OSError:
            pytest.skip("no symbolic links")
    elif other == "hard.json":
        Path(other).hardlink_to("ink.csv")
    elif other == "existing.json":
        Path(other).write_bytes(b"older")
    assert run(f"BINANCE:INKUSD 1m 2021-01-01 -o ink.csv --market-file {other}") == 2
    assert not core.asked and core.query is None
    assert Path("ink.csv").read_bytes() == b"saved" and not Path("absent.json").exists()
    if other == "existing.json":
        assert Path(other).read_bytes() == b"older"


@pytest.mark.parametrize("name", [
    "btc.csv", "./btc.csv", "sub/../btc.csv", "same/btc.csv", "BTC.CSV", "linked.csv",
    "btc.csv.fetching", "sub/../btc.csv.fetching.json", "btc.csv.fetching.lock",
    ".btc.csv.fetching.json.new",
])
@pytest.mark.parametrize("before", [None, "timestamp,mine"])
def test_the_market_file_never_takes_the_place_of_the_prices(
    core: Core, name: str, before: str | None, capsys: pytest.CaptureFixture[str],
) -> None:
    """However the one name is spelled: through folders, links or other capital letters."""
    Path("sub").mkdir()
    if before is not None:
        Path("btc.csv").write_text(before)
    try:
        Path("same").symlink_to(".", target_is_directory=True)
        if name == "linked.csv":
            Path("linked.csv").symlink_to("btc.csv")
    except OSError:
        pytest.skip("this system makes no links")
    there = sorted(Path().iterdir())
    line = "BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv --overwrite --market-file "
    assert run(line + name) == 2
    assert core.asked == []
    if name == "linked.csv" and before is None:
        assert "linked.csv isn't an ordinary file" in capsys.readouterr().err
        assert Path(name).is_symlink()
    else:
        assert capsys.readouterr().err == (
            "error: the price file and the market file need two names.\n"
        )
    assert sorted(Path().iterdir()) == there
    assert before is None or Path("btc.csv").read_text() == before


@pytest.mark.parametrize("name", ["btc.json", "sub/btc.csv", "btc.csv.json"])
def test_a_market_file_with_a_name_of_its_own(core: Core, name: str) -> None:
    Path("sub").mkdir()
    line = "BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv --market-file "
    assert run(line + name) == 0
    assert json.loads(Path(name).read_text())["mintick"] == 0.1


def test_a_market_file_that_has_come_meanwhile_stays(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def fetch(_request: object, _house: object, _progress: object) -> dict[str, object]:
        Path("btc.json").write_text("mine")
        return core.result

    monkeypatch.setattr(core, "fetch", fetch)
    line = "BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv --market-file btc.json"
    assert run(line) == 2
    said = capsys.readouterr()
    assert Path("btc.json").read_text() == "mine"
    assert said.out.startswith("btc.csv: 2,880 bars of 1m")
    assert "Price step 0.10, size step 0.001." in said.out
    assert said.err == (
        "error: btc.csv is ready, but btc.json can't be written: File exists. The steps stand "
        "above.\n"
    )


def test_a_market_file_is_not_written_through_a_link(core: Core) -> None:
    Path("other.json").write_text("mine")
    try:
        Path("btc.json").symlink_to("other.json")
    except OSError:
        pytest.skip("this system makes no links")
    line = "BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv --market-file btc.json"
    assert run(line + " --overwrite") == 2
    assert Path("other.json").read_text() == "mine"
    assert Path("btc.json").is_symlink() and not core.asked
    assert sorted(path.name for path in Path().iterdir()) == ["btc.json", "other.json"]


def test_a_market_file_that_cannot_be_put_in_its_place_leaves_nothing_behind(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def replace(_part: object, _path: object) -> None:
        raise PermissionError(13, "Permission denied")

    Path("btc.json").write_text("mine")
    monkeypatch.setattr("os.replace", replace)
    line = "BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv --market-file btc.json"
    assert run(line + " --overwrite") == 2
    assert "btc.json can't be written: Permission denied" in capsys.readouterr().err
    assert Path("btc.json").read_text() == "mine"
    assert [path.name for path in Path().iterdir()] == ["btc.json"]


def test_contracts_are_no_size_step_in_coins(core: Core) -> None:
    core.result.update(volume_unit="contracts")
    assert run("BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 --market-file btc.json") == 0
    assert "mincontract" not in json.loads(Path("btc.json").read_text())


@pytest.mark.parametrize(("error", "code", "words"), [
    (CoreError("exists", "exists: btc.csv already exists", 2), 2,
     "btc.csv is there already. Name another file, or add --overwrite."),
    (CoreError("lock", "lock: another download is writing this file", 2), 2,
     "another download is writing this file"),
    (CoreError("lock", 'conflict: download started by {"request":{"market":"BINANCE:X"}}', 2), 2,
     "another command has begun btc.csv: "),
    (CoreError("market", "unknown market 'BTCUSD'. Similar names: BTCUSDT", 2), 2,
     "unknown market 'BTCUSD'. Similar names: BTCUSDT"),
    (CoreError("option", "2021-01-03 00:00 (UTC) hasn't come yet. Leave the second day out for "
               "everything up to now", 2), 2,
     "error: 2021-01-03 00:00 (UTC) hasn't come yet. Leave the second day out for everything up "
     "to now.\n"),
    (CoreError("retry", "No answer from the exchange"), 1,
     "No answer from the exchange. What has come stays beside btc.csv. Start the same command "
     "again, and it goes on there."),
    # Windows, and the sentence says itself how to go on: once is enough.
    (CoreError("io", "io: btc.csv is open in another program or write-protected. Close that "
               "program or take the protection off, then start the same command again. No bar is "
               "lost"), 1,
     "error: btc.csv is open in another program or write-protected. Close that program or take "
     "the protection off, then start the same command again. No bar is lost.\n"),
])
def test_what_went_wrong_has_a_sentence(
    core: Core, capsys: pytest.CaptureFixture[str], error: BaseException, code: int, words: str,
) -> None:
    core.error = error
    Path("btc.csv.fetching").write_bytes(b"timestamp,open,high,low,close,volume\n")
    Path("btc.csv.fetching.json").write_text('{"fetch_v1":{"len":37}}')
    assert run("BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv") == code
    said = capsys.readouterr()
    assert said.out == ""
    assert words in said.err


@pytest.mark.parametrize(("error", "words"), [
    (CoreError("network", "No answer from the exchange"), "error: No answer from the exchange.\n"),
    (CoreError("io", "io: File name too long (os error 36)"),
     "error: btc.csv can't be written: File name too long.\n"),
    (CoreError("io", 'io: Permission denied (os error 13) at path "folder/.tmp"'),
     "error: btc.csv can't be written: Permission denied.\n"),
])
def test_nothing_is_promised_where_nothing_has_come(
    core: Core, capsys: pytest.CaptureFixture[str], error: BaseException, words: str,
) -> None:
    core.error = error
    assert run("BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv") == 1
    assert capsys.readouterr().err == words


def test_error_before_arguments_are_known(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def unavailable() -> None:
        raise OSError("Cannot read command options")

    monkeypatch.setattr(command, "build_parser", unavailable)
    assert command.main([]) == 2
    assert capsys.readouterr() == ("", "error: Cannot read command options.\n")


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal status")
@pytest.mark.parametrize("case", ["fresh", "partial", "markets", "loading"])
def test_ctrl_c_stops_the_shell_loop_after_one_line(tmp_path: Path, case: str) -> None:
    line = "BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv"
    expected = "stopped."
    if case == "partial":
        (tmp_path / "btc.csv.fetching").write_bytes(b"timestamp,open,high,low,close,volume\n")
        (tmp_path / "btc.csv.fetching.json").write_text('{"fetch_v1":{"len":37}}')
        expected += (
            " What has come stays beside btc.csv. Start the same command again, and it goes on "
            "there."
        )
    if case == "markets":
        line = "--markets BINANCE:btc"
    child = """
import signal
import sys
from types import SimpleNamespace
from pineforge_data.cli import fetch

def interrupt(*args):
    signal.raise_signal(signal.SIGINT)

signal.signal(signal.SIGINT, signal.default_int_handler)
if sys.argv.pop(1) == "loading":
    fetch._compiled = interrupt
else:
    fetch._compiled = lambda: SimpleNamespace(
        fetch=interrupt, markets=interrupt, FetchError=fetch.FetchError
    )
raise SystemExit(fetch.main())
"""
    ran = subprocess.run(
        [sys.executable, "-c", child, case, *line.split()], cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        capture_output=True, text=True, timeout=15,
    )
    assert ran.stdout == "" and ran.stderr == expected + "\n"
    assert ran.returncode == -signal.SIGINT


@pytest.mark.parametrize("names", ["-o data/btc.csv", "-o btc.csv --market-file data/btc.json"])
def test_a_folder_that_is_not_there_is_named_before_anything_is_asked(
    core: Core, capsys: pytest.CaptureFixture[str], names: str,
) -> None:
    assert run(f"BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 {names}") == 2
    assert core.asked == []
    assert capsys.readouterr().err == "error: there is no folder 'data'.\n"


@pytest.mark.parametrize("name", ["btc.csv", "btc.json"])
@pytest.mark.parametrize("kind", ["pipe", "folder"])
@pytest.mark.parametrize("more", ["", " --overwrite"])
def test_what_is_no_file_is_never_replaced(
    core: Core, capsys: pytest.CaptureFixture[str], name: str, kind: str, more: str,
) -> None:
    if kind == "folder":
        Path(name).mkdir()
    elif hasattr(os, "mkfifo"):
        os.mkfifo(name)
    else:
        pytest.skip("this system has no named pipes")
    before = Path(name).stat().st_mode
    line = "BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv --market-file btc.json"
    assert run(line + more) == 2
    assert core.asked == []
    said = f"error: {name} isn't an ordinary file. Name another one.\n"
    assert capsys.readouterr().err == said
    assert Path(name).stat().st_mode == before
    assert [path.name for path in Path().iterdir()] == [name]


@pytest.mark.parametrize("fails", ["write", "close"])
@pytest.mark.parametrize("more", ["", " --overwrite"])
def test_a_full_disk_leaves_no_half_market_file(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    fails: str, more: str,
) -> None:
    class Full:
        def __init__(self, file: Any) -> None:
            self.file = file

        def write(self, text: str) -> None:
            self.file.write(text[:5])
            if fails == "write":
                raise OSError(28, "No space left on device")

        def __enter__(self) -> Full:
            return self

        def __exit__(self, *_: object) -> None:
            self.file.close()
            if fails == "close":
                raise OSError(28, "No space left on device")

    def opened(path: Path, mode: str = "r", *words: Any, **named: Any) -> Any:
        file = real(path, mode, *words, **named)
        return Full(file) if mode == "x" else file

    if more:
        Path("btc.json").write_text("mine")
    real = Path.open
    monkeypatch.setattr(Path, "open", opened)
    line = "BINANCE:BTCUSDT.P 1m 2021-01-01 2021-01-03 -o btc.csv --market-file btc.json"
    assert run(line + more) == 2
    assert capsys.readouterr().err == (
        "error: btc.csv is ready, but btc.json can't be written: No space left on device. "
        "The steps stand above.\n"
    )
    assert [path.name for path in Path().iterdir()] == (["btc.json"] if more else [])
    assert not more or Path("btc.json").read_text() == "mine"


def test_a_system_without_the_compiled_part(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def missing() -> object:
        raise ImportError("the compiled part is there for five systems")

    monkeypatch.setattr(command, "_compiled", missing)
    assert run("BINANCE:BTCUSDT.P 1m 2021-01-01") == 2
    assert "the compiled part is there for five systems" in capsys.readouterr().err


def test_a_line_for_each_month_and_how_long_it_still_takes(
    core: Core, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter([0.0, 10.0, 20.0, 30.0, 40.0])
    monkeypatch.setattr(command, "monotonic", lambda: next(clock))
    core.steps = [
        {"next_ms": FIRST + day * DAY, "bars": day * 1440, "requests": day}
        for day in (1, 2, 5, 10)
    ]
    assert run("BINANCE:BTCUSDT.P 1m 2020-12-30 2021-01-11 -o btc.csv") == 0
    said = capsys.readouterr().err.splitlines()
    assert said[0] == "2021-01-02: 1,440 bars, 25 %"
    assert all("bars" in line for line in said) and len(said) <= 4


def test_the_time_that_is_left_counts_what_this_run_has_loaded(
    core: Core, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A download that goes on at half the way has not loaded that half in its first seconds."""
    clock = iter([0.0, 1.0, 61.0, 121.0])
    monkeypatch.setattr(command, "monotonic", lambda: next(clock))
    core.steps = [
        {"next_ms": FIRST + day * DAY, "bars": day * 1440, "requests": day}
        for day in (50, 55, 60)
    ]
    assert run("BINANCE:BTCUSDT.P 1m 2021-01-01 2021-04-11 -o btc.csv") == 0
    assert capsys.readouterr().err.splitlines() == [
        "2021-02-20: 72,000 bars, 50 %",
        "2021-02-25: 79,200 bars, 55 %, about 9 minutes left",
        "2021-03-02: 86,400 bars, 60 %, about 8 minutes left",
    ]


def test_countdown_stops_when_the_display_rounds_to_99_percent(
    core: Core, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter([0.0, 1.0, 21.0, 41.0, 61.0])
    monkeypatch.setattr(command, "monotonic", lambda: next(clock))
    core.steps = [
        {"next_ms": FIRST + bars * 60_000, "bars": bars}
        for bars in (1440, 141696, 141984, 144000)
    ]
    assert run("BINANCE:BTCUSDT.P 1m 2021-01-01 2021-04-11") == 0
    assert capsys.readouterr().err.splitlines() == [
        "2021-01-02: 1,440 bars, 1 %",
        "2021-04-09: 141,696 bars, 98 %, a minute left",
        "2021-04-09: 141,984 bars, 99 %",
        "2021-04-11: 144,000 bars, 100 %",
    ]


def test_names_that_fit(core: Core, capsys: pytest.CaptureFixture[str]) -> None:
    assert run("--markets BINANCE:btc") == 0
    assert core.query == "btc"
    assert capsys.readouterr().out == (
        "BINANCE:BTCUSDT.P  perpetual in USDT, price step 0.10, size step 0.001\n"
        "BINANCE:BTCUSDT  spot, price step 0.10, size step 0.00001\n"
    )
    assert run("--markets BINANCE") == 0
    assert core.query == ""


def test_empty_search_uses_the_exchange_title(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(core, "markets", lambda source, query: [])
    assert run("--markets BINANCE:mist") == 1
    assert capsys.readouterr().err == "Binance has no market with mist in its name\n"


def test_a_market_that_cannot_be_read_is_named_in_the_list(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    broken = {"id": "BTCUSDT", "tv": "BTCUSDT", "fault": "Missing Binance LOT_SIZE."}
    monkeypatch.setattr(core, "markets", lambda _house, _query: [broken, LISTING])
    assert run("--markets BINANCE:btc") == 0
    assert capsys.readouterr().out == (
        "BINANCE:BTCUSDT  can't be downloaded: Missing Binance LOT_SIZE\n"
        "BINANCE:BTCUSDT.P  perpetual in USDT, price step 0.10, size step 0.001\n"
    )


@pytest.mark.parametrize("line", ["--markets COINBASE", "COINBASE:BTCUSD 1m 2021-01-01"])
def test_empty_product_list_keeps_the_reason_without_the_exception_name(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], line: str,
) -> None:
    source = fetch.house("COINBASE")
    monkeypatch.setattr(command, "house", lambda name: source)
    with pytest.raises(fetch.FetchError) as caught:
        source.read_markets(source.markets()[0], {}, b"[]")
    error = CoreError(caught.value.code, f"FetchError: {caught.value}")

    def refuse(_house: object, _query: str) -> list[dict[str, object]]:
        raise error

    monkeypatch.setattr(core, "markets", refuse)
    core.error = error
    assert run(line) == 1
    assert capsys.readouterr().err == (
        "error: Coinbase sent an answer that this command can't read "
        "(expected a nonempty product list).\n"
    )


@pytest.mark.parametrize(("error", "code", "words"), [
    (CoreError("form", "The server said FetchError: no products."), 1,
     "error: The server said FetchError: no products.\n"),
    (CoreError("retry", "No answer from the exchange."), 1,
     "error: No answer from the exchange.\n"),
    (CoreError("format", "Does this network want you to sign in first?"), 1,
     "error: Does this network want you to sign in first?\n"),
    (CoreError("region", "BINANCE isn't open to your country", 2), 2,
     "error: BINANCE isn't open to your country.\n"),
])
def test_a_list_that_does_not_come_has_a_sentence(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    error: BaseException, code: int, words: str,
) -> None:
    def refuse(_house: object, _query: str) -> list[dict[str, object]]:
        raise error

    monkeypatch.setattr(core, "markets", refuse)
    assert run("--markets BINANCE:btc") == code
    assert capsys.readouterr().err == words


def test_the_command_is_installed_with_the_package() -> None:
    text = (Path(__file__).parents[1] / "pyproject.toml").read_text()
    assert 'pineforge-fetch = "pineforge_data.cli._start:fetch"' in text


def test_the_exchanges_are_those_whose_module_is_in_the_package() -> None:
    assert fetch.houses() == ["BINANCE", "BYBIT", "COINBASE", "OKX"]
    assert fetch.house("BINANCE").describe()["title"] == "Binance"
    for name in fetch.houses():
        assert fetch.house(name.lower()).describe()["name"] == name
    with pytest.raises(fetch.FetchError, match="Unknown venue: _house"):
        fetch.house("_house")


def test_help_and_guide_describe_the_installed_exchanges() -> None:
    root = Path(__file__).parents[1]
    guide = (root / "docs/fetch.md").read_text(encoding="utf-8")
    readme = (root / "README.md").read_text(encoding="utf-8")
    help_text = " ".join(command.build_parser().format_help().split())
    for name in fetch.houses():
        facts = fetch.house(name).describe()
        title = facts["title"]
        assert title in readme.split("## Download years of candles\n")[1].split("\n## ")[0]
        assert name in help_text and title in help_text
        section = guide.split(f"## {title}\n")[1].split("\n## ")[0]
        assert facts["terms"] in section
        sizes = section.split("**Sizes:**")[1].split("\n- ")[0]
        assert set(sizes.split("`")[1::2]) == set(facts["sizes"])


@pytest.mark.parametrize(("venue", "title", "first_size"), [
    ("BYBIT", "Bybit", "1m"), ("COINBASE", "Coinbase", "1m"), ("OKX", "OKX", "1s"),
])
def test_exchange_keeps_its_own_sizes_and_market_errors(
    core: Core, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    venue: str, title: str, first_size: str,
) -> None:
    monkeypatch.setattr(command, "house", fetch.house)
    symbol = "MISTUSDT.P"
    assert run(f"{venue}:{symbol} 7m 2021-01-01") == 2
    assert core.asked == []
    assert capsys.readouterr().err.startswith(
        f"error: pineforge-fetch has no bars of 7m at {title}. It has {first_size}, "
    )
    message = f"unknown market '{symbol}'. Similar names: FOGUSDT.P"
    core.error = CoreError("market", message, 2)
    assert run(f"{venue}:{symbol} 1m 2021-01-01") == 2
    assert capsys.readouterr().err == f"error: {message}.\n"
    assert core.asked[0]["market"] == f"{venue}:{symbol}"
