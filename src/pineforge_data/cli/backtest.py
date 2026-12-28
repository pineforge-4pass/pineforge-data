"""Fetch provider OHLCV and run a PineForge strategy without intermediate files."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import warnings
from dataclasses import replace
from datetime import datetime
from functools import partial
from math import ceil, isfinite
from pathlib import Path
from typing import TypeGuard, cast

from ..backtest import BacktestOptions, JsonValue
from ..coverage import BarCoverage, IncompleteBarsWarning, bar_coverage
from ..docker_runtime import DockerBacktestRuntime
from ..market_facts import (
    currency_warning,
    market_record,
    misread_facts,
    read_editor_text,
    read_json_file,
    read_market_file,
    run_warnings,
    step_warning,
)
from ..models import AssetClass, Instrument, MarketListing
from ..providers import CcxtProvider, create_provider
from ..release_contract import DEFAULT_RELEASE_IMAGE
from ..requests import BarRequest
from ..server_client import FastApiBacktestClient
from ._output import OutputRefused, files_named, look_at_output, quiet_interrupt
from .fetch import _bars, _clock

# The first bytes of a report, as it is and with --pretty.
_REPORT = (
    b'{"schema_version": 1, "request_id": ', b'{\n  "backtest": {\n    "applied_inputs": {',
)


def parse_timestamp(value: str) -> int:
    """Parse Unix milliseconds or a timezone-aware ISO-8601 timestamp."""

    try:
        timestamp = int(value)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"invalid timestamp: {value}") from exc
        if parsed.tzinfo is None:
            raise argparse.ArgumentTypeError("ISO timestamps must include a timezone") from None
        timestamp = int(parsed.timestamp() * 1_000)
    if timestamp < 0:
        raise argparse.ArgumentTypeError("timestamps must be non-negative")
    return timestamp


def source_timeframe_to_pine(timeframe: str) -> str:
    """Translate common compact timeframe spelling into Pine timeframe spelling."""

    match = re.fullmatch(r"([1-9][0-9]*)([smhdwM])", timeframe)
    if match is None:
        raise ValueError(f"cannot translate source timeframe to PineForge: {timeframe}")
    count = int(match.group(1))
    unit = match.group(2)
    if unit == "s":
        return f"{count}S"
    if unit == "m":
        return str(count)
    if unit == "h":
        return str(count * 60)
    return f"{count}{unit.upper() if unit != 'M' else unit}"


def _pine_timeframe(text: str) -> str:
    """Pine's own spelling stays as it is. What a chart shows, such as 4h, is understood too."""

    if not text:  # Some programs hand in an empty text where they want nothing.
        return text
    if re.fullmatch(r"[1-9][0-9]*[smhHdw]", text):
        return source_timeframe_to_pine(text.lower())
    if not re.fullmatch(r"[1-9][0-9]*[SDWM]?|[SDWM]", text):
        raise argparse.ArgumentTypeError("expected a timeframe such as 4h, 240 or 3D")
    return text


def _timeframe_ms(timeframe: str) -> int | None:
    """Return the length of one bar, or ``None`` for a spelling that has none here."""

    match = re.fullmatch(r"([1-9][0-9]*)([smhdwM])", timeframe)
    if match is None:
        return None
    # A calendar month has no fixed duration. Thirty-one days deliberately
    # over-fetches warmup; run_harness trims the result to the requested bar count.
    unit_ms = {
        "s": 1_000,
        "m": 60_000,
        "h": 3_600_000,
        "d": 86_400_000,
        "w": 604_800_000,
        "M": 2_678_400_000,
    }[match.group(2)]
    return int(match.group(1)) * unit_ms


def warmup_request_start_ms(start_ms: int, timeframe: str, warmup_bars: int) -> int:
    """Return an inclusive provider start that can contain ``warmup_bars`` bars."""

    if warmup_bars < 0:
        raise ValueError("warmup_bars must be non-negative")
    if warmup_bars == 0:
        return start_ms
    timeframe_ms = _timeframe_ms(timeframe)
    if timeframe_ms is None:
        raise ValueError(f"cannot calculate warmup for source timeframe: {timeframe}")
    return max(0, start_ms - timeframe_ms * warmup_bars)


# Backward-compatible import for callers of the CCXT-only bootstrap API.
ccxt_timeframe_to_pine = source_timeframe_to_pine


def _provider_config(args: argparse.Namespace) -> dict[str, JsonValue]:
    # The output guard and the run need the same settings, even if the input is a pipe.
    if not hasattr(args, "_settings"):
        path = args.provider_config
        args._settings = {} if path is None else read_json_file("--provider-config", path)
    return cast(dict[str, JsonValue], args._settings)


def _market_payload(listing: MarketListing) -> dict[str, JsonValue]:
    instrument = listing.instrument
    contract = instrument.contract
    contract_payload: JsonValue = None
    if contract is not None:
        contract_payload = {
            "contract_size": contract.contract_size,
            "linear": contract.linear,
            "inverse": contract.inverse,
            "expiry_ms": contract.expiry_ms,
            "strike": contract.strike,
            "option_type": contract.option_type.value if contract.option_type else None,
        }
    return {
        "symbol": instrument.symbol,
        "provider_id": instrument.provider_id,
        "asset_class": instrument.asset_class.value,
        "market_type": instrument.market_type.value,
        "base": instrument.base,
        "quote": instrument.quote,
        "settle": instrument.settle,
        "price_step": instrument.price_step,
        "size_step": instrument.size_step,
        "volume_unit": instrument.volume_unit,
        "active": listing.active,
        "margin_supported": listing.margin_supported,
        "contract": contract_payload,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pineforge-backtest",
        description="Transpile raw PineScript and backtest provider OHLCV in Docker",
    )
    parser.add_argument("--pine", type=Path, required=True, help="raw PineScript v6 strategy")
    parser.add_argument(
        "--provider", default="ccxt", help="provider adapter name; defaults to ccxt"
    )
    parser.add_argument(
        "--venue",
        "--exchange",
        dest="venue",
        required=True,
        help="exchange, broker, or provider environment; for example kraken",
    )
    parser.add_argument(
        "--symbol",
        required=True,
        help="exact provider-normalized symbol, such as BTC/USD or BTC/USDT:USDT",
    )
    parser.add_argument("--timeframe", required=True, help="source timeframe, such as 15m or 1h")
    parser.add_argument("--start", type=parse_timestamp, required=True)
    parser.add_argument("--end", type=parse_timestamp, required=True)
    parser.add_argument("--limit", type=int)
    parser.add_argument(
        "--warmup-bars",
        type=int,
        default=0,
        help="source bars before --start used for indicator warmup; trading stays disabled",
    )
    parser.add_argument(
        "--syminfo",
        type=Path,
        metavar="FILE",
        help="JSON file with facts of the market, such as mintick, type and session_holidays; "
        "the same file as the image's. They count over those that the exchange names",
    )
    parser.add_argument("--timezone", help="IANA chart and exchange timezone; defaults to UTC")
    parser.add_argument("--session", help="PineForge syminfo session; defaults to 24x7")
    parser.add_argument(
        "--engine-timeframe",
        type=_pine_timeframe,
        help="PineForge input timeframe; defaults to a translation of --timeframe",
    )
    parser.add_argument(
        "--script-timeframe",
        type=_pine_timeframe,
        help="the chart's timeframe, such as 4h, 240 or 3D; defaults to the input timeframe",
    )
    parser.add_argument("--provider-config", type=Path, help="provider options JSON file")
    parser.add_argument("--strategy-params", type=Path, help="strategy parameters JSON file")
    parser.add_argument(
        "--strategy-overrides", type=Path, help="strategy() header overrides JSON file"
    )
    parser.add_argument("--bar-magnifier", action="store_true")
    parser.add_argument("--magnifier-samples", type=int, default=4)
    parser.add_argument("--trace", action="store_true")
    parser.add_argument(
        "--runtime-image",
        "--image",
        dest="runtime_image",
        default=DEFAULT_RELEASE_IMAGE,
        help="pineforge-release image; defaults to the package's pinned digest",
    )
    parser.add_argument(
        "--pull-policy",
        choices=("always", "missing", "never"),
        default="missing",
        help="local release-image pull policy",
    )
    parser.add_argument(
        "--execution-timeout",
        type=float,
        default=300.0,
        help="local or server request timeout in seconds",
    )
    parser.add_argument(
        "--server-url",
        help="FastAPI base URL; also read from PINEFORGE_SERVER_URL",
    )
    parser.add_argument(
        "--server-api-key-env",
        default="PINEFORGE_SERVER_API_KEY",
        help="environment variable containing the server bearer token",
    )
    parser.add_argument("--output", type=Path, help="report path; defaults to stdout")
    parser.add_argument(
        "--overwrite", action="store_true",
        help="let --output replace a file that isn't an older report",
    )
    parser.add_argument("--pretty", action="store_true", help="pretty-print report JSON")
    return parser


def _one_line(message: Warning | str, *_where: object, **_more: object) -> None:
    print(f"warning: {message}", file=sys.stderr)


def _said_facts(args: argparse.Namespace, market: Instrument) -> dict[str, JsonValue]:
    """The market facts of the command line and of its file, in the form of that file."""

    said = read_market_file(args.syminfo) if args.syminfo is not None else {}
    facts = cast(dict[str, JsonValue], said.get("syminfo", said))
    for name in ("timezone", "session"):
        option = getattr(args, name)
        if option is not None:
            if facts.get(name) not in (None, option):
                raise ValueError(f"--{name} and the file of --syminfo name different values")
            facts[name] = option
        elif (
            facts.get(name) is None
            and market.asset_class is not AssetClass.CRYPTO
            and getattr(market, name) == getattr(Instrument(market.symbol), name)
        ):
            facts[name] = None  # Nobody knows it: the run takes its own default, and says so.
    return said


async def _until_final(provider: object, request: BarRequest) -> int:
    """Wait for a bar that has just ended, and return up to when the bars are final then.

    Whoever starts a run at the end of a bar gets that bar, and gets it whole.
    """

    if not isinstance(provider, CcxtProvider):
        return min(request.end_ms, int(time.time() * 1_000))
    if waiting := provider.seconds_until_final(request):
        seconds = ceil(waiting)
        print(
            f"Waiting {seconds} second{'s' * (seconds > 1)}: the exchange can still add "
            "trades to its newest bar.",
            file=sys.stderr,
        )
        # Once: another bar can end in the meantime. And a little longer: timers can end early.
        await asyncio.sleep(waiting + 0.1)
    return provider.final_until(request)


async def run_harness(args: argparse.Namespace) -> dict[str, JsonValue]:
    """Execute the provider-to-engine pipeline for parsed CLI arguments."""

    if args.warmup_bars < 0:
        raise ValueError("--warmup-bars must be non-negative")
    if args.end <= args.start:
        raise ValueError("--end must be later than --start")
    if args.limit is not None and args.limit <= 0:
        raise ValueError("--limit must be positive")

    provider_config = _provider_config(args)
    strategy_params, strategy_overrides = (
        {} if path is None else read_json_file(option, path)
        for option, path in (
            ("--strategy-params", args.strategy_params),
            ("--strategy-overrides", args.strategy_overrides),
        )
    )
    provider = create_provider(args.provider, args.venue, config=provider_config)
    try:
        listing = await provider.resolve_market(args.symbol)
        said = _said_facts(args, listing.instrument)
        facts = cast(dict[str, JsonValue], said.get("syminfo", said))
        for misread in misread_facts(facts):
            print(f"warning: {misread}", file=sys.stderr)
        coins = listing.instrument.asset_class is AssetClass.CRYPTO
        instrument = replace(
            listing.instrument,
            timezone=str(facts.get("timezone") or listing.instrument.timezone),
            session=str(facts.get("session") or listing.instrument.session),
        )
        provider_start_ms = warmup_request_start_ms(args.start, args.timeframe, args.warmup_bars)
        request_limit = None if args.limit is None else args.limit + args.warmup_bars
        request = BarRequest(
            instrument,
            args.timeframe,
            provider_start_ms,
            args.end,
            limit=request_limit,
        )
        final_until_ms = await _until_final(provider, request)
        fetched_bars = list(await provider.fetch_bars(request))
        provider_name = provider.name
    finally:
        await provider.close()
    if not fetched_bars:
        raise RuntimeError("provider returned no confirmed bars for the requested interval")
    requested_bars = [bar for bar in fetched_bars if bar.timestamp_ms >= args.start]
    if not requested_bars:
        raise RuntimeError("provider returned no confirmed bars at or after --start")
    coverage: BarCoverage | None = None
    warning: str | None = None
    timeframe_ms = _timeframe_ms(args.timeframe)
    if timeframe_ms is not None:
        coverage = bar_coverage(
            requested_bars,
            timeframe_ms=timeframe_ms,
            start_ms=args.start,
            end_ms=final_until_ms,
            cut_by_limit=len(fetched_bars) == request_limit,
            # Only a market of coins, or hours that somebody has named so, know no weekend.
            closes=facts.get("session", "24x7" if coins else None) != "24x7",
        )
    if coverage is not None and coverage.warning:
        # Said before the engine starts: a run can take minutes, and it can fail.
        warning = f"{provider_name} {instrument.symbol} {args.timeframe}: {coverage.warning}"
        print(f"warning: {warning}", file=sys.stderr)
    warmup_candidates = [bar for bar in fetched_bars if bar.timestamp_ms < args.start]
    warmup = warmup_candidates[-args.warmup_bars :] if args.warmup_bars else []
    bars = [*warmup, *requested_bars]
    record = market_record(instrument, said)
    if words := step_warning(record, bars, instrument.symbol):
        print(f"warning: {words}", file=sys.stderr)

    engine_timeframe = args.engine_timeframe or source_timeframe_to_pine(args.timeframe)
    options = BacktestOptions(
        input_timeframe=engine_timeframe,
        script_timeframe=args.script_timeframe or engine_timeframe,
        bar_magnifier=args.bar_magnifier,
        magnifier_samples=args.magnifier_samples,
        trace_enabled=args.trace,
        chart_timezone=instrument.timezone,
        trade_start_time_ms=args.start if args.warmup_bars else None,
    )
    pine_path = args.pine.expanduser().resolve()
    if not pine_path.is_file():
        raise FileNotFoundError(f"PineScript file not found: {pine_path}")
    try:
        pine_source = read_editor_text(pine_path)
    except (OSError, ValueError) as exc:
        raise ValueError(f"--pine {args.pine}: {exc}") from None
    if words := currency_warning(record, pine_source):
        print(f"warning: {words}", file=sys.stderr)
    server_url = args.server_url or os.environ.get("PINEFORGE_SERVER_URL")
    if server_url:
        api_key = os.environ.get(args.server_api_key_env) if args.server_api_key_env else None
        client = FastApiBacktestClient(
            server_url,
            timeout_seconds=args.execution_timeout + 30,
            api_key=api_key,
        )
        container = await asyncio.to_thread(
            client.run,
            pine_source,
            bars,
            instrument=instrument,
            source=provider_name,
            options=options,
            strategy_params=strategy_params,
            strategy_overrides=strategy_overrides,
            syminfo=said,
        )
    else:
        runtime = DockerBacktestRuntime(
            image=args.runtime_image,
            pull_policy=args.pull_policy,
            timeout_seconds=args.execution_timeout,
        )
        try:
            container = await asyncio.to_thread(
                runtime.run,
                pine_source,
                bars,
                instrument=instrument,
                source=provider_name,
                options=options,
                strategy_params=strategy_params,
                strategy_overrides=strategy_overrides,
                syminfo=said,
            )
        except asyncio.CancelledError:
            # Ctrl-C. Docker hands it on, but the container doesn't heed it, and the thread waits.
            runtime.stop()
            raise
    required_sections = ("runtime", "backtest")
    if any(section not in container for section in required_sections):
        raise RuntimeError("Docker report is missing a required section")
    for words in run_warnings(cast(dict[str, object], container["backtest"])):
        print(f"warning: {words}", file=sys.stderr)
    return {
        "schema_version": 1,
        "request_id": cast(JsonValue, container.get("request_id")),
        "provider": {
            "name": provider_name,
            "adapter": args.provider,
            "venue": args.venue,
            "source_timeframe": args.timeframe,
            "market": _market_payload(listing),
        },
        "data": {
            "requested_start_ms": args.start,
            "requested_end_ms": args.end,
            "provider_start_ms": provider_start_ms,
            "first_bar_ms": bars[0].timestamp_ms,
            "last_bar_ms": bars[-1].timestamp_ms,
            "bars": len(bars),
            "requested_bars": len(requested_bars),
            "longest_gap_bars": coverage.longest_gap_bars if coverage else None,
            "longest_gap_after_ms": coverage.longest_gap_after_ms if coverage else None,
            "warning": warning,
            "warmup_bars_requested": args.warmup_bars,
            "warmup_bars_loaded": len(warmup),
            "trade_start_time_ms": options.trade_start_time_ms,
            "syminfo": record["syminfo"],
        },
        "strategy": {
            "pine": str(pine_path),
            "input_timeframe": engine_timeframe,
            "script_timeframe": options.script_timeframe,
        },
        "runtime": cast(JsonValue, container["runtime"]),
        "backtest": cast(JsonValue, container["backtest"]),
    }


def _older_report(path: Path) -> bool:
    """An explicit --overwrite can replace a file that isn't a report."""
    if not path.is_file():
        return False
    try:
        with path.open("rb") as stream:
            return stream.read(max(map(len, _REPORT))).startswith(_REPORT)
    except OSError:
        # A write-only destination has no recognizable report.
        return False


def _finite_amount(value: JsonValue) -> TypeGuard[int | float]:
    # JSON integers can be too large even for conversion to a float.
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and abs(value) <= sys.float_info.max
    )


def _say_result(path: Path, payload: dict[str, JsonValue]) -> None:
    """Use the same net amount, including open-position entry fees, for both figures."""
    backtest = payload.get("backtest")
    match backtest:
        case {"summary": {"total_trades": count, "net_pnl": net}}:
            if type(count) is not int or not _finite_amount(net):
                return
        case _:
            return

    percentage = ""
    match backtest:
        case {"fingerprint": {"provenance": {"strategy": {"initial_capital": capital}}}}:
            if _finite_amount(capital) and capital > 0:
                pct = net / capital * 100
                if isfinite(pct):
                    percentage = f" ({pct:.1f} %)"
    trades = "trade" if count == 1 else "trades"
    span = ""
    match payload.get("data"):
        case {"requested_bars": bars, "last_bar_ms": last} if (
            type(bars) is int and bars > 0 and type(last) is int and 0 <= last < 253_402_300_800_000
        ):
            span = f" {_bars(bars)}, to {_clock(last)} (UTC, the last bar's beginning)."
    print(f"{path}: {count:,} {trades}, net profit {net:,.2f}{percentage}.{span}")


def main(argv: list[str] | None = None) -> int:
    rendered = None
    try:
        parser = build_parser()
        args = parser.parse_args(argv)
        if args.output is not None:
            named = [
                args.pine, args.provider_config, args.strategy_params, args.strategy_overrides,
                args.syminfo,
            ]
            look = partial(
                look_at_output,
                args.output,
                program=parser.prog,
                begins=_REPORT,
                reads=[*filter(None, named), *files_named(_provider_config(args))],
                overwrite=args.overwrite,
            )
            look()
        with warnings.catch_warnings():
            # run_harness says the same for every provider, in one line and in the report.
            warnings.simplefilter("ignore", IncompleteBarsWarning)
            warnings.showwarning = _one_line
            payload = asyncio.run(run_harness(args))
        rendered = json.dumps(
            payload,
            indent=2 if args.pretty else None,
            sort_keys=args.pretty,
            allow_nan=False,
        )
        if args.output is None:
            print(rendered)
        else:
            look()  # a run takes its time, and somebody's file may have come since
            replaced = _older_report(args.output)
            args.output.write_text(f"{rendered}\n", encoding="utf-8")
            if replaced:
                print("Your older report of this name was replaced.")
            _say_result(args.output, payload)
        return 0
    except KeyboardInterrupt as error:
        print("stopped." if rendered else "stopped. No report was written.", file=sys.stderr)
        quiet_interrupt(error)
        raise
    except Exception as exc:
        if rendered is not None and args.output is not None:
            print(rendered)  # the run is done: its report isn't lost
        print(f"error: {exc}", file=sys.stderr)
        return 2 if isinstance(exc, OutputRefused) else 1


if __name__ == "__main__":
    raise SystemExit(main())
