"""Public Binance spot and USD-M perpetual archive and REST requests.

Both kline arrays have 12 fields: UTC open ms at 0, text OHLC at 1..4,
base volume at 5, inclusive close ms at 6. Field 7 is quote volume.
"""

import json
import re
from calendar import monthrange
from collections.abc import Iterator, Mapping
from datetime import date, timedelta
from typing import Any, NoReturn
from urllib.parse import parse_qs, quote, urlencode

from ._types import FetchError, ListingFault, Market, Page, catalogue, retry_after

NAME = "BINANCE"
TITLE = "Binance"
SPOT_ONLY = {"1s"}
SIZE_LABELS = {size: f"{size} (spot only)" for size in SPOT_ONLY}
_GUIDE = "https://github.com/pineforge-4pass/pineforge-data/blob/main/docs/fetch.md#binance"
TERMS = "https://www.binance.com/en/terms"
QUIET = False
WARNING = ""
_DAY = 86_400_000
SIZES = {
    "1s": 1000,  # Spot only.
    **{f"{m}m": m * 60_000 for m in (1, 3, 5, 15, 30)},
    **{f"{h}h": h * 3_600_000 for h in (1, 2, 4, 6, 8, 12)},
    # Nothing longer. Binance counts 3d from each market's own first day, on no common grid, and
    # some weeks of old perpetuals aren't what their days make, as in ETHUSDT.P in December 2019.
    "1d": _DAY,
}
HOSTS = ["data-api.binance.vision", "fapi.binance.com", "data.binance.vision"]
_SPOT = f"https://{HOSTS[0]}/api/v3/"
_PERP = f"https://{HOSTS[1]}/fapi/v1/"
_FILES = f"https://{HOSTS[2]}/data/"
_KLINES = {"spot": _SPOT + "klines", "perpetual": _PERP + "klines"}
_ARCHIVE = {"spot": "spot", "perpetual": "futures/um"}
_EPOCH = date(1970, 1, 1)
_LIMIT = 1000
_CANDLE_WIDTH = 12  # Both endpoints include six fields after base volume.
# Binance REST: exchangeInfo (minute REQUEST_WEIGHT and call weight), klines
# (weight at limit 1000). Budget the heavier call on each host for every turn.
# https://github.com/binance/binance-spot-api-docs/blob/master/rest-api.md
# https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api
PER_MINUTE = min(6000 // (2 * 20), 2400 // (2 * 5))
CONCURRENCY = 4


def explain(code: str, words: str, market: str) -> str:
    """Add Binance-specific guidance to native errors, leaving listing faults intact."""
    if code == "market" and words.startswith("unknown market '"):
        message, separator, names = words.partition(". Similar names: ")
        suggestions = names.split(", ")
        typed = market.upper()
        stem = typed.removesuffix(".P")
        if not typed.endswith(".P") or any(
            stem in name.partition(" ")[0].upper().removesuffix(".P") for name in suggestions
        ):
            return message + separator + ", ".join(
                f"{NAME}:{name}" if name.endswith((" (spot)", " (perpetual)")) else name
                for name in suggestions
            )
        return (
            f"{words.rstrip('.')}. Is it a perpetual that isn't traded any more? "
            f"Those don't stand in Binance's list. How to load them: {_GUIDE}"
        )
    prefix = "SHA-256 mismatch for "
    if code == "format" and words.startswith(prefix):
        return (
            f"{words.removeprefix(prefix)} doesn't match the checksum that Binance publishes "
            "for it. Try again later."
        )
    return words


def market_urls() -> tuple[str, str]:
    return _SPOT + "exchangeInfo", _PERP + "exchangeInfo"


def _field(row: dict[str, object], key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value or value.strip() != value:
        raise FetchError("form", f"Invalid Binance {key}.")
    return value


def _steps(filters: object) -> tuple[str, str]:
    """LOT_SIZE is in base units; neither minQty nor precision is a step."""
    if not isinstance(filters, list):
        raise FetchError("form", "Missing Binance symbol filters.")
    fields = {"PRICE_FILTER": "tickSize", "LOT_SIZE": "stepSize"}
    steps: dict[str, str] = {}
    for item in filters:
        if not isinstance(item, dict):
            raise FetchError("form", "Invalid Binance symbol filter.")
        name = _field(item, "filterType")
        if name not in fields:
            continue
        value = _field(item, fields[name])
        if (
            name in steps or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value)
            or not value.strip("0.")
        ):
            raise FetchError("form", f"Expected one positive Binance {name} {fields[name]}.")
        steps[name] = value
    for name in fields:
        if name not in steps:
            raise FetchError("form", f"Missing Binance {name}.")
    return steps["PRICE_FILTER"], steps["LOT_SIZE"]


def _bound(row: dict[str, object], key: str) -> int | None:
    value = row.get(key)
    if value is None:
        return None
    if type(value) is not int or not 0 < value < 2**63:
        raise FetchError("form", f"Invalid Binance {key} in milliseconds.")
    return value


def _listing(row: dict[str, object], spot: bool) -> Market | None:
    status = _field(row, "status")
    first = stop = None
    if spot:
        if "contractType" in row or "marginAsset" in row or "contractSize" in row:
            raise FetchError("form", "Binance returned a contract in the spot catalogue.")
        allowed = row.get("isSpotTradingAllowed")
        if not isinstance(allowed, bool):
            raise FetchError("form", "Missing Binance spot trading flag.")
        if not allowed and status == "TRADING":
            return None
    else:
        if "contractType" not in row and "isSpotTradingAllowed" in row:
            raise FetchError("form", "Binance returned a spot pair in the contract catalogue.")
        if (_field(row, "contractType") not in ("PERPETUAL", "TRADIFI_PERPETUAL")
                or "contractSize" in row):
            return None
        if _field(row, "marginAsset") != _field(row, "quoteAsset"):
            return None
        first = _bound(row, "onboardDate")
        # A live perpetual's deliveryDate is a placeholder, not its last bar.
        if status in ("DELIVERED", "SETTLED", "CLOSE", "DELISTED"):
            stop = _bound(row, "deliveryDate")
            if first is not None and stop is not None and first >= stop:
                raise FetchError("form", "Binance delivery precedes listing.")

    base = _field(row, "baseAsset")
    quote = _field(row, "quoteAsset")
    symbol = _field(row, "symbol")
    if not spot and row.get("pair", symbol) != symbol:
        raise FetchError("form", "Binance contract and pair disagree.")
    if not base.isalnum() or not quote.isalnum() or symbol != base + quote:
        raise FetchError("form", "Inconsistent Binance symbol and assets.")
    price_step, size_step = _steps(row.get("filters"))
    return Market(
        symbol, symbol if spot else symbol + ".P", base, quote,
        "spot" if spot else "perpetual",
        price_step, size_step, None, stop,
    )


def markets(
    url: str, body: bytes, *, partial: bool = False,
) -> tuple[list[Market | ListingFault], None]:
    """Read one complete exchangeInfo response; neither endpoint paginates."""
    if url not in market_urls():
        raise FetchError("form", "Unknown Binance catalogue URL.")
    spot = url == market_urls()[0]
    return catalogue(
        _symbols(200, {}, body), "symbol", lambda s: s if spot else s + ".P",
        lambda row: _listing(row, spot), partial=partial,
    ), None


def sizes_for(market: Market) -> list[str]:
    spot = market.kind == "spot"
    if (
        market.kind not in ("spot", "perpetual")
        or market.volume != "base"
        or not market.base.isalnum() or not market.quote.isalnum()
        or market.symbol != market.base + market.quote
        or market.ticker != (market.symbol if spot else market.symbol + ".P")
    ):
        raise FetchError("market", "Expected a Binance spot pair or USD-M perpetual.")
    return [s for s in SIZES if spot or s not in SPOT_ONLY]


def _step(market: Market, size: str, start_ms: int, stop_ms: int) -> int:
    allowed = sizes_for(market)
    if size not in allowed:
        choices = " ".join(allowed)
        raise FetchError("form", f"Binance {market.kind} supports these fixed sizes: {choices}.")
    step = SIZES[size]
    if (
        type(start_ms) is not int or type(stop_ms) is not int
        or not 0 <= start_ms < stop_ms < 2**63
        or start_ms % step or stop_ms % step
    ):
        raise FetchError("form", "Expected whole Binance bars in increasing UTC milliseconds.")
    return step


def oldest(
    market: Market, size: str, replies: list[tuple[dict[str, Any], dict[str, str], bytes]],
    start: int = 0, end: int | None = None, exchange_ms: int | None = None,
) -> int | dict[str, Any]:
    """Archives can contain an earlier instrument with the same symbol."""
    if size not in sizes_for(market):
        raise FetchError("form", f"Binance has no bars of {size}.")
    query = urlencode({"symbol": market.symbol, "interval": size, "startTime": 0, "limit": 1})
    question = {"url": f"{_KLINES[market.kind]}?{query}", "tag": "first", "tv": market.ticker}
    if not replies:
        return question
    if len(replies) != 1 or replies[0][0] != question:
        raise FetchError("form", "Binance's first bar belongs to another request.")
    bad = FetchError("form", "Binance sent an answer that this command can't read (first bar).")
    try:
        rows = json.loads(replies[0][2], parse_constant=_invalid)
    except (ValueError, RecursionError) as exc:
        raise bad from exc
    if rows == []:
        raise FetchError("market", f"Binance has no bars of {market.ticker} yet.")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], list):
        raise bad
    # Only the opening counts here: the very first bar of an old market can end at its one trade.
    opening = rows[0][0] if len(rows[0]) >= _CANDLE_WIDTH else None
    if (
        type(opening) is not int or not 0 <= opening < 253402300800000
        or opening % SIZES[size]
    ):
        raise bad
    return opening


def pages(market: Market, size: str, start_ms: int, stop_ms: int) -> Iterator[Page]:
    """Plan complete pages independently of how many bars each reply contains."""
    step = _step(market, size, start_ms, stop_ms)
    endpoint = _KLINES[market.kind] + "?"
    for left in range(start_ms, stop_ms, _LIMIT * step):
        right = min(left + _LIMIT * step, stop_ms)
        query = urlencode({
            "symbol": market.symbol, "interval": size, "startTime": left,
            "endTime": right - 1, "limit": (right - left) // step,
        })
        yield Page(endpoint + query, left, right)


def _period(size: str, stamp: int) -> tuple[date, int, int]:
    """A month of seconds can exceed the download limit; use UTC days instead."""
    midnight = stamp // _DAY * _DAY
    try:
        day = _EPOCH + timedelta(days=midnight // _DAY)
    except OverflowError:
        raise FetchError("form", "Binance archive dates must fit the UTC calendar.") from None
    if size == "1s":
        return day, midnight, midnight + _DAY
    first = midnight - (day.day - 1) * _DAY
    return day.replace(day=1), first, first + monthrange(day.year, day.month)[1] * _DAY


def _file(kind: str, symbol: str, size: str, day: date) -> str:
    if size == "1s" and kind != "spot":
        raise FetchError("form", "Binance one-second bars are available for spot only.")
    period, date_text = ("daily", day.isoformat()) if size == "1s" else (
        "monthly", day.isoformat()[:7]
    )
    base = f"{_FILES}{_ARCHIVE[kind]}/{period}/klines"
    product = quote(symbol, safe="")
    return f"{base}/{product}/{size}/{product}-{size}-{date_text}.zip"


def archive_pages(market: Market, size: str, start_ms: int, stop_ms: int) -> Iterator[Page]:
    """Read each overlapping archive, keeping only the requested bars."""
    _step(market, size, start_ms, stop_ms)
    cursor = start_ms
    while cursor < stop_ms:
        day, _, limit = _period(size, cursor)
        end = min(stop_ms, limit)
        url = _file(market.kind, market.symbol, size, day)
        yield Page(url, cursor, end, url + ".CHECKSUM")
        cursor = end


def tag(market: Market, page: Page) -> str:
    """Bind the layout to the product on the requested kline endpoint."""
    if page.checksum_url is not None:
        size = page.url.split("/")[-2] if "/" in page.url else ""
        expected = next(archive_pages(market, size, page.start_ms, page.stop_ms))
        if expected != page:
            raise FetchError("form", "Binance archive does not match the requested market.")
        return "archive:" + market.kind + ":" + market.symbol
    endpoint, _, query = page.url.partition("?")
    params = parse_qs(query, keep_blank_values=True)
    if (
        endpoint != _KLINES.get(market.kind) or params.get("symbol") != [market.symbol]
        or page.checksum_url is not None
    ):
        raise FetchError("form", "Binance page does not match the requested market.")
    return market.kind


def layout(question: Mapping[str, object]) -> dict[str, object]:
    """Both REST products report open time in ms and volume in base units."""
    kind = question.get("tag")
    if isinstance(kind, str) and kind.startswith("archive:") and kind.count(":") == 2:
        _, product, symbol = kind.split(":", 2)
        url = question.get("url")
        start, stop = question.get("a"), question.get("b")
        if (product not in _ARCHIVE or not symbol.isalnum() or not isinstance(url, str)
                or type(start) is not int or type(stop) is not int
                or not 0 <= start < stop or "/" not in url):
            raise FetchError("form", "Invalid Binance archive request.")
        size = url.split("/")[-2]
        step = SIZES.get(size)
        day, first, limit = _period(size, start)
        if (
            step is None or start % step or stop % step
            or not first <= start < stop <= limit
            or url != _file(product, symbol, size, day)
            or question.get("checksum_url") != url + ".CHECKSUM"
        ):
            raise FetchError("form", "Binance archive layout does not match the request.")
        return {
            "format": "zip_csv", "path": [], "columns": [0, 1, 2, 3, 4, 5],
            "unit": "auto", "skip": "auto", "width": _CANDLE_WIDTH, "witness": "end",
            "header": ["open_time", "open", "high", "low", "close", "volume"],
        }
    if not isinstance(kind, str) or kind not in _KLINES:
        raise FetchError("form", "Unknown Binance candle layout.")
    if "url" in question:
        url = question["url"]
        if not isinstance(url, str) or not url.startswith(_KLINES[kind] + "?"):
            raise FetchError("form", "Binance candle layout does not match its endpoint.")
    return {
        "format": "json", "path": [], "columns": [0, 1, 2, 3, 4, 5],
        "unit": "ms", "skip": 0, "width": _CANDLE_WIDTH, "witness": "end",
    }


def _wait(headers: dict[str, str], message: str) -> FetchError:
    seconds = retry_after(headers, "Binance")
    return FetchError("wait", message, wait=60 if seconds is None else max(1, seconds))


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate field in Binance response.")
    return fields


def _invalid(token: str) -> NoReturn:
    raise ValueError(token)


def _symbols(status: int, headers: dict[str, str], body: bytes) -> list[object]:
    """Only exchangeInfo is a successful JSON object. Errors can also be HTTP 200."""
    _reject_page(status, body)
    try:
        data = json.loads(body, object_pairs_hook=_unique, parse_constant=_invalid)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        data = {}
    code = data.get("code")
    message = data.get("msg")
    if status == 451 and not message:
        message = body[:1024].decode(errors="replace").strip()
    if not isinstance(message, str) or not message.strip():
        message = f"Binance sent an answer that this command can't read (HTTP {status})."
    if status == 451 or "restricted location" in message.lower():
        raise FetchError(
            "country", f'Binance doesn\'t answer from this location ("{message}"). '
            f"What still works: {_GUIDE}",
        )
    if code == -1121:
        raise FetchError("market", message)
    if code == -1003:
        raise _wait(headers, message)
    if code in (-1000, -1001, -1006, -1007, -1008):
        raise FetchError("retry", message)
    symbols = data.get("symbols")
    if (
        status != 200 or not isinstance(symbols, list) or data.get("success") is False
        or "code" in data or "msg" in data or "error" in data
    ):
        raise FetchError("form", message)
    return symbols


def _reject_page(status: int, body: bytes) -> None:
    if status == 200 and body[:512].removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<"):
        raise FetchError(
            "form", "This isn't Binance's answer. Does this network want you to sign in first?"
        )


def check(status: int, headers: dict[str, str], body: bytes, *, catalogue: bool = False) -> None:
    """Leave arrays to the row reader. Only inspect the response envelope."""
    if (not catalogue and status == 200
            and body.lstrip().startswith(b"[") and body.rstrip().endswith(b"]")):
        return
    if status in (418, 429):
        raise _wait(headers, "Binance asked us to wait.")
    if status >= 500 or status == 408:
        raise FetchError("retry", f"Binance answered with an error (HTTP {status}).")
    _symbols(status, headers, body)
    if not catalogue:
        raise FetchError("form", "Binance returned a market catalogue instead of candles.")


def check_question(
    question: Mapping[str, object], status: int, headers: dict[str, str], body: bytes
) -> None:
    check(status, headers, body, catalogue=question.get("tag") == "markets")
    if question.get("tag") == "first" and re.fullmatch(rb"\s*\[\s*\]\s*", body):
        raise FetchError("market", f"Binance has no bars of {question['tv']} yet.")


def check_archive(
    question: Mapping[str, object], status: int, headers: dict[str, str], body: bytes
) -> None:
    """Only an absent ZIP allows fallback. The native reader verifies the SHA and ZIP."""
    url = question.get("url")
    if not isinstance(url, str) or not url.startswith(_FILES):
        raise FetchError("form", "Unknown Binance archive address.")
    checksum = url == question.get("checksum_url")
    _reject_page(status, body)
    layout({**question, "url": url.removesuffix(".CHECKSUM")} if checksum else question)
    if status == 404 and not checksum:
        raise FetchError("missing", "Binance has not published this archive.")
    if status != 200:
        if status == 404:
            raise FetchError("form", "The checksum of the Binance archive is missing.")
        check(status, headers, body)
    if checksum:
        name = url.removesuffix(".CHECKSUM").rsplit("/", 1)[-1]
        match = re.fullmatch(rb"[0-9a-fA-F]{64}[ \t]+\*?([^\r\n]+)(?:\r?\n)?", body)
        if not match or match[1] != name.encode():
            raise FetchError("form", "The Binance checksum does not name this archive.")
    elif not body.startswith(b"PK\x03\x04"):
        raise FetchError("form", "Expected a Binance ZIP archive.")
