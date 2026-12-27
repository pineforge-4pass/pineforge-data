"""What a run is told of its market: what the source knows, what a person says, and what is left."""

from __future__ import annotations

import codecs
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from difflib import get_close_matches
from pathlib import Path
from typing import cast

from .backtest import JsonValue
from .models import AssetClass, Bar, Instrument
from .price_check.hours import read_session

# One of these says the price step, one of those the size step: what a person names counts alone.
_PRICE_STEP = ("mintick", "pricescale", "minmove", "variable_tick_size")
_SIZE_STEP = ("mincontract", "qty_step")
# The facts that a run counts with. A script can read any other name out of the file, too.
_NAMES = (
    *_PRICE_STEP, *_SIZE_STEP, "type", "pointvalue", "currency", "basecurrency", "currency_rates",
    "timezone", "session", "session_kind", "session_holidays", "session_corrections",
    "regular_hours", "regular_day", "extended_hours", "closing_prints", "series_origin_ms",
)
# What people call them elsewhere.
_CALLED = {
    "holidays": "session_holidays", "corrections": "session_corrections", "hours": "session",
    "trading_hours": "session", "tz": "timezone", "kind": "type", "tick_size": "mintick",
    "ticksize": "mintick", "price_step": "mintick", "lot_size": "mincontract",
    "size_step": "mincontract", "step_size": "mincontract",
}
_HOW = (
    "https://pineforge-4pass.github.io/pineforge-data/backtesting/"
    "#what-the-run-knows-of-your-market"
)
# What a run counts with if nobody names the price step.
DEFAULT_PRICE_STEP = 0.01
# One for one is right between these, but for a small part of a percent.
_DOLLARS = {"USD", "USDT", "USDC", "FDUSD", "BUSD", "TUSD", "DAI"}
# So many warnings of a run stand on the screen; the report has them all.
_MOST_LINES = 12


def known_facts(instrument: Instrument) -> dict[str, JsonValue]:
    """The facts that a market's own source has told, by their names in a market file."""

    facts: dict[str, JsonValue] = {}
    if instrument.asset_class is AssetClass.CRYPTO:
        # Every market of a crypto exchange is of this kind, a perpetual contract, too.
        facts["type"] = "crypto"
        if instrument.quote:
            facts["currency"] = instrument.quote
        if instrument.base:
            facts["basecurrency"] = instrument.base
        if instrument.contract is None or instrument.contract.linear is True:
            facts["pointvalue"] = 1
    if instrument.price_step is not None:
        facts["mintick"] = instrument.price_step
    if instrument.size_step is not None:
        facts["mincontract"] = instrument.size_step
    return facts


def market_record(
    instrument: Instrument, said: Mapping[str, JsonValue] | None = None
) -> dict[str, JsonValue]:
    """The market file of a run. ``said`` counts over the source; ``None`` takes a fact out."""

    whole = dict(said or {})
    inner: JsonValue = whole
    if "syminfo" in whole:
        inner = whole.pop("syminfo")
    else:
        whole = {}
    if not isinstance(inner, dict):
        raise ValueError("syminfo must be an object with market facts")
    facts: dict[str, JsonValue] = {
        "ticker": instrument.symbol,
        "timezone": instrument.timezone,
        "session": instrument.session,
        **known_facts(instrument),
    }
    for names in (_PRICE_STEP, _SIZE_STEP):
        if any(inner.get(name) is not None for name in names):
            for name in names:
                facts.pop(name, None)
    facts.update(inner)
    return {**whole, "syminfo": {name: value for name, value in facts.items() if value is not None}}


def read_editor_text(path: Path) -> str:
    """Read a script or settings once, including non-seekable inputs, with universal newlines."""
    data = path.read_bytes()
    marked = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    text = data.decode("utf-16" if marked else "utf-8-sig")
    if "\0" in text:
        raise ValueError("expected UTF-8 or UTF-16 with a byte order mark")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def read_json_file(option: str, path: Path, holds: str = "options") -> dict[str, JsonValue]:
    """The JSON object in a file that an option names. Each fault names the option and the file."""

    try:
        value = json.loads(read_editor_text(path))
    except OSError as exc:
        if str(path).lstrip().startswith("{"):
            raise ValueError(  # without a word of what was typed: it can hold a key
                f"{option} takes the name of a file. Write what stands between the quotes into "
                f"one, such as options.json, and say {option} options.json"
            ) from None
        raise ValueError(f"{option} {path}: {exc.strerror or exc}") from None
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{option} {path} isn't a JSON file: {exc}") from None
    if not isinstance(value, dict):
        raise ValueError(f"{option} {path}: expected an object with {holds}")
    return cast(dict[str, JsonValue], value)


def read_market_file(path: Path) -> dict[str, JsonValue]:
    """A market file as the image takes it. Its facts are checked by the run, not here."""

    value = read_json_file("--syminfo", path, "market facts")
    if not isinstance(value.get("syminfo", {}), dict):
        raise ValueError(f"--syminfo {path}: expected an object with market facts")
    return value


def misread_facts(facts: Mapping[str, JsonValue]) -> list[str]:
    """A sentence for each name that is nearly one of a fact, and for hours that aren't any."""

    lines = []
    for name in facts:
        called = _CALLED.get(name.lower())
        near = [called] if called else get_close_matches(name.lower(), _NAMES, 1, 0.8)
        if name not in _NAMES and near and facts.get(near[0]) is None:
            lines.append(
                f"the file of --syminfo names {name}, which the run doesn't count with. "
                f"Is {near[0]} meant?"
            )
    hours = facts.get("session")
    if isinstance(hours, str) and hours and read_session(hours) is None:
        lines.append(
            f"the hours {hours} aren't written like 0930-1600:23456, with the weekdays from 1 for "
            "Sunday to 7 for Saturday"
        )
    return lines


def _price_step(facts: Mapping[str, JsonValue]) -> float | None:
    """The one price step of these facts, or ``None`` if it isn't told or changes with the price."""

    step, scale, move = facts.get("mintick"), facts.get("pricescale"), facts.get("minmove")
    if facts.get("variable_tick_size") is not None:
        return None
    if isinstance(step, int | float) and step > 0:
        return float(step)
    if isinstance(scale, int | float) and isinstance(move, int | float) and scale > 0 < move:
        return move / scale
    return None


def _beside_step(bars: Iterable[Bar], step: float) -> tuple[int, int]:
    """How many prices don't lie on the step, and of how many."""

    beside = count = 0
    for bar in bars:
        for price in (bar.open, bar.close):
            steps = price / step
            count += 1
            beside += abs(steps - round(steps)) > max(1e-6, steps * 1e-9)
    return beside, count


def step_warning(record: Mapping[str, JsonValue], bars: Sequence[Bar], symbol: str) -> str | None:
    """A sentence if the run counts in a price step that nobody named, or that the prices deny."""

    facts = cast(Mapping[str, JsonValue], record["syminfo"])
    step = _price_step(facts)
    told = step is not None or facts.get("variable_tick_size") is not None
    if told and step is None:
        return None
    beside, count = _beside_step(bars, step or DEFAULT_PRICE_STEP)
    if not told:
        words = (
            f"the price step of {symbol} isn't known, so the run counts in steps of "
            f"{DEFAULT_PRICE_STEP:g}"
        )
        if beside:
            words += (
                f". {beside} of {count} opening and closing prices don't lie on such a step: "
                "trades there are at other prices than yours, or missing"
            )
        return (
            f"{words}. Your exchange or broker names it: 0.01 for most US shares, 0.00001 for most "
            f"currency pairs. How to say it with --syminfo: {_HOW}"
        )
    if beside:
        return (
            f"{beside} of {count} opening and closing prices of {symbol} don't lie on its price "
            f"step of {step:g}: the run rounds them to it. If the step was a finer one then, name "
            "it as mintick in a file with --syminfo"
        )
    return None


def currency_warning(record: Mapping[str, JsonValue], script: str) -> str | None:
    """A sentence if the script counts in another currency than the prices, and no rate is named."""

    facts = cast(Mapping[str, JsonValue], record["syminfo"])
    market = facts.get("currency")
    # strategy() takes a constant alone here, so its text says it. A comment or a string doesn't.
    code = re.sub(r"""("(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')|//.*""", " ", script)
    said = re.search(r"\bcurrency\s*=\s*currency\.([A-Z]{3,})\b", code)
    if said is None or not isinstance(market, str) or facts.get("currency_rates"):
        return None
    if said[1] in ("NONE", market) or {said[1], market} <= _DOLLARS:
        return None
    return (
        f"the script counts in {said[1]} and the prices are in {market}: the run counts one for "
        "one. Name the rates as currency_rates in a file for --syminfo, or leave currency out of "
        "strategy()"
    )


def _named(facts: object) -> str:
    if not isinstance(facts, Mapping):
        return ""
    return ", ".join(f"{name} {value}" for name, value in facts.items())


def run_warnings(report: Mapping[str, object]) -> list[str]:
    """What a run says of itself, one line each: it stands in the report's diagnostics as well."""

    diagnostics = report.get("diagnostics")
    warnings = diagnostics.get("warnings") if isinstance(diagnostics, Mapping) else None
    lines = []
    for one in warnings if isinstance(warnings, list) else []:
        if not isinstance(one, Mapping):
            continue
        code = one.get("code")
        args = one.get("args")
        args = args if isinstance(args, Mapping) else {}
        if code == "symbol_facts_by_default" and _named(args.get("facts")):
            taken = _named(args["facts"])
            words = f"nobody named these facts of the market, so the run took {taken}"
            unnamed = cast(dict[str, object], args["facts"]).keys()
            if "session" in unnamed:
                where = "UTC" if "timezone" in unnamed else "in the market's time zone"
                words += (
                    f". Its days, weeks and months are cut at midnight {where} then, which is "
                    "wrong for a share and for a currency pair"
                )
            elif "timezone" in unnamed:
                words += (
                    ". The trading hours are read as UTC then, so days, weeks and months can begin "
                    "at a wrong hour"
                )
        elif code == "quantity_step_missing":
            words = "the smallest order size isn't known, so sizes keep six digits"
        elif code == "request_ended_next_day" and "days" in args and "first_day" in args:
            words = (
                "where the market closed early, a requested day shows its value only with the next "
                f"trading day's first bar (days: {args['days']}, the first one "
                f"{args['first_day']}). Name the market's kind (type) and its short days "
                "(session_corrections) in a file with --syminfo"
            )
        elif isinstance(args.get("hint"), str):
            words = str(args["hint"])
        else:
            words = json.dumps(args, ensure_ascii=False, separators=(", ", ": "))
        lines.append(f"{words[:500]} ({code})")
    if len(lines) > _MOST_LINES:
        more = len(lines) - _MOST_LINES
        lines[_MOST_LINES:] = [f"and {more} more, in the report under backtest.diagnostics"]
    return lines
