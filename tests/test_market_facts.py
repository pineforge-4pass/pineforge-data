"""A run is told what the source knows of a market, and what a person says; the rest is said."""

from __future__ import annotations

import asyncio
import io
import json
import warnings
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from pineforge_data import (
    AssetClass,
    Bar,
    BarRequest,
    CcxtProvider,
    Instrument,
    MarketListing,
    MarketNotFoundError,
)
from pineforge_data.backtest import BacktestOptions
from pineforge_data.cli.backtest import main
from pineforge_data.coverage import bar_coverage
from pineforge_data.market_facts import read_json_file, run_warnings
from pineforge_data.release_contract import write_release_inputs
from pineforge_data.server_client import BacktestServerError, FastApiBacktestClient

HOUR = 3_600_000
SWAP = {"type": "swap", "contract": True, "linear": True, "inverse": False, "settle": "USDT"}


class House:
    """An exchange with one market. ``mode`` says how its list writes the steps."""

    id = "house"

    def __init__(self, mode: int | None, precision: object, **more: object) -> None:
        self.has: Mapping[str, object] = {"fetchOHLCV": True}
        if mode is not None:
            self.precisionMode = mode
        self.market = {
            "id": "PEPEUSDT", "symbol": "PEPE/USDT", "base": "PEPE", "quote": "USDT",
            "type": "spot", "contract": False, "precision": precision, **more,
        }

    async def load_markets(self, *_: object) -> Mapping[str, Mapping[str, object]]:
        return {"PEPE/USDT": self.market, "DOGE/USDT": {**self.market, "symbol": "DOGE/USDT"}}

    async def close(self) -> None:
        pass


def market(mode: int | None, precision: object, **more: object) -> Instrument:
    house = CcxtProvider("house", exchange=House(mode, precision, **more))  # type: ignore[arg-type]
    return asyncio.run(house.resolve_market("PEPE/USDT")).instrument


def told(instrument: Instrument, tmp_path: Path, said: object = None) -> dict[str, object]:
    bar = Bar(instrument, 1_000, 10, 12, 9, 11, 5, "fixture")
    write_release_inputs(tmp_path, "strategy('x')", [bar], instrument, cast(dict, said))
    return cast(dict[str, object], json.loads((tmp_path / "syminfo.json").read_text()))


# ---- What the exchange's own list says ----


@pytest.mark.parametrize(("mode", "precision", "price", "size"), [
    (4, {"price": 1e-8, "amount": 1.0}, 1e-8, 1.0),
    (4, {"price": 0.1, "amount": 1e-5}, 0.1, 1e-5),
    (4, {"price": 0.05, "amount": None}, 0.05, None),
    (2, {"price": 5, "amount": 0}, 0.00001, 1.0),
    (2, {"price": -1, "amount": 8}, 10.0, 1e-8),
    (3, {"price": 5, "amount": 8}, None, None),  # digits that count: the step moves with the price
    (None, {"price": 2, "amount": 2}, None, None),
    (4, {"price": 0, "amount": -1}, None, None),
    (4, {"price": "0.01", "amount": True}, None, None),
    (4, None, None, None),
])
def test_the_steps_are_those_of_the_exchange(
    mode: int | None, precision: object, price: float | None, size: float | None,
) -> None:
    instrument = market(mode, precision)
    assert (instrument.price_step, instrument.size_step) == (price, size)


@pytest.mark.parametrize(("contract", "size"), [
    ({**SWAP, "contractSize": 0.01}, 0.0001),
    ({**SWAP, "contractSize": 10_000_000.0}, 100_000.0),
    ({**SWAP, "contractSize": None}, None),
    ({**SWAP, "contractSize": 100, "linear": False, "inverse": True}, None),
])
def test_a_contracts_size_is_counted_in_coins(
    contract: dict[str, object], size: float | None,
) -> None:
    instrument = market(4, {"price": 0.1, "amount": 0.01}, **contract)
    assert (instrument.price_step, instrument.size_step) == (0.1, size)


def test_the_run_is_told_what_the_exchange_says(tmp_path: Path) -> None:
    instrument = market(4, {"price": 1e-8, "amount": 1.0})
    assert told(instrument, tmp_path) == {"syminfo": {
        "ticker": "PEPE/USDT", "timezone": "UTC", "session": "24x7", "type": "crypto",
        "currency": "USDT", "basecurrency": "PEPE", "pointvalue": 1, "mintick": 1e-8,
        "mincontract": 1.0,
    }}


def test_an_inverse_contract_is_told_without_a_size_or_a_points_value(tmp_path: Path) -> None:
    inverse = {**SWAP, "contractSize": 100, "linear": False, "inverse": True, "quote": "USD"}
    facts = told(market(4, {"price": 0.1, "amount": 1.0}, **inverse), tmp_path)["syminfo"]
    assert facts == {
        "ticker": "PEPE/USDT", "timezone": "UTC", "session": "24x7", "type": "crypto",
        "currency": "USD", "basecurrency": "PEPE", "mintick": 0.1,
    }


def test_a_misspelt_pair_is_answered_with_its_neighbours() -> None:
    house = CcxtProvider("house", exchange=House(4, None))  # type: ignore[arg-type]
    with pytest.raises(MarketNotFoundError, match=r"'pepe/usd'; near it: PEPE/USDT"):
        asyncio.run(house.resolve_market("pepe/usd"))
    with pytest.raises(MarketNotFoundError, match=r"unified market symbol 'XYZ'$"):
        asyncio.run(house.resolve_market("XYZ"))


def test_a_misspelt_exchange_is_answered_with_its_neighbours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ccxt = SimpleNamespace(exchanges=["binance", "binanceus", "okx"])
    monkeypatch.setattr("pineforge_data.providers.ccxt.import_module", lambda _name: ccxt)
    with pytest.raises(ValueError, match=r"exchange: binanse; near it: binance, binanceus$"):
        CcxtProvider("binanse")
    with pytest.raises(ValueError, match=r"unknown CCXT exchange: nowhere$"):
        CcxtProvider("nowhere")


# ---- What a person says ----


@pytest.mark.parametrize(("said", "gone", "there"), [
    ({"mintick": 1e-9}, [], {"mintick": 1e-9, "mincontract": 1.0}),
    ({"pricescale": 1000, "minmove": 1}, ["mintick"], {"pricescale": 1000}),
    ({"variable_tick_size": "0.01 25 0.05"}, ["mintick"], {}),
    ({"qty_step": 5}, ["mincontract"], {"qty_step": 5, "mintick": 1e-8}),
    ({"mincontract": 7}, [], {"mincontract": 7, "mintick": 1e-8}),
    ({"mintick": None}, ["mintick"], {}),
    ({"type": "stock", "session_holidays": [20250101]}, [],
     {"type": "stock", "session_holidays": [20250101], "mintick": 1e-8}),
])
@pytest.mark.parametrize("wrapped", [False, True])
def test_what_a_person_says_counts_over_the_exchange(
    tmp_path: Path, said: dict[str, object], gone: list[str], there: dict[str, object],
    wrapped: bool,
) -> None:
    instrument = market(4, {"price": 1e-8, "amount": 1.0})
    before = json.dumps(said)
    facts = cast(dict, told(instrument, tmp_path, {"syminfo": said} if wrapped else said))
    assert set(facts) == {"syminfo"}
    assert not set(gone) & set(facts["syminfo"])
    assert there.items() <= facts["syminfo"].items()
    assert json.dumps(said) == before


def test_what_stands_beside_the_facts_goes_along(tmp_path: Path) -> None:
    whole = {"file": {"stamp": "close"}, "syminfo": {"mintick": 0.25}}
    record = told(Instrument("ES"), tmp_path, whole)
    assert record["file"] == {"stamp": "close"}
    assert record["syminfo"] == {
        "ticker": "ES", "timezone": "UTC", "session": "24x7", "mintick": 0.25,
    }


# ---- The command ----


class Runtime:
    """Stands in for Docker: keeps what the run is told, and warns as the image does."""

    def __init__(self, warnings: object = None) -> None:
        self.kwargs: dict[str, object] = {}
        self.report = {"diagnostics": {"warnings": warnings}} if warnings is not None else {}

    def run(self, _pine: str, bars: list[Bar], **kwargs: object) -> dict[str, object]:
        self.kwargs = kwargs
        self.bars = bars
        return {"runtime": {}, "backtest": self.report}


class Desk:
    def __init__(self, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.path, self.monkeypatch = path, monkeypatch
        (path / "strategy.pine").write_text("//@version=6\nstrategy('x')\n")
        (path / "config.json").write_text('{"path": "bars.csv"}')
        monkeypatch.chdir(path)

    def run(self, prices: list[str], *more: str, runtime: Runtime | None = None) -> int:
        rows = "".join(f"{n * HOUR},{p},{p},{p},{p},1\n" for n, p in enumerate(prices))
        (self.path / "bars.csv").write_text(f"timestamp,open,high,low,close,volume\n{rows}")
        self.runtime = runtime or Runtime()
        self.monkeypatch.setattr(
            "pineforge_data.cli.backtest.DockerBacktestRuntime", lambda **_: self.runtime
        )
        line = (
            "--pine strategy.pine --provider csv --provider-config config.json --venue file "
            f"--symbol X --timeframe 1h --start 0 --end {len(prices) * HOUR} --output report.json"
        )
        return main([*line.split(), *more])

    @property
    def told(self) -> dict[str, object]:
        data = json.loads((self.path / "report.json").read_text())["data"]
        return cast(dict[str, object], data["syminfo"])


@pytest.fixture
def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Desk:
    return Desk(tmp_path, monkeypatch)


def test_a_file_whose_market_nobody_knows_says_so(
    desk: Desk, capsys: pytest.CaptureFixture[str],
) -> None:
    assert desk.run(["0.18431", "0.18", "0.18512"]) == 0
    assert capsys.readouterr().err == (
        "warning: the price step of X isn't known, so the run counts in steps of 0.01. 4 of 6 "
        "opening and closing prices don't lie on such a step: trades there are at other prices "
        "than yours, or missing. Your exchange or broker names it: 0.01 for most US shares, "
        "0.00001 for most currency pairs. How to say it with --syminfo: https://pineforge-4pass."
        "github.io/pineforge-data/backtesting/#what-the-run-knows-of-your-market\n"
    )
    # Neither hours nor zone were named, so the run is left to say that it took its own.
    assert desk.told == {"ticker": "X"}
    assert desk.run(["12.5", "13.25"]) == 0
    assert capsys.readouterr().err == (
        "warning: the price step of X isn't known, so the run counts in steps of 0.01. Your "
        "exchange or broker names it: 0.01 for most US shares, 0.00001 for most currency pairs. "
        "How to say it with --syminfo: https://pineforge-4pass.github.io/pineforge-data/"
        "backtesting/#what-the-run-knows-of-your-market\n"
    )


@pytest.mark.parametrize("facts", [
    {"mintick": 0.00001},
    {"syminfo": {"mintick": 0.00001}},
    {"pricescale": 100000, "minmove": 1},
])
def test_a_named_step_reaches_the_run_and_nothing_is_said(
    desk: Desk, capsys: pytest.CaptureFixture[str], facts: dict[str, object],
) -> None:
    (desk.path / "market.json").write_text(json.dumps(facts))
    assert desk.run(["0.18431", "0.18512"], "--syminfo", "market.json") == 0
    assert capsys.readouterr().err == ""
    inner = cast(dict[str, object], facts.get("syminfo", facts))
    assert inner.items() <= desk.told.items()
    assert cast(dict, desk.runtime.kwargs["syminfo"]).get("syminfo", desk.told)


def test_prices_beside_the_named_step_are_counted(
    desk: Desk, capsys: pytest.CaptureFixture[str],
) -> None:
    (desk.path / "market.json").write_text('{"mintick": 0.1}')
    assert desk.run(["90000.1", "90000.15", "90000.3"], "--syminfo", "market.json") == 0
    assert capsys.readouterr().err == (
        "warning: 2 of 6 opening and closing prices of X don't lie on its price step of 0.1: the "
        "run rounds them to it. If the step was a finer one then, name it as mintick in a file "
        "with --syminfo\n"
    )


def test_hours_and_zone_of_the_command_line_and_of_the_file(desk: Desk) -> None:
    share = {"type": "stock", "timezone": "America/New_York", "mintick": 0.01}
    (desk.path / "market.json").write_text(json.dumps(share))
    assert desk.run(["12.5"], "--syminfo", "market.json", "--session", "0930-1600:23456") == 0
    assert desk.told == {"ticker": "X", **share, "session": "0930-1600:23456"}
    options = desk.runtime.kwargs["options"]
    assert isinstance(options, BacktestOptions) and options.chart_timezone == "America/New_York"
    assert {bar.instrument.session for bar in desk.runtime.bars} == {"0930-1600:23456"}


@pytest.mark.parametrize(("text", "words"), [
    ("[1]", "expected an object with market facts"),
    ('{"syminfo": 3}', "expected an object with market facts"),
    ('{"mintick": ', "--syminfo market.json isn't a JSON file: Expecting value"),
    ("time,open\n1,2\n", "--syminfo market.json isn't a JSON file: Expecting value"),
    ('{"timezone": "Asia/Tokyo"}', "--timezone and the file of --syminfo name different values"),
])
def test_a_market_file_that_is_none_stops_the_command(
    desk: Desk, capsys: pytest.CaptureFixture[str], text: str, words: str,
) -> None:
    (desk.path / "market.json").write_text(text)
    assert desk.run(["12.5"], "--syminfo", "market.json", "--timezone", "UTC") == 1
    assert words in capsys.readouterr().err
    assert desk.runtime.kwargs == {}
    assert desk.run(["12.5"], "--syminfo", "nowhere.json") == 1
    assert "--syminfo nowhere.json: No such file or directory" in capsys.readouterr().err


@pytest.mark.parametrize(("facts", "words"), [
    ({"min_tick": 0.5}, ["min_tick", "mintick"]),
    ({"syminfo": {"mintick": 0.5, "time_zone": "Asia/Tokyo"}}, ["time_zone", "timezone"]),
    ({"Session": "0900-1500:23456", "mintick": 0.5}, ["Session", "session"]),
    ({"mintick": 0.5, "holidays": [20251225]}, ["holidays", "session_holidays"]),
    ({"tick_size": 0.5}, ["tick_size", "mintick"]),
    # A whole record of a market can be handed in: whatever a script reads by its name.
    ({"mintick": 0.5, "min_tick": 1, "sector": "Energy", "employees": 7}, []),
])
def test_a_misspelt_fact_is_named(
    desk: Desk, capsys: pytest.CaptureFixture[str], facts: dict[str, object], words: list[str],
) -> None:
    (desk.path / "market.json").write_text(json.dumps(facts))
    assert desk.run(["12.5"], "--syminfo", "market.json") == 0
    said = [line for line in capsys.readouterr().err.splitlines() if "meant" in line]
    assert said == ([
        f"warning: the file of --syminfo names {words[0]}, which the run doesn't count with. "
        f"Is {words[1]} meant?"
    ] if words else [])


def test_hours_that_nobody_can_read_are_named_before_the_run(
    desk: Desk, capsys: pytest.CaptureFixture[str],
) -> None:
    (desk.path / "market.json").write_text('{"mintick": 0.5, "session": "9:30-16:00"}')
    assert desk.run(["12.5"], "--syminfo", "market.json") == 0  # the run itself has the last word
    assert capsys.readouterr().err == (
        "warning: the hours 9:30-16:00 aren't written like 0930-1600:23456, with the weekdays from "
        "1 for Sunday to 7 for Saturday\n"
    )
    assert desk.run(["12.5"], "--syminfo", "market.json", "--session", "9:30-16:00") == 0
    assert "the hours 9:30-16:00 aren't" in capsys.readouterr().err
    (desk.path / "market.json").write_text('{"mintick": 0.5, "session": "0930-1600"}')
    assert desk.run(["12.5"], "--syminfo", "market.json") == 0
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(("market", "script", "words"), [
    ({"currency": "EUR"}, "currency = currency.USD", "in USD and the prices are in EUR"),
    ({"currency": "EUR"}, "default_qty_value=5,\n    currency=currency.TWD", "in TWD and the"),
    ({"currency": "EUR"}, "title='see https://x', currency=currency.USD", "in USD and the"),
    ({"currency": "EUR"}, "comment_='a // b', overlay=true) // currency=currency.USD", None),
    ({"currency": "EUR"}, "currency=currency.EUR", None),
    ({"currency": "EUR"}, "currency=currency.NONE", None),
    ({"currency": "EUR"}, "overlay=true)  // currency=currency.USD", None),
    ({"currency": "USDT"}, "currency=currency.USD", None),
    ({}, "currency=currency.USD", None),
    ({"currency": "EUR", "currency_rates": [
        {"from": "EUR", "to": "USD", "times": [0], "rates": [1.1]},
    ]}, "currency=currency.USD", None),
])
def test_a_script_in_another_currency_than_the_prices(
    desk: Desk, capsys: pytest.CaptureFixture[str],
    market: dict[str, object], script: str, words: str | None,
) -> None:
    (desk.path / "strategy.pine").write_text(f"//@version=6\nstrategy('x', {script})\n")
    (desk.path / "market.json").write_text(json.dumps({"mintick": 0.5, **market}))
    assert desk.run(["12.5"], "--syminfo", "market.json") == 0
    said = capsys.readouterr().err
    if words is None:
        assert said == ""
    else:
        assert said.startswith("warning: the script counts in ") and words in said
        assert "the run counts one for one" in said and "currency_rates" in said


def test_the_report_never_replaces_the_market_file(desk: Desk) -> None:
    (desk.path / "market.json").write_text('{"mintick": 1}')
    code = desk.run(
        ["12.5"], "--syminfo", "market.json", "--output", "market.json", "--overwrite"
    )
    assert (code, (desk.path / "market.json").read_text()) == (2, '{"mintick": 1}')


def test_a_run_with_very_much_to_say_is_cut_short(
    desk: Desk, capsys: pytest.CaptureFixture[str],
) -> None:
    (desk.path / "market.json").write_text('{"mintick": 0.5}')
    warnings = [{"code": f"n{n}", "args": {}} for n in range(30)]
    assert desk.run(["12.5"], "--syminfo", "market.json", runtime=Runtime(warnings)) == 0
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 13
    assert lines[-1] == "warning: and 18 more, in the report under backtest.diagnostics"


def test_what_the_run_says_stands_on_the_screen(
    desk: Desk, capsys: pytest.CaptureFixture[str],
) -> None:
    warnings = [
        {"code": "quantity_step_missing", "args": {"default_qty_type": "cash"}},
        {"code": "symbol_facts_by_default", "args": {
            "facts": {"pointvalue": 1, "currency": "USD"}, "hint": "give them"}},
        {"code": "symbol_facts_by_default", "args": {
            "facts": {"session": "24x7", "timezone": "UTC"}, "hint": "give them"}},
        {"code": "entries_not_paid_for", "args": {"entries": 3, "hint": "Use a smaller size."}},
        {"code": "request_ended_next_day", "args": {
            "days": 2, "first_day": "2025-11-28", "requested_tf": "D", "sec_id": 0}},
        {"code": "something_new", "args": {"bars": 7}},
        {"code": "bare"}, "nonsense",
    ]
    (desk.path / "market.json").write_text('{"mintick": 0.5}')
    assert desk.run(["12.5"], "--syminfo", "market.json", runtime=Runtime(warnings)) == 0
    assert capsys.readouterr().err.splitlines() == [
        "warning: the smallest order size isn't known, so sizes keep six digits "
        "(quantity_step_missing)",
        "warning: nobody named these facts of the market, so the run took pointvalue 1, currency "
        "USD (symbol_facts_by_default)",
        "warning: nobody named these facts of the market, so the run took session 24x7, timezone "
        "UTC. Its days, weeks and months are cut at midnight UTC then, which is wrong for a share "
        "and for a currency pair (symbol_facts_by_default)",
        "warning: Use a smaller size. (entries_not_paid_for)",
        "warning: where the market closed early, a requested day shows its value only with the "
        "next trading day's first bar (days: 2, the first one 2025-11-28). Name the market's kind "
        "(type) and its short days (session_corrections) in a file with --syminfo "
        "(request_ended_next_day)",
        'warning: {"bars": 7} (something_new)',
        "warning: {} (bare)",
    ]


def test_a_file_whose_name_begins_with_a_brace_is_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("{mine}.json").write_text('{"Length": 14}')
    assert read_json_file("--strategy-params", Path("{mine}.json")) == {"Length": 14}


@pytest.mark.parametrize(("facts", "words"), [
    ({"session": "24x7", "timezone": "UTC"},
     "session 24x7, timezone UTC. Its days, weeks and months are cut at midnight UTC then, which "
     "is wrong for a share and for a currency pair"),
    ({"session": "24x7"},
     "session 24x7. Its days, weeks and months are cut at midnight in the market's time zone then, "
     "which is wrong for a share and for a currency pair"),
    ({"timezone": "UTC", "currency": "USD"},
     "timezone UTC, currency USD. The trading hours are read as UTC then, so days, weeks and "
     "months can begin at a wrong hour"),
    ({"pointvalue": 1}, "pointvalue 1"),
])
def test_what_follows_when_hours_or_time_zone_are_not_named(
    facts: dict[str, object], words: str,
) -> None:
    said = {"code": "symbol_facts_by_default", "args": {"facts": facts, "hint": "give them"}}
    assert run_warnings({"diagnostics": {"warnings": [said]}}) == [
        f"nobody named these facts of the market, so the run took {words} "
        "(symbol_facts_by_default)"
    ]


def test_hours_that_the_source_itself_names_go_to_the_run(
    desk: Desk, capsys: pytest.CaptureFixture[str],
) -> None:
    share = Instrument(
        "X", timezone="America/New_York", session="0930-1600:23456", price_step=0.01
    )

    class Source:
        name = "house"

        async def resolve_market(self, _symbol: str) -> MarketListing:
            return MarketListing(share)

        async def fetch_bars(self, request: BarRequest) -> list[Bar]:
            hours = [*range(14, 21), *range(38, 45), *range(110, 117)]
            return [Bar(request.instrument, h * HOUR, 5, 5, 5, 5, 1, "house") for h in hours]

        async def close(self) -> None:
            pass

    desk.monkeypatch.setattr(
        "pineforge_data.cli.backtest.create_provider", lambda *_, **__: Source()
    )
    assert desk.run(["5"] * 117) == 0
    assert "in the middle" not in capsys.readouterr().err  # it is a weekend
    assert desk.told == {
        "ticker": "X", "timezone": "America/New_York", "session": "0930-1600:23456",
        "mintick": 0.01,
    }
    assert desk.run(["5"] * 117, "--session", "0400-2000:23456") == 0
    assert desk.told["session"] == "0400-2000:23456"
    assert desk.told["timezone"] == "America/New_York"


def test_a_warning_from_below_is_one_line_on_the_screen(
    desk: Desk, capsys: pytest.CaptureFixture[str],
) -> None:
    class Warning_(Runtime):
        def run(self, _pine: str, bars: list[Bar], **kwargs: object) -> dict[str, object]:
            warnings.warn("the server is an older one", stacklevel=2)
            return super().run(_pine, bars, **kwargs)

    (desk.path / "market.json").write_text('{"mintick": 0.5}')
    assert desk.run(["12.5"], "--syminfo", "market.json", runtime=Warning_()) == 0
    assert capsys.readouterr().err == "warning: the server is an older one\n"


def test_a_weekend_is_no_hole_as_long_as_nobody_has_said_round_the_clock(
    desk: Desk, capsys: pytest.CaptureFixture[str],
) -> None:
    # Friday and Monday of a share by the hour, seven bars a day: 65 hours without a bar.
    hours = [*range(14, 21), *range(38, 45), *range(110, 117), *range(134, 141)]
    prices = {hour: "12.5" for hour in hours}

    def said(*more: str) -> str:
        rows = "".join(f"{h * HOUR},{p},{p},{p},{p},1\n" for h, p in prices.items())
        (desk.path / "bars.csv").write_text(f"timestamp,open,high,low,close,volume\n{rows}")
        desk.monkeypatch.setattr(
            "pineforge_data.cli.backtest.DockerBacktestRuntime", lambda **_: Runtime()
        )
        code = main([*(
            "--pine strategy.pine --provider csv --provider-config config.json --venue file "
            f"--symbol X --timeframe 1h --start {14 * HOUR} --end {141 * HOUR} "
            "--output report.json"
        ).split(), *more])
        assert code == 0
        return capsys.readouterr().err

    assert "no bars came" not in said()
    assert "no bars came" not in said("--session", "0930-1600:23456")
    assert "no bars came for 3 days in the middle" in said("--session", "24x7")
    (desk.path / "market.json").write_text('{"session": "24x7", "mintick": 0.5}')
    assert "no bars came for 3 days in the middle" in said("--syminfo", "market.json")


# ---- A server ----


def test_a_server_gets_the_facts_and_an_older_one_is_not_left_to_count_in_cents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[dict[str, object]] = []
    old = True

    class Answer(io.BytesIO):
        status = 200

    def post(request: Request, timeout: float) -> Answer:
        body = json.loads(cast(bytes, request.data))
        sent.append(body)
        if old and "syminfo" in body:
            refusal = {"detail": [{"type": "extra_forbidden", "loc": ["body", "syminfo"]}]}
            raise HTTPError(
                "http://x", 422, "no", {}, io.BytesIO(json.dumps(refusal).encode())  # type: ignore[arg-type]
            )
        done = {"schema_version": 1, "request_id": "1", "runtime": {}, "backtest": {}}
        return Answer(json.dumps(done).encode())

    monkeypatch.setattr("pineforge_data.server_client.urlopen", post)

    def run(instrument: Instrument, syminfo: object = None) -> None:
        FastApiBacktestClient("http://x").run(
            "strategy('x')", [Bar(instrument, 1_000, 10, 12, 9, 11, 5, "fixture")],
            instrument=instrument, source="fixture", options=BacktestOptions(input_timeframe="60"),
            syminfo=cast(dict, syminfo),
        )

    coin = Instrument("PEPE/USDT", asset_class=AssetClass.CRYPTO, quote="USDT", price_step=1e-8)
    with pytest.raises(BacktestServerError, match="too old to take the price step"):
        run(coin)
    # Where the step is a cent, or nobody has said anything, an older server is as right as ever.
    cent = Instrument(
        "BTC/USDT", asset_class=AssetClass.CRYPTO, quote="USDT", price_step=0.01, size_step=0.001
    )
    with pytest.warns(UserWarning, match=r"goes without type, currency, mincontract$"):
        run(cent)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        run(Instrument("X"), {"timezone": None, "session": None})
    with pytest.raises(BacktestServerError, match="too old"):
        run(Instrument("X"), {"mintick": 0.01})
    assert ["syminfo" in body for body in sent] == [True, True, False, True, False, True]
    old = False
    for said in ({"mincontract": 2}, {"syminfo": {"mincontract": 2}}):
        run(coin, said)
        assert sent[-1]["syminfo"] == {"syminfo": {
            "ticker": "PEPE/USDT", "timezone": "UTC", "session": "24x7", "type": "crypto",
            "currency": "USDT", "pointvalue": 1, "mintick": 1e-8, "mincontract": 2,
        }}
    run(Instrument("X"), {"timezone": None, "session": None, "mintick": 0.5})
    unnamed = {"ticker": "X", "timezone": None, "session": None, "mintick": 0.5}
    assert sent[-1]["syminfo"] == {"syminfo": unnamed}
    run(Instrument("X", timezone="Asia/Tokyo", session="0900-1530"))
    assert "syminfo" not in sent[-1]


# ---- A hole in the middle ----


def hole(*hours: int, closes: bool = False) -> str | None:
    instrument = Instrument("X")
    bars = [Bar(instrument, hour * HOUR, 1, 1, 1, 1, 1, "fixture") for hour in hours]
    end = (hours[-1] + 1) * HOUR
    return bar_coverage(bars, timeframe_ms=HOUR, start_ms=0, end_ms=end, closes=closes).warning


def test_a_hole_in_the_middle_is_said() -> None:
    assert hole(*range(100), *range(267, 400)) == (
        "no bars came for 7 days in the middle, from 1970-01-05 04:00 to 1970-01-12 03:00 (UTC)"
    )
    assert hole(*range(10), *range(14, 30)) == (
        "no bars came for 4 hours in the middle, from 1970-01-01 10:00 to 1970-01-01 14:00 (UTC)"
    )


def test_an_ordinary_pause_is_no_hole() -> None:
    assert hole(*range(10), *range(13, 30)) is None  # three bars
    assert hole(0, 5, 9, 10, 18, 19, 24) is None  # a quiet market: pauses of 4, 3, 7 and 4 hours
    assert hole(0, 1, 2, 66, 67, closes=True) is None  # a weekend
    assert hole(0, 1, 2, 130, 131, closes=True) is not None
