"""Download years of candles of one market into one price file."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from secrets import token_hex
from time import monotonic, time_ns
from typing import Any

from ..fetch import FetchError, house, houses
from ..fetch._house import House, _step
from ._output import quiet_interrupt

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MILLISECOND = timedelta(milliseconds=1)
_UNITS = {"s": 1_000, "m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}
_PLACES = 10  # So many holes stand in the text; --json has them all.
_NAMES = 200


class Refused(ValueError):
    """The command was used in a way that can't be done. Nothing was asked and nothing written."""


def _say(text: str, *, error: bool = False) -> None:
    """Keep redirected output readable on consoles with a limited alphabet."""
    stream = sys.stderr if error else sys.stdout
    try:
        print(text, file=stream)
    except UnicodeEncodeError:
        encoding = stream.encoding or "ascii"
        print(text.encode(encoding, "backslashreplace").decode(encoding), file=stream)


def _compiled() -> Any:
    """The compiled downloader. Importing it fails with a sentence where it isn't installed."""

    return import_module("pineforge_data._core")


def _now() -> int:
    return time_ns() // 1_000_000


def _moment(text: str) -> int:
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a day such as 2021-01-31") from None
    if stamp.tzinfo is None:
        if stamp.time() != stamp.min.time() or len(text) > 10:
            raise argparse.ArgumentTypeError(
                "expected a day such as 2021-01-31; a time needs its zone: 2021-01-31T08:00Z"
            )
        stamp = stamp.replace(tzinfo=UTC)
    return (stamp - _EPOCH) // _MILLISECOND


def _clock(ms: int) -> str:
    stamp = _EPOCH + ms * _MILLISECOND
    precision = "milliseconds" if ms % 1000 else "seconds" if stamp.second else "minutes"
    return stamp.replace(tzinfo=None).isoformat(" ", timespec=precision)


def _span(first: int, count: int, step: int) -> str:
    """The beginnings of the first and the last of these bars."""

    begins, ends = _clock(first), _clock(first + (count - 1) * step)
    if count == 1:
        return begins
    return f"{begins} to {ends[11:] if ends[:10] == begins[:10] else ends}"


def _bars(count: int) -> str:
    return f"{count:,} bar{'' if count == 1 else 's'}"


def build_parser() -> argparse.ArgumentParser:
    exchanges = ", ".join(house(name).describe()["title"] for name in houses())
    parser = argparse.ArgumentParser(
        description=(
            f"Download a market's candles into one price file. Exchanges: {exchanges}. "
            "Start the same command again after a stop, and it goes on where it was."
        ),
        epilog="example: pineforge-fetch BINANCE:BTCUSDT.P 1m 2021-01-01 2026-01-01 -o btc.csv",
    )
    parser.add_argument(
        "market", nargs="?",
        help=f"exchange and market as a TradingView chart names them; {', '.join(houses())}",
    )
    parser.add_argument("size", nargs="?", help="size of a bar, such as 1m, 4h or 1d")
    parser.add_argument("start", nargs="?", type=_moment, help="first day, such as 2021-01-01, UTC")
    parser.add_argument(
        "end", nargs="?", type=_moment,
        help="the day behind the last one; without it everything up to the last finished bar",
    )
    parser.add_argument("-o", "--output", type=Path, metavar="FILE", help="price file to write")
    parser.add_argument(
        "--market-file", type=Path, metavar="FILE",
        help="also write the market's price step and size step, for pineforge-backtest --syminfo",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--overwrite", action="store_true", help="replace files of these names that are there"
    )
    mode.add_argument(
        "--append", action="store_true",
        help="add what is new to the end of the file; if there is none yet, load it whole",
    )
    parser.add_argument("--json", action="store_true", help="print the result as one line of JSON")
    parser.add_argument(
        "--markets", metavar="EXCHANGE[:TEXT]", help="list the markets whose name has this text"
    )
    return parser


def _named(text: str) -> tuple[str, str]:
    name, colon, market = text.partition(":")
    if not colon or not name or not market:
        raise Refused(f"{text}: expected a market such as BINANCE:BTCUSDT.P")
    return name.upper(), market


def _size(text: str, sizes: Mapping[str, int], venue: str, source: House, market: str) -> str:
    """The exchange's own name of a size, also for what a chart calls it: 5, 240, D."""

    perpetual = market.upper().endswith(".P")
    if text in sizes and not (perpetual and source.spot_only(text)):
        return text
    choices = ", ".join(source.size_label(size) for size in sizes)
    message = f"pineforge-fetch has no bars of {text} at {venue}. It has {choices}"
    # A capital M alone is a month on a chart, and a month has no fixed length.
    if text and (match := re.fullmatch(r"(\d*)([smhdwSHDW]?)", text)):
        try:
            count = int(match[1] or 1)
        except ValueError:  # More digits than Python can convert.
            raise Refused(message) from None
        unit = match[2].lower() or "m"
        length = count * _UNITS[unit]
        for name, step in sorted(sizes.items(), key=lambda item: item[1], reverse=True):
            if perpetual and source.spot_only(name):
                continue
            if step == length:
                return name
            if 0 < length < 2**63 and length % step == 0:
                suffix = {"m": "", "h": "h"}.get(unit, unit.upper())
                message += (
                    f". Load {name} and let the backtest make them: --timeframe {name} "
                    f"--script-timeframe {count}{suffix}"
                )
                break
    raise Refused(message)


def _whole_bars(
    start: int, end: int | None, facts: Mapping[str, Any], size: str
) -> tuple[int, int | None]:
    """The days cut to whole bars. An end that is left out stays so.

    Whether a day has come yet is the exchange's clock to say, not this computer's.
    """

    if end is not None and end <= start:
        raise Refused(
            "the second day has to come after the first. "
            "That day itself is not in the file any more"
        )
    step, anchor = facts["sizes"][size], facts.get("anchor_ms", {}).get(size, 0)
    first = start + (anchor - start) % step
    last = None if end is None else end - (end - anchor) % step
    if last is not None and first >= last:
        raise Refused(f"no whole bar of {size} lies between these days")
    return first, last


class _Progress:
    """How far it is: one line that renews itself, or a line now and then for a log."""

    def __init__(self, start: int, end: int, *, show_resume: bool, silent: bool = False) -> None:
        self.start, self.end, self.begun = start, end, monotonic()
        self.silent = silent
        self.show_resume = show_resume and not silent
        self.said = self.begun - 10
        self.found: tuple[float, float] | None = None  # When it first spoke, and how far it was.
        self.live = sys.stderr.isatty()
        # How long the line on the screen is. Blanks take it away: the older
        # console of Windows shows the code that clears a line as letters.
        self.wide = 0

    def resumed(self, bars: int, last_ms: int) -> None:
        if self.show_resume:
            verb = "is" if bars == 1 else "are"
            _say(
                f"{_bars(bars)} {verb} here already, up to {_clock(last_ms)} (UTC). "
                "Going on from there.",
                error=True,
            )

    def __call__(self, step: Mapping[str, Any]) -> None:
        if self.silent:
            return
        now = monotonic()
        if now - self.said < (0.2 if self.live else 10):
            return
        self.said = now
        words = f"{_clock(step['next_ms'])[:10]}: {_bars(step['bars'])}"
        # The exchange can shorten either end of the requested span.
        start = step.get("asked_from_ms", self.start)
        stop = step.get("stop_ms", self.end)
        if stop > start:
            share = min(1.0, max(0.0, (step["next_ms"] - start) / (stop - start)))
            percent = round(share * 100)
            words += f", {percent} %"
            self.found = self.found or (now, share)
            since, had = now - self.found[0], share - self.found[1]
            if percent < 99 and had > 0 and since >= 15:
                left = since * (1 - share) / had / 60
                words += f", about {left:.0f} minutes left" if left >= 1.5 else ", a minute left"
        print(f"\r{words.ljust(self.wide)}" if self.live else words, end="" if self.live else "\n",
              file=sys.stderr, flush=True)
        self.wide = len(words)

    def close(self) -> None:
        if self.live and self.said >= self.begun:
            print(f"\r{' ' * self.wide}\r", end="", file=sys.stderr, flush=True)


def _mended(runs: Sequence[Sequence[Any]], venue: str) -> list[str]:
    """By day: which bars the exchange has in two forms, and which of the two is in the file."""

    days: dict[str, dict[str, int]] = {}
    for first, _, count, source in runs:
        by = days.setdefault(_clock(first)[:10], {"interface": 0, "archive": 0})
        by[source] += count
    if not days:
        return []
    lines = [
        f"On {len(days):,} day{'' if len(days) == 1 else 's'} {venue}'s archive and its API "
        "differ. Of each bar the one with more volume is in the file:"
    ]
    for day, count in sorted(days.items())[:_PLACES]:
        parts = [
            f"{_bars(count[source])} from {words}"
            for source, words in (("interface", "the API"), ("archive", "the archive"))
            if count[source]
        ]
        lines.append(f"  {day}: {', '.join(parts)}")
    if (more := len(days) - _PLACES) > 0:
        lines.append(
            f"  and {more:,} day{'' if more == 1 else 's'} more; --json lists them all"
        )
    return lines


def _doubtful(
    runs: Sequence[Sequence[Any]], direct: int, venue: str, *, follows_report: bool,
) -> list[str]:
    thin: dict[str, int] = {}
    hours = 0
    for first, _, count, kind in runs:
        if kind == "thin":
            day = _clock(first)[:10]
            thin[day] = thin.get(day, 0) + count
        elif kind == "uncompared":
            hours += count
    lines: list[str] = []
    for day, count in sorted(thin.items())[:_PLACES]:
        start = "Even so, trades" if follows_report or lines else "Trades"
        lines.append(
            f"{start} can be missing on {day}: {_bars(count)} there "
            f"{'lies' if count == 1 else 'lie'} in an hour for which {venue}'s own hourly bar "
            "has more volume."
        )
    if len(thin) > _PLACES:
        lines.append(f"  and {len(thin) - _PLACES:,} more; --json lists them all")
    if hours:
        unit = "hour" if hours == 1 else "hours"
        lines.append(f"{hours:,} {unit} couldn't be compared with {venue}'s hours.")
    if direct:
        source = (
            "it is as the archive has it" if direct == 1 else "they are as the archive has them"
        )
        lines.append(
            f"{_bars(direct)} couldn't be compared, {venue}'s API has none there; {source}."
        )
    return lines


def _report(
    result: Mapping[str, Any], facts: Mapping[str, Any], size: str, *, whole: bool = True,
) -> list[str]:
    """What lies in the file, what doesn't, and what one has to know of it.

    Not `whole`: only the end was loaded, so nothing is said of the rest."""

    step = facts["sizes"][size]
    venue = facts.get("title", facts["name"])
    first = result["first_ms"]
    holes = [gap for gap in result["gaps"] if gap["kind"] != "outside"]
    outside = [gap for gap in result["gaps"] if gap["kind"] == "outside"]
    lines = []
    if first is not None and holes and holes[0]["b"] == first:
        holes = holes[1:]
        lines.append(
            f"{venue}'s first bar in this span is of {_clock(first)} (UTC). "
            "There is nothing before it."
        )
    outside_count = 0
    for gap in outside:
        outside_count += gap["count"]
        if gap["a"] == result.get("stop_ms"):
            count = gap["count"]
            where = _span(gap["a"], count, step)
            subject = f"{_bars(count)} lie{'s' if count == 1 else ''}"
            lines.append(f"{subject} after {venue}'s last bar of this market: {where}.")
        else:
            # The search can stop at midnight on the first trading day.
            began = first if first is not None else gap["b"]
            outside_count += (began - gap["b"]) // step
            opening = (
                f"The market began at {venue} on {_clock(began)} (UTC); "
                "there is nothing before it."
            )
            if facts["name"] == "BINANCE":
                opening += (
                    " An earlier listing under the same name, if there was one, isn't in the file."
                )
            lines.append(opening)
    if facts["quiet"]:
        count = result["missing_bars"] - outside_count
        unit = "minute" if step == 60_000 else "interval"
        if count:
            lines.append(f"{count:,} {unit}{' has' if count == 1 else 's have'} no bar.")
    elif holes:
        count = sum(gap["count"] for gap in holes)
        lines.append(
            f"{_bars(count)} {'is' if count == 1 else 'are'} missing in {len(holes):,} "
            f"place{'' if len(holes) == 1 else 's'}. "
            "The exchange was asked twice and has none there:"
        )
        lines += [
            f"  {_span(gap['a'], gap['count'], step)}, {_bars(gap['count'])}"
            for gap in holes[:_PLACES]
        ]
        if len(holes) > _PLACES:
            lines.append(f"  and {len(holes) - _PLACES:,} places more; --json lists them all")
    doubtful = result.get("doubtful", ())
    if whole and not lines and not any(kind == "thin" for _, _, _, kind in doubtful):
        lines.append("Nothing is missing.")
    lines += _mended(result.get("mended", ()), venue)
    lines += _doubtful(
        doubtful, result.get("uncompared_bars", 0), venue, follows_report=bool(lines)
    )
    if runs := result.get("empty_runs"):
        lines.append(
            "A market that trades all the time stands still here, by the exchange's own bars:"
        )
        lines += [f"  {_span(a, count, step)}, {_bars(count)}" for a, count in runs[:_PLACES]]
        if len(runs) > _PLACES:
            lines.append(f"  and {len(runs) - _PLACES:,} places more; --json lists them all")
        now = _now()
        if any(0 <= now - (a + (count - 1) * step) <= 3 * _UNITS["d"] for a, count in runs):
            lines.append(
                "Exchanges fill such a place later, if they have trades for it. Download recent "
                "days once more tomorrow."
            )
    if result["volume_unit"] == "contracts":
        lines.append("The volume counts contracts, not coins.")
    return [*lines, *result["notes"]]


def _market_facts(result: Mapping[str, Any]) -> dict[str, object]:
    """The market file of a backtest. The steps come as the exchange writes them."""

    def step(field: str) -> float:
        value = float(result[field])
        if not math.isfinite(value) or value <= 0:
            label = field.replace("_", " ")
            raise Refused(f"the {label} can't be written as a finite positive number.")
        return value

    market = result["market"]
    facts: dict[str, object] = {
        "ticker": market["tv"], "type": "crypto", "timezone": "UTC", "session": "24x7",
        "currency": market["quote"], "basecurrency": market["base"],
        "mintick": step("price_step"),
    }
    if result["volume_unit"] == "base":
        facts["mincontract"] = step("size_step")
        facts["pointvalue"] = 1
    return facts


def _catalogue_facts(
    rows: Sequence[Mapping[str, Any]], market: str, size: str,
) -> dict[str, object]:
    """Like the downloader, prefer exact chart names to native IDs, ignoring ASCII case."""

    wanted = market.encode().lower()
    charts: list[Mapping[str, Any]] = []
    native: list[Mapping[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping) or not all(
            isinstance(row.get(k), str) and row[k].strip() for k in ("tv", "id")
        ):
            raise Refused("missing market name in the list")
        if row["tv"].encode().lower() == wanted:
            charts.append(row)
        if row["id"].encode().lower() == wanted:
            native.append(row)
    # A region restriction may hide another chart with the same native ID.
    if not charts and rows and rows[-1].get("region"):
        raise Refused(rows[-1]["region"])
    matches = charts or native
    if not matches:
        raise Refused(f"unknown market '{market}'")
    if len(matches) != 1:
        raise Refused(f"ambiguous market '{market}'")
    listing = matches[0]
    if "fault" in listing:
        raise Refused(f"{listing['tv']}: {listing['fault']}")
    kind = "perpetual" if listing["tv"].upper().endswith(".P") else "spot"
    currencies = listing.get("base"), listing.get("quote")
    if (
        listing.get("kind") != kind or listing.get("volume_unit") not in ("base", "contracts")
        or not all(isinstance(value, str) and value.strip() for value in currencies)
    ):
        raise Refused(f"invalid market listing for '{market}'")
    sizes = listing.get("sizes", [size])
    if not isinstance(sizes, list) or size not in sizes:
        raise Refused(f"{size} is unavailable for {listing['tv']}")
    return _market_facts({
        "market": listing, "volume_unit": listing["volume_unit"],
        "price_step": _step(listing.get("price_step")),
        "size_step": _step(listing.get("size_step")),
    })


def _one_name(prices: Path, market: Path) -> bool:
    """Whether the market file would lie in the place of the prices or of what waits beside them.

    A folder can be spelled in several ways, and many disks don't tell capital letters apart.
    """

    if os.path.exists(prices) and os.path.exists(market) and prices.samefile(market):
        return True
    name, other = prices.name.casefold(), market.name.casefold()
    beside = (
        name, f"{name}.fetching", f"{name}.fetching.json", f"{name}.fetching.lock",
        f".{name}.fetching.json.new",
    )
    return other in beside and prices.parent.samefile(market.parent)


def _refuse_file(path: Path, overwrite: bool) -> None:
    if os.path.islink(path) or (os.path.lexists(path) and not os.path.isfile(path)):
        raise Refused(f"{path} isn't an ordinary file. Name another one.")
    if not overwrite and os.path.exists(path):
        raise Refused(f"{path} is there already. Name another file, or add --overwrite.")


def _existing_market(path: Path, market: str) -> dict[str, Any] | None:
    """Accept only the two small market-file shapes this command writes."""
    if not path.exists():
        return None

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        if len(dict(pairs)) != len(pairs):
            raise ValueError
        return dict(pairs)

    try:
        with path.open("rb") as stream:
            data = stream.read(65537)
            if len(data) > 65536:
                raise ValueError
        old = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
        fields = {"ticker", "type", "timezone", "session", "currency", "basecurrency", "mintick"}
        shapes = (fields, fields | {"mincontract", "pointvalue"})
        if not isinstance(old, dict) or set(old) not in shapes:
            raise ValueError
        # The market may be typed in small letters or by the exchange's own name. Whether
        # this is its file is known behind the download, from the exchange's list.
        names = ("ticker", "currency", "basecurrency")
        if (old["type"] != "crypto" or old["timezone"] != "UTC"
                or old["session"] != "24x7" or old.get("pointvalue", 1) != 1
                or not all(isinstance(old[k], str) and old[k] for k in names)):
            raise ValueError
        for key in ("mintick", "mincontract", "pointvalue"):
            value = old.get(key, 1)
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError
        return old
    except (ValueError, RecursionError, OverflowError):
        why = f"{path} isn't a matching market file for {market}. Name another one."
        raise Refused(why) from None


def _write_market(path: Path, facts: Mapping[str, object], overwrite: bool) -> None:
    """Clean up failed writes. Without overwrite, keep a file that arrived in the meantime."""

    place = path.with_name(f"{token_hex(8)}.part") if overwrite else path
    file = place.open("x", encoding="utf-8")
    try:
        with file:
            file.write(json.dumps(facts, indent=2, allow_nan=False) + "\n")
        if overwrite:
            os.replace(place, path)
    except BaseException:
        place.unlink(missing_ok=True)
        raise


def _stays(output: str) -> str:
    """What to do with that which has come, if anything has."""

    part = f"{output}.fetching"
    if any(not os.path.isfile(p) or os.path.islink(p) for p in (part, part + ".json")):
        return ""
    return (
        f" What has come stays beside {output}. Start the same command again, and it goes on there."
    )


def _saved_command(words: str) -> str:
    def bound(ms: int | None) -> str:
        return "now" if ms is None else _clock(ms).removesuffix(" 00:00")

    try:
        request = json.loads(words.removeprefix("download started by "))["request"]
        start, end = bound(request["start_ms"]), bound(request["end_ms"])
        option = next((f" --{k}" for k in ("append", "overwrite") if request.get(k)), "")
        return f"{request['market']} {request['size']}, {start} to {end}{option}"
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return "the saved command cannot be read"


def _why(error: Any, output: str) -> str:
    """The compiled part's own sentence, without its key word in front."""

    kind, _, words = str(error).partition(": ")
    if error.code == "exists":
        return f"{output} is there already. Name another file, or add --overwrite."
    if kind == "conflict":
        return (
            f"another command has begun {output}: {_saved_command(words)}. "
            "Start that one again, or name another file."
        )
    if kind == "io" and (match := re.search(r" \(os error \d+\)", words)):
        return f"{output} can't be written: {words[:match.start()]}"
    return words if kind in ("lock", "io") else str(error).removeprefix("FetchError: ")


def _logged(args: argparse.Namespace) -> bool:
    """Whether a timer runs the daily line: nobody watches, and its words go into a log."""
    return bool(args.append) and not sys.stdout.isatty() and not sys.stderr.isatty()


def _when(logged: bool) -> str:
    """In a log every run says when it was; whoever sits in front of a screen knows it."""
    return f"{_clock(_now() // 60_000 * 60_000)} (UTC) " if logged else ""


def _error(words: str, stays: str = "", *, logged: bool = False) -> None:
    words = words.rstrip(".")
    # A trailing full stop can become part of a copied link.
    link = words.rpartition(" ")[2].startswith("https://")
    stop = "" if link or words.endswith(("?", "!")) else "."
    _say(f"{_when(logged)}error: {words}{stop}{stays}", error=True)


def _list_markets(core: Any, text: str) -> int:
    venue, _, query = text.partition(":")
    venue = venue.upper()
    try:
        source = house(venue)
        found = core.markets(source, query)
    except core.FetchError as error:
        _error(str(error).removeprefix("FetchError: "))
        return int(error.exit_code)
    for market in found[:_NAMES]:
        if "fault" in market:
            fault = market["fault"].rstrip(".")
            _say(f"{venue}:{market['tv']}  can't be downloaded: {fault}")
            continue
        kind, quote = market["kind"], market.get("quote")
        # OKX USD swaps may settle in USD or USDⓈ. The listing keeps only the quote.
        if kind == "perpetual" and quote and (venue, quote) != ("OKX", "USD"):
            kind += f" in {quote}"
        _say(
            f"{venue}:{market['tv']}  {kind}, price step {market['price_step']}, "
            f"size step {market['size_step']}"
        )
    if len(found) > _NAMES:
        print(f"and {len(found) - _NAMES:,} more; name more of it")
    if found and (region := found[-1].get("region")):
        sys.stdout.flush()
        _say(region, error=True)
    if not found:
        title = source.describe().get("title", venue)
        _say(f"{title} has no market with {query} in its name", error=True)
    return 0 if found else 1


def _download(core: Any, args: argparse.Namespace) -> int:
    if args.market is None or args.size is None or args.start is None:
        raise Refused(
            "a market, a size and a first day are needed, such as "
            "pineforge-fetch BINANCE:BTCUSDT.P 1m 2021-01-01"
        )
    venue, market = _named(args.market)
    source = house(venue)
    facts = source.describe()
    title = facts.get("title", venue)
    size = _size(args.size, facts["sizes"], title, source, market)
    start, end = _whole_bars(args.start, args.end, facts, size)
    alignment = ""
    if start != args.start:
        alignment = (
            f"note: bars of {size} begin on {_clock(start)} (UTC); the days before belong to a bar "
            "that began earlier"
        )
        if not args.append:
            _say(alignment, error=True)
    if args.output is None:
        days = "-".join(
            _clock(ms).removesuffix(" 00:00").replace(" ", "T").replace(":", "")
            for ms in (args.start, args.end) if ms is not None
        )
        name = re.sub(r"[^\w.]+", "-", market)
        args.output = Path(f"{venue}-{name}-{size}-{days}.csv")
    output = str(args.output)
    # A file published just before a stop still needs the downloader to finish its journal.
    journal = f"{output}.fetching.json"
    facts_only = (
        args.market_file is not None and not args.overwrite and not args.append
        and args.output.is_file() and not os.path.lexists(journal)
    )
    for path in (args.output, args.market_file):
        if path is None:
            continue
        if not os.path.isdir(path.parent):
            raise Refused(f"there is no folder '{path.parent}'")
        if facts_only and path == args.output:
            continue
        if not os.access(path.parent, os.W_OK | os.X_OK):
            raise Refused(f"{path} can't be written: Permission denied")
    _refuse_file(args.output, True)
    old = None
    if args.market_file is not None:
        if _one_name(args.output, args.market_file):
            raise Refused("the price file and the market file need two names")
        _refuse_file(args.market_file, args.overwrite or args.append)
        if args.append:
            old = _existing_market(args.market_file, market)
    request = {
        "market": f"{venue}:{market}", "size": size, "start_ms": start, "end_ms": end,
        "output": output, "overwrite": args.overwrite,
    }
    if args.append:
        request["append"] = True
    logged = _logged(args)
    progress = _Progress(start, _now() if end is None else end, show_resume=not args.json,
                         silent=logged)
    try:
        if facts_only:
            before = args.output.lstat()
            steps = _catalogue_facts(core.markets(source, market), market, size)
            after = args.output.lstat()
            if (
                not os.path.samestat(before, after) or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns or os.path.lexists(journal)
            ):
                raise Refused(f"{output} changed while the market list was being read")
            _refuse_file(args.output, True)
            if _one_name(args.output, args.market_file):
                raise Refused("the price file and the market file need two names")
            try:
                _write_market(args.market_file, steps, overwrite=False)
            except OSError as error:
                raise Refused(
                    f"{args.market_file} can't be written: {error.strerror or error}"
                ) from error
            _say(
                f"note: {output} is there already and stays as it is. "
                f"{args.market_file} was written. For new prices name another file, "
                "or add --overwrite.", error=True,
            )
            return 2
        result = core.fetch(request, source, progress)
    except KeyboardInterrupt:
        progress.close()
        raise
    except core.FetchError as error:
        progress.close()
        words = source.explain(error.code, _why(error, output), market)
        # A sentence that already says how to go on needs no second one.
        stays = "" if error.exit_code != 1 or "same command again" in words else _stays(output)
        _error(words, stays, logged=logged)
        return int(error.exit_code)
    progress.close()
    if args.append:
        needed = {"added", "changed", "bars", "first_ms", "last_ms", "sha256", "asked_from_ms"}
        if not needed.issubset(result):
            raise Refused("the downloader did not return a complete --append result")
    updating = args.append and result.get("append_start_ms") is not None
    changes: list[str] = []
    problem = ""
    if args.market_file is not None:
        try:
            if _one_name(args.output, args.market_file):
                raise Refused(f"{args.market_file} is another name of the same file.")
            _refuse_file(args.market_file, True)
            steps = _market_facts(result)
            if old is not None and (
                _existing_market(args.market_file, market) != old or old.keys() != steps.keys()
                or any(old[k] != steps[k] for k in old if k not in ("mintick", "mincontract"))
            ):
                raise Refused(
                    f"{args.market_file} has changed or belongs to another market. "
                    "Name another one."
                )
            # Old bars need the finest step that there was, and somebody can have
            # written it into the file by hand: a coarser one never takes its place.
            for key in ("mintick", "mincontract"):
                if old is not None and key in old and old[key] < steps[key]:
                    steps[key] = old[key]
            if old != steps:
                _write_market(args.market_file, steps, args.overwrite or old is not None)
                if old is not None:
                    for key, label in (("mintick", "price"), ("mincontract", "size")):
                        if old.get(key) != steps.get(key):
                            changes.append(
                                f"{args.market_file} has {title}'s new {label} step, "
                                f"{steps[key]} in place of {old[key]}."
                            )
        except Refused as refusal:
            problem = f"{output} is ready, but {refusal}"
        except OSError as error:
            problem = (
                f"{output} is ready, but {args.market_file} can't be written: "
                f"{error.strerror or error}"
            )
    stays = "" if updating else " The steps stand above."
    if args.json:
        public = {k: v for k, v in result.items() if k != "append_start_ms"}
        print(json.dumps(public, separators=(",", ":")))
        if problem:
            _error(problem, stays, logged=logged)
        return 2 if problem else 0
    details = [alignment] if alignment and args.append and not updating else []
    name = f"{venue}:{result['market']['tv']} ({result['market']['kind']})"
    unchanged = updating and not result["added"] and not result["changed"]
    file = f"{_when(logged)}{output}"
    if result["bars"]:
        span = f"from {_clock(result['first_ms'])} to {_clock(result['last_ms'])}"
        if unchanged:
            _say(f"{file}: nothing new since {_clock(result['last_ms'])} (UTC).")
        elif updating:
            _say(f"{file}: {_bars(result['added'])} added. It has {_bars(result['bars'])} "
                 f"of {size} now, {span} (UTC, the last bar's beginning).")
            if start < result["first_ms"] and not logged:
                details.append("If the market is older than this file, load the file anew with "
                               "--overwrite: --append adds only at its end.")
            if changed := result["changed"]:
                if changed == 1:
                    verb, noun = "was there is", "one"
                else:
                    verb, noun = "were there are", "ones"
                details.append(
                    f"{_bars(changed)} that {verb} different at {title} now, "
                    f"and the file has the new {noun}."
                )
        else:
            _say(
                f"{file}: {_bars(result['bars'])} of {size}, {name}, {span} (UTC, the last bar's "
                "beginning)."
            )
    else:
        _say(f"{file}: no bars of {size}, {name}.")
    details.extend(changes)
    if not unchanged:
        details.extend(_report(result, facts, size, whole=not updating))
        if not updating:
            if args.market_file is not None and not problem:
                details.append(
                    f"{args.market_file} has the steps of this market for a backtest: "
                    f"--syminfo {args.market_file}"
                )
            else:
                details.append(
                    f"Price step {result['price_step']}, size step {result['size_step']}. "
                    "A backtest of this file has to know both (--syminfo); with --market-file "
                    "NAME.json this command writes them down for it."
                )
            details.append(
                f"{title}'s terms say what you may do with these prices: {result['terms']}"
            )
        details.append(f"sha256 {result['sha256']}")
    if details:
        _say(" ".join(line.strip() for line in details) if logged else "\n".join(details))
    if problem:
        _error(problem, stays, logged=logged)
    return 2 if problem else 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run one download. 0: the file is there; 1: start it again; 2: used wrongly."""

    args = None
    try:
        args = build_parser().parse_args(argv)
        if args.append and args.markets is not None:
            raise Refused("--append cannot be used with --markets")
        core = _compiled()
        if args.markets is not None:
            return _list_markets(core, args.markets)
        return _download(core, args)
    except KeyboardInterrupt as error:
        output = args.output if args is not None and args.markets is None else None
        stays = _stays(str(output)) if output is not None else ""
        _say(f"stopped.{stays}", error=True)
        quiet_interrupt(error)
        raise
    except (Refused, FetchError, ImportError, OSError) as error:
        words = str(error).rstrip(".")
        if isinstance(error, FetchError) and error.code == "market":
            words += f". This version has {', '.join(houses())}"
        _error(words, logged=args is not None and _logged(args))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
