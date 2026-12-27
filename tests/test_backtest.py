from __future__ import annotations

import asyncio
import ctypes
import json
import warnings
from math import nan
from pathlib import Path
from typing import cast

import pytest

from pineforge_data import (
    BacktestOptions,
    Bar,
    EngineBacktestError,
    IncompleteBarsWarning,
    Instrument,
    PineForgeBacktestRunner,
)
from pineforge_data.backtest import _PfEquityPoint, _PfEquityStats, _PfReport, _PfTrade
from pineforge_data.cli.backtest import (
    build_parser,
    ccxt_timeframe_to_pine,
    main,
    parse_timestamp,
    run_harness,
    source_timeframe_to_pine,
    warmup_request_start_ms,
)
from pineforge_data.models import MarketListing


class FakeFunction:
    def __init__(self, result: object = None, callback: object = None) -> None:
        self.result = result
        self.callback = callback
        self.calls: list[tuple[object, ...]] = []
        self.argtypes: object = None
        self.restype: object = None

    def __call__(self, *args: object) -> object:
        self.calls.append(args)
        if callable(self.callback):
            return self.callback(*args)
        return self.result


class FakeBacktestLibrary:
    def __init__(self, *, abi: int = 4, error: bytes = b"") -> None:
        self.pf_abi_version = FakeFunction(abi)
        self.strategy_create = FakeFunction(123)
        self.strategy_free = FakeFunction()
        self.report_free = FakeFunction()
        self.strategy_get_last_error = FakeFunction(error)
        self.strategy_set_input = FakeFunction()
        self.strategy_set_trace_enabled = FakeFunction()
        self.strategy_set_chart_timezone = FakeFunction()
        self.strategy_set_syminfo_timezone = FakeFunction()
        self.strategy_set_syminfo_session = FakeFunction()
        self.strategy_set_trade_start_time = FakeFunction()
        self.run_backtest_full = FakeFunction(callback=self._fill_report)
        self._trades = (_PfTrade * 1)(
            _PfTrade(1_000, 2_000, 10.0, 12.0, 20.0, 20.0, 1, 25.0, 5.0, 10.0, 0.0, 0, 1, 1)
        )
        self._equity = (_PfEquityPoint * 2)(
            _PfEquityPoint(1_000, 10_000.0, 0.0),
            _PfEquityPoint(2_000, 10_020.0, 0.0),
        )

    def _fill_report(self, *args: object) -> None:
        native = ctypes.cast(args[-1], ctypes.POINTER(_PfReport)).contents
        native.total_trades = 1
        native.trades = self._trades
        native.trades_len = 1
        native.net_profit = 20.0
        native.input_bars_processed = 2
        native.script_bars_processed = 2
        native.input_tf_seconds = 60
        native.script_tf_seconds = 60
        native.script_tf_ratio = 1
        native.metrics.all.num_trades = 1
        native.metrics.all.num_wins = 1
        native.metrics.all.net_profit = 20.0
        native.metrics.all.profit_factor = nan
        native.metrics.equity.open_pl = 0.0
        native.equity_curve = self._equity
        native.equity_curve_len = 2


def bars() -> list[Bar]:
    instrument = Instrument("BTC/USD", venue="fake")
    return [
        Bar(instrument, 1_000, 10.0, 12.0, 9.0, 11.0, 5.0, "fake"),
        Bar(instrument, 2_000, 11.0, 13.0, 10.0, 12.0, 6.0, "fake"),
    ]


def test_runner_returns_detached_json_safe_report() -> None:
    fake = FakeBacktestLibrary()
    runner = PineForgeBacktestRunner(cast(ctypes.CDLL, fake))
    instrument = bars()[0].instrument

    report = runner.run(
        bars(),
        instrument=instrument,
        options=BacktestOptions(
            input_timeframe="1",
            script_timeframe="1",
            trace_enabled=True,
            chart_timezone="UTC",
            trade_start_time_ms=1_500,
        ),
        strategy_params={"length": 14},
    )
    payload = report.to_dict()

    assert payload["summary"]["net_profit"] == 20.0  # type: ignore[index]
    assert payload["metrics"]["all"]["profit_factor"] is None  # type: ignore[index]
    assert payload["trades"][0]["is_long"] is True  # type: ignore[index]
    assert payload["trades"][0]["open_at_end"] is True  # type: ignore[index]
    assert payload["trades"][0]["max_runup"] == 25.0  # type: ignore[index]
    assert payload["trades"][0]["max_drawdown"] == 5.0  # type: ignore[index]
    assert len(payload["equity_curve"]) == 2  # type: ignore[arg-type]
    json.dumps(payload, allow_nan=False)
    assert len(fake.report_free.calls) == 1
    assert len(fake.strategy_free.calls) == 1
    assert fake.strategy_set_trace_enabled.calls == [(123, 1)]
    assert fake.strategy_set_input.calls == [(123, b"length", b"14")]
    assert fake.strategy_set_syminfo_session.calls == [(123, b"24x7")]
    assert fake.strategy_set_trade_start_time.calls == [(123, 1_500)]


def test_runner_surfaces_engine_error_and_releases_owners() -> None:
    fake = FakeBacktestLibrary(error=b"strategy failed")
    runner = PineForgeBacktestRunner(cast(ctypes.CDLL, fake))

    with pytest.raises(EngineBacktestError, match="strategy failed"):
        runner.run(bars(), instrument=bars()[0].instrument)

    assert len(fake.report_free.calls) == 1
    assert len(fake.strategy_free.calls) == 1


def test_runner_rejects_abi_mismatch_and_unsorted_bars() -> None:
    with pytest.raises(EngineBacktestError, match=r"ABI mismatch.*upgrade pineforge-data"):
        PineForgeBacktestRunner(cast(ctypes.CDLL, FakeBacktestLibrary(abi=99)))
    unversioned = FakeBacktestLibrary()
    del unversioned.pf_abi_version
    with pytest.raises(EngineBacktestError, match=r"predates pf_abi_version.*engine 1\.x"):
        PineForgeBacktestRunner(cast(ctypes.CDLL, unversioned))

    runner = PineForgeBacktestRunner(cast(ctypes.CDLL, FakeBacktestLibrary()))
    with pytest.raises(ValueError, match="strictly increasing"):
        runner.run(list(reversed(bars())), instrument=bars()[0].instrument)


@pytest.mark.parametrize(("abi", "engine"), [(2, "v0.10.2 to v0.12.3"), (3, "v0.13")])
def test_runner_refuses_pre_1_0_libraries_with_a_rebuild_hint(abi: int, engine: str) -> None:
    fake = FakeBacktestLibrary(abi=abi)

    with pytest.raises(EngineBacktestError, match=f"strategy reports {abi}, expected 4") as error:
        PineForgeBacktestRunner(cast(ctypes.CDLL, fake))

    assert engine in str(error.value)
    assert "rebuild" in str(error.value)
    assert fake.strategy_create.calls == []


@pytest.mark.parametrize("abi", [4, 5, 6, 7])
def test_runner_reads_the_report_of_every_engine_1_abi(abi: int) -> None:
    runner = PineForgeBacktestRunner(cast(ctypes.CDLL, FakeBacktestLibrary(abi=abi)))

    report = runner.run(bars(), instrument=bars()[0].instrument)

    assert report.summary["net_profit"] == 20.0
    assert report.trades[0]["exit_price"] == 12.0
    assert len(report.equity_curve) == 2


class AbiNineTradeRow(ctypes.Structure):
    """pf_trade_t from ABI 9 on: one more double at the end."""

    _fields_ = [*_PfTrade._fields_, ("entry_commission", ctypes.c_double)]


def test_a_library_that_takes_no_price_step_is_not_left_to_count_in_cents() -> None:
    def run(library: FakeBacktestLibrary, step: float) -> None:
        coin = Instrument("PEPE/USDT", price_step=step)
        PineForgeBacktestRunner(cast(ctypes.CDLL, library)).run(
            [Bar(coin, 1_000, 10, 12, 9, 11, 5, "fake")],
            instrument=coin, options=BacktestOptions(input_timeframe="60"),
        )

    with pytest.raises(EngineBacktestError, match="can't be told a price step"):
        run(FakeBacktestLibrary(), 1e-8)
    run(FakeBacktestLibrary(), 0.01)
    newer = FakeBacktestLibrary()
    newer.strategy_set_syminfo_mintick = step = FakeFunction()  # type: ignore[attr-defined]
    run(newer, 1e-8)
    assert step.calls == [(123, 1e-8)]


class TwoRowLibrary(FakeBacktestLibrary):
    """A closed trade and one still open, laid out and counted as their ABI number has it."""

    def __init__(self, *, abi: int) -> None:
        super().__init__(abi=abi)
        # Engine 1 counts the open trade in its statistics; from ABI 9 on they hold closed ones.
        self.counted = 1 if abi >= 9 else 2
        row: type[ctypes.Structure] = AbiNineTradeRow if abi >= 9 else _PfTrade
        first = (1_000, 2_000, 10.0, 12.0, 20.0, 20.0, 1, 25.0, 5.0, 10.0, 0.5, 0, 1, 0)
        second = (2_000, 3_000, 12.0, 11.0, -10.0, -8.0, 0, 2.0, 12.0, 10.0, 0.5, 1, 2, 1)
        if abi >= 9:
            first, second = (*first, 0.25), (*second, 0.125)
        self._rows = (row * 2)(row(*first), row(*second))

    def _fill_report(self, *args: object) -> None:
        super()._fill_report(*args)
        native = ctypes.cast(args[-1], ctypes.POINTER(_PfReport)).contents
        native.total_trades = 2
        native.trades = ctypes.cast(self._rows, ctypes.POINTER(_PfTrade))
        native.trades_len = 2
        native.metrics.all.num_trades = self.counted


@pytest.mark.parametrize("abi", [4, 7, 9, 10])
def test_runner_reads_every_trade_row_of_its_abi(abi: int) -> None:
    runner = PineForgeBacktestRunner(cast(ctypes.CDLL, TwoRowLibrary(abi=abi)))

    report = runner.run(bars(), instrument=bars()[0].instrument)

    first, second = report.trades
    assert (first["entry_time"], second["entry_time"]) == (1_000, 2_000)
    assert (second["exit_price"], second["pnl"], second["is_long"]) == (11.0, -10.0, False)
    assert (second["entry_bar_index"], second["exit_bar_index"]) == (1, 2)
    assert second["open_at_end"] is True
    if abi >= 9:
        assert [first["entry_commission"], second["entry_commission"]] == [0.25, 0.125]
    else:
        assert "entry_commission" not in first and "entry_commission" not in second


@pytest.mark.parametrize(("abi", "counted"), [(4, 2), (7, 2), (9, 1), (10, 1)])
def test_summary_counts_trades_as_the_release_of_its_abi_does(abi: int, counted: int) -> None:
    runner = PineForgeBacktestRunner(cast(ctypes.CDLL, TwoRowLibrary(abi=abi)))

    report = runner.run(bars(), instrument=bars()[0].instrument)

    assert [trade["open_at_end"] for trade in report.trades] == [False, True]
    assert report.summary["total_trades"] == counted
    assert report.metrics["all"]["num_trades"] == counted


@pytest.mark.parametrize("abi", [8, 11])
def test_runner_refuses_abi_numbers_it_does_not_know(abi: int) -> None:
    fake = FakeBacktestLibrary(abi=abi)
    expected = f"strategy reports {abi}, expected 4 to 7, 9 or 10"

    with pytest.raises(EngineBacktestError, match=expected) as error:
        PineForgeBacktestRunner(cast(ctypes.CDLL, fake))

    assert ("upgrade pineforge-data" in str(error.value)) is (abi == 11)
    assert fake.strategy_create.calls == []


def test_report_structures_match_pineforge_abi_4_layout() -> None:
    # Offsets and sizes measured by the C compiler against engine v1.0.0's
    # include/pineforge/pineforge.h (LP64).
    assert ctypes.sizeof(_PfTrade) == 104
    assert _PfTrade.exit_bar_index.offset == 92
    assert _PfTrade.open_at_end.offset == 96
    assert _PfEquityStats.sharpe_tv.offset == 48
    assert _PfEquityStats.sortino_tv.offset == 56
    assert ctypes.sizeof(_PfEquityStats) == 120
    assert ctypes.sizeof(_PfReport) == 960
    assert _PfReport.metrics.offset == 160
    assert _PfReport.equity_curve.offset == 928
    assert _PfReport.equity_curve_len.offset == 936
    assert _PfReport.broker_state_hash.offset == 944
    assert _PfReport.broker_state_hash_len.offset == 952


@pytest.mark.parametrize(
    ("ccxt", "pine"),
    [("15m", "15"), ("2h", "120"), ("1d", "1D"), ("1w", "1W"), ("1M", "1M")],
)
def test_ccxt_timeframe_conversion(ccxt: str, pine: str) -> None:
    assert ccxt_timeframe_to_pine(ccxt) == pine
    assert source_timeframe_to_pine(ccxt) == pine


def test_timestamp_parser_accepts_unix_ms_and_iso_8601() -> None:
    assert parse_timestamp("1000") == 1_000
    assert parse_timestamp("1970-01-01T00:00:01Z") == 1_000


def test_warmup_start_uses_source_bar_count_and_clamps_at_epoch() -> None:
    assert warmup_request_start_ms(10 * 60_000, "1m", 3) == 7 * 60_000
    assert warmup_request_start_ms(60_000, "1m", 3) == 0
    assert warmup_request_start_ms(60_000, "1m", 0) == 60_000


def test_backtest_options_reject_negative_trade_start() -> None:
    with pytest.raises(ValueError, match="trade_start_time_ms"):
        BacktestOptions(trade_start_time_ms=-1)


def test_cli_requires_raw_pine_instead_of_shared_library() -> None:
    args = build_parser().parse_args(
        [
            "--pine",
            "strategy.pine",
            "--exchange",
            "kraken",
            "--symbol",
            "BTC/USD",
            "--timeframe",
            "15m",
            "--start",
            "1000",
            "--end",
            "2000",
        ]
    )

    assert args.pine == Path("strategy.pine")
    assert args.venue == "kraken"
    assert not hasattr(args, "strategy")


def test_cli_accepts_generic_provider_and_venue_names() -> None:
    args = build_parser().parse_args(
        [
            "--pine",
            "strategy.pine",
            "--provider",
            "community-broker",
            "--venue",
            "paper",
            "--symbol",
            "ES/SEP26",
            "--timeframe",
            "1m",
            "--start",
            "1000",
            "--end",
            "2000",
        ]
    )

    assert (args.provider, args.venue) == ("community-broker", "paper")


def test_cli_can_route_harness_to_concurrent_server() -> None:
    args = build_parser().parse_args(
        [
            "--pine",
            "strategy.pine",
            "--venue",
            "kraken",
            "--symbol",
            "BTC/USD",
            "--timeframe",
            "15m",
            "--start",
            "1000",
            "--end",
            "2000",
            "--server-url",
            "http://127.0.0.1:8000",
            "--execution-timeout",
            "60",
            "--warmup-bars",
            "200",
        ]
    )

    assert args.server_url == "http://127.0.0.1:8000"
    assert args.execution_timeout == 60
    assert args.warmup_bars == 200


def report_on_csv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, minutes: list[int], *more: str
) -> dict[str, object]:
    """Runs the command on a CSV file with one bar for each named minute, without an engine."""

    class FakeRuntime:
        def run(self, _pine: str, _bars: list[Bar], **_kwargs: object) -> dict[str, object]:
            return {"runtime": {}, "backtest": {}}

    monkeypatch.setattr(
        "pineforge_data.cli.backtest.DockerBacktestRuntime", lambda **_kwargs: FakeRuntime()
    )
    bars, pine = tmp_path / "bars.csv", tmp_path / "strategy.pine"
    config, output = tmp_path / "config.json", tmp_path / "report.json"
    rows = "".join(f"{minute * 60_000},1,2,1,2,10\n" for minute in minutes)
    bars.write_text(f"timestamp,open,high,low,close,volume\n{rows}", encoding="utf-8")
    pine.write_text("//@version=6\nstrategy('x')\n", encoding="utf-8")
    config.write_text(json.dumps({"path": str(bars)}), encoding="utf-8")
    code = main(
        f"--pine {pine} --provider csv --venue file --symbol X --timeframe 1m".split()
        + f"--provider-config {config} --output {output}".split()
        + ["--start", "1970-01-01T00:00:00Z", "--end", "1970-01-08T00:00:00Z", *more]
    )
    assert code == 0
    return cast(dict[str, object], json.loads(output.read_text(encoding="utf-8"))["data"])


def test_report_names_the_longest_gap_and_says_when_the_bars_end_early(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = report_on_csv(tmp_path, monkeypatch, [*range(100), *range(400, 1_440)])

    assert data["requested_bars"] == 1_140
    assert (data["first_bar_ms"], data["last_bar_ms"]) == (0, 1_439 * 60_000)
    assert (data["longest_gap_bars"], data["longest_gap_after_ms"]) == (300, 99 * 60_000)
    said = "csv:file X 1m: no bars came for the last 6 days before 1970-01-08 00:00"
    assert cast(str, data["warning"]).startswith(said)
    first, second = capsys.readouterr().err.splitlines()
    assert first == f"warning: {data['warning']}"
    assert second.startswith("warning: the price step of X isn't known")


def test_report_is_silent_when_the_bars_reach_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = report_on_csv(tmp_path, monkeypatch, list(range(10_080)))

    assert (data["longest_gap_bars"], data["longest_gap_after_ms"]) == (0, None)
    assert data["warning"] is None
    assert "no bars came" not in capsys.readouterr().err


def test_the_command_leaves_later_warnings_of_its_caller_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        report_on_csv(tmp_path, monkeypatch, [0])
        warnings.warn("later", IncompleteBarsWarning, stacklevel=1)

    assert [str(w.message) for w in said if w.category is IncompleteBarsWarning] == ["later"]


def test_report_does_not_miss_the_nights_of_a_market_that_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one_day = list(range(570, 960))  # 09:30 to 16:00
    hours = ("--session", "0930-1600")

    data = report_on_csv(tmp_path, monkeypatch, one_day, *hours, "--end", "1970-01-02T00:00:00Z")
    assert data["warning"] is None
    data = report_on_csv(tmp_path, monkeypatch, one_day, *hours)
    assert "no bars came for the last 6 days" in cast(str, data["warning"])


def test_report_does_not_miss_bars_that_the_limit_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = report_on_csv(tmp_path, monkeypatch, list(range(10_080)), "--limit", "100")

    assert data["requested_bars"] == 100
    assert data["warning"] is None


def test_harness_loads_warmup_bars_and_gates_trading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instrument = Instrument("BTC/USD", venue="fixture")

    class FakeProvider:
        name = "fixture"
        request: object = None

        async def resolve_market(self, _symbol: str) -> MarketListing:
            return MarketListing(instrument)

        async def fetch_bars(self, request: object) -> list[Bar]:
            self.request = request
            return [
                Bar(instrument, timestamp, 10, 11, 9, 10, 1, "fixture")
                for timestamp in (60_000, 120_000, 180_000, 240_000, 300_000)
            ]

        async def close(self) -> None:
            return None

    class FakeRuntime:
        def __init__(self) -> None:
            self.received_bars: list[Bar] = []
            self.received_options: BacktestOptions | None = None

        def run(
            self,
            _pine_source: str,
            runtime_bars: list[Bar],
            **kwargs: object,
        ) -> dict[str, object]:
            self.received_bars = runtime_bars
            options = kwargs["options"]
            assert isinstance(options, BacktestOptions)
            self.received_options = options
            return {"runtime": {}, "backtest": {}}

    provider = FakeProvider()
    runtime = FakeRuntime()
    monkeypatch.setattr(
        "pineforge_data.cli.backtest.create_provider", lambda *_args, **_kwargs: provider
    )
    monkeypatch.setattr(
        "pineforge_data.cli.backtest.DockerBacktestRuntime", lambda **_kwargs: runtime
    )
    pine = tmp_path / "strategy.pine"
    pine.write_text("//@version=6\nstrategy('warmup')\n", encoding="utf-8")
    args = build_parser().parse_args(
        [
            "--pine",
            str(pine),
            "--provider",
            "fixture",
            "--venue",
            "fixture",
            "--symbol",
            "BTC/USD",
            "--timeframe",
            "1m",
            "--start",
            "180000",
            "--end",
            "360000",
            "--limit",
            "10",
            "--warmup-bars",
            "2",
        ]
    )

    report = asyncio.run(run_harness(args))

    request = provider.request
    assert request is not None
    assert request.start_ms == 60_000  # type: ignore[attr-defined]
    assert request.limit == 12  # type: ignore[attr-defined]
    assert [bar.timestamp_ms for bar in runtime.received_bars] == [
        60_000,
        120_000,
        180_000,
        240_000,
        300_000,
    ]
    assert runtime.received_options is not None
    assert runtime.received_options.trade_start_time_ms == 180_000
    data = report["data"]
    assert isinstance(data, dict)
    assert data["warmup_bars_requested"] == 2
    assert data["warmup_bars_loaded"] == 2
