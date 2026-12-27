"""Public Bybit V5 spot and linear perpetual candles."""

import json
import re
import sys
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from typing import Any, NoReturn
from urllib.parse import parse_qsl, quote_from_bytes, unquote_to_bytes, urlencode, urlsplit

from ._oldest import Question, Replies, discover
from ._types import FetchError, ListingFault, Market, Page, catalogue, retry_after
from ._words import location, retry_message, unreadable, wait_message
from ._words import page as login_page

NAME = "BYBIT"
TITLE = "Bybit"
HOSTS = ["api.bybit.com"]
TERMS = "https://www.bybit.com/en/help-center/article/Terms-of-Service"
QUIET = False
WARNING = ""
PER_MINUTE = 120  # Bybit answers 10006 above some 250 questions a minute.
CONCURRENCY = 1

_ROOT = f"https://{HOSTS[0]}/v5/market"
_SPOT = f"{_ROOT}/instruments-info?category=spot"
_CATALOGUE_LIMIT = 1000
_LINEAR = f"{_ROOT}/instruments-info?category=linear&limit={_CATALOGUE_LIMIT}"
_KLINE = f"{_ROOT}/kline"
_MINUTES = {
    "1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30,
    "1h": 60, "2h": 120, "4h": 240, "6h": 360, "12h": 720,
}
# Nothing longer than a day, as at the other exchanges: a week is made of its days.
_INTERVALS = {size: str(n) for size, n in _MINUTES.items()} | {"1d": "D"}
SIZES = {size: n * 60_000 for size, n in _MINUTES.items()} | {"1d": 86_400_000}
_KINDS = {"spot": "spot", "linear": "perpetual"}


def _matches(symbol: str, base: str, quote_coin: str, category: str) -> bool:
    if symbol != symbol.upper() or not base.isalnum() or not quote_coin.isalnum():
        return False
    if category == "spot":
        return symbol == base + quote_coin
    return (quote_coin == "USDT" and symbol == base + quote_coin) or (
        quote_coin == "USDC" and symbol in (base + "PERP", base + quote_coin)
    )


def _category(market: Market) -> str:
    category = "linear" if market.kind == "perpetual" else "spot"
    ticker = market.symbol + (".P" if category == "linear" else "")
    if (
        market.kind != _KINDS[category]
        or market.ticker != ticker
        or market.volume != "base"
        or not _matches(market.symbol, market.base, market.quote, category)
    ):
        raise FetchError("market", "The Bybit symbol and product do not match this market.")
    return category


def _step(size: str, start: int, stop: int) -> int:
    step = SIZES.get(size)
    if (
        not step
        or type(start) is not int
        or type(stop) is not int
        or not 0 <= start < stop
        or start % step
        or stop % step
    ):
        raise FetchError("form", "Expected whole bars of a supported Bybit interval.")
    return step


def _url(category: str, symbol: str, size: str, start: int, stop: int) -> str:
    query = urlencode({
        "category": category, "symbol": symbol, "interval": _INTERVALS[size],
        # Zero means "latest" on this endpoint. Bybit has no bars at the epoch.
        "start": max(1, start), "end": stop - 1, "limit": (stop - start) // SIZES[size],
    })
    return f"{_KLINE}?{query}"


def pages(market: Market, size: str, start_ms: int, stop_ms: int) -> Iterator[Page]:
    """Cover the requested range, converting each exclusive stop to Bybit's inclusive end."""
    category = _category(market)
    step = _step(size, start_ms, stop_ms)
    for start in range(start_ms, stop_ms, 1000 * step):
        stop = min(start + 1000 * step, stop_ms)
        yield Page(_url(category, market.symbol, size, start, stop), start, stop)


def _page(url: str, start: int, stop: int) -> tuple[str, str, str]:
    if not url.startswith(_KLINE + "?"):
        raise FetchError("form", "Expected a Bybit candle URL.")
    params = dict(parse_qsl(urlsplit(url).query))
    category = params.get("category", "")
    symbol = params.get("symbol", "")
    size = next((k for k, v in _INTERVALS.items() if v == params.get("interval")), "")
    step = _step(size, start, stop)
    if (
        category not in _KINDS
        or not symbol.isalnum()
        or stop - start > 1000 * step
        or url != _url(category, symbol, size, start, stop)
    ):
        raise FetchError("form", "The Bybit candle URL does not match its range or product.")
    return category, symbol, f"bybit:{_KINDS[category]}:{symbol}:{size}:ms"


def tag(market: Market, page: Page) -> str:
    category, symbol, label = _page(page.url, page.start_ms, page.stop_ms)
    if (category, symbol) != (_category(market), market.symbol):
        raise FetchError("form", "This Bybit page is for another market.")
    return label


def _question(question: dict[str, Any]) -> tuple[str, str]:
    url, start, stop = question.get("url"), question.get("a"), question.get("b")
    if not isinstance(url, str) or type(start) is not int or type(stop) is not int:
        raise FetchError("form", "Expected a Bybit URL and integer millisecond bounds.")
    category, symbol, label = _page(url, start, stop)
    if question.get("tag") != label:
        raise FetchError("form", "The Bybit question and tag disagree.")
    return category, symbol


def layout(question: dict[str, Any]) -> dict[str, Any]:
    """Both products report base volume at index 5; index 6 is turnover."""
    _question(question)
    return {
        "format": "json", "path": ["result", "list"], "columns": [0, 1, 2, 3, 4, 5],
        "unit": "ms", "skip": 0,
    }


def _wait(headers: dict[str, str], minimum: int, message: str) -> NoReturn:
    delay = retry_after(headers, "Bybit")
    seconds = max(delay or 0, minimum)
    # An HTTP date is resolved by the queue. Do not suggest an earlier restart.
    dated = delay is None and "retry-after" in headers
    restart = None if dated or seconds > 600 else 600
    raise FetchError(
        "wait", wait_message(TITLE, message).rstrip("."), wait=seconds, restart_seconds=restart
    )


def _bad(reason: str) -> NoReturn:
    raise FetchError("form", unreadable(TITLE, reason))


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        _bad("repeated JSON field")
    return fields


def _invalid_number(token: str) -> NoReturn:
    _bad(f"{token} isn't a number")


def _result(body: bytes, headers: dict[str, str]) -> dict[str, Any]:
    try:
        envelope = json.loads(
            body, parse_float=Decimal, parse_constant=_invalid_number,
            object_pairs_hook=_unique_fields,
        )
    except (ValueError, InvalidOperation, RecursionError):
        if body.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<"):
            raise FetchError("form", login_page(TITLE)) from None
        _bad("broken JSON")
    if not isinstance(envelope, dict) or type(envelope.get("retCode")) is not int:
        _bad("expected an integer retCode")
    code = envelope["retCode"]
    message = envelope.get("retMsg")
    if not isinstance(message, str):
        _bad("expected a message in retMsg")
    if code or message not in ("OK", "success", "SUCCESS", ""):
        reason = f"Bybit {code}: {message}"
        if code in (429, 10006, 10429):
            default = 10 if code == 10006 and "retry-after" not in headers else 1
            _wait(headers, default, f"{code}: {message}" if message else "")
        if code in (10000, 10016):
            raise FetchError("retry", retry_message(TITLE, 200, f"{code}: {message}"))
        if code == 10009 or "country" in message.lower() or "region" in message.lower():
            raise FetchError("country", location(TITLE, message))
        if code in (10029, 170121) or (code == 10001 and "symbol" in message.lower()):
            raise FetchError("market", reason)
        _bad(f"{code}: {message}")
    result = envelope.get("result")
    if (
        not isinstance(result, dict)
        or result.get("category") not in ("spot", "linear")
        or not isinstance(result.get("list"), list)
    ):
        _bad("expected a spot or linear result list")
    return result


def check(status: int, headers: dict[str, str], body: bytes) -> None:
    """Keep HTTP failures and V5 logical errors distinct from successful empty answers."""
    if status == 200:
        _result(body, headers)
        return
    reason = body.decode(errors="replace")
    if status in (403, 451):
        # The restriction may follow a long HTML header. Quote the relevant passage.
        frequent = re.search("access too frequent", reason, re.I)
        if status == 403 and frequent:
            passage = reason[max(0, frequent.start() - 200) : frequent.end() + 200]
            _wait(headers, 600, f"HTTP {status}: {passage}")
        region = re.search("country|region", reason, re.I)
        if region:
            passage = reason[max(0, region.start() - 200) : region.end() + 200]
            raise FetchError("country", location(TITLE, _visible(passage)))
        if status == 451:
            raise FetchError("country", location(TITLE, _visible(reason)))
    if status == 429:
        _wait(headers, 1, _visible(reason))
    if status >= 500 or status == 408:
        raise FetchError("retry", retry_message(TITLE, status, ""))
    _bad(_visible(reason) or f"HTTP {status}")


def _visible(text: str) -> str:
    return " ".join(re.sub(r"<[^>]*>", " ", text[:1000]).split())


def market_urls() -> tuple[str, str]:
    return _SPOT, _LINEAR


def _catalogue(url: str) -> str:
    if url == _SPOT:
        return "spot"
    if url == _LINEAR or re.fullmatch(re.escape(_LINEAR) + r"&cursor=[\w.%~-]+", url):
        return "linear"
    raise FetchError("form", "Expected a Bybit instruments URL.")


def _month(category: str, symbol: str) -> Question:
    query = urlencode({"category": category, "symbol": symbol, "interval": "M", "limit": 1000})
    return {"url": f"{_KLINE}?{query}", "tag": "first-month"}


def _earlier(category: str, symbol: str, size: str, stop: int, limit: int) -> Question:
    query = urlencode({"category": category, "symbol": symbol, "interval": _INTERVALS[size],
                       "end": stop - 1, "limit": limit})
    return {"url": f"{_KLINE}?{query}", "tag": "first-before", "b": stop,
            "limit": limit, "size": size}


def _before(market: Market, size: str, stop: int, single: bool) -> Question:
    return _earlier(_category(market), market.symbol, size, stop, 1 if single else 1000)


def oldest(market: Market, size: str, replies: Replies, start: int = 0) -> int | Question | None:
    return discover(sys.modules[__name__], market, size, replies, 7, start,
                    _month(_category(market), market.symbol))


def _opening_rows(q: Question, headers: dict[str, str], body: bytes) -> list[Any]:
    result = _result(body, headers)
    check_identity(q, body)
    rows: list[Any] = result["list"]
    return rows


def check_identity(question: dict[str, Any], body: bytes) -> None:
    result = _result(body, {})
    url = question.get("url")
    if not isinstance(url, str):
        raise FetchError("form", "Expected a Bybit URL.")
    if question.get("tag") == "first-before":
        symbol = result.get("symbol")
        size, stop, limit = question.get("size"), question.get("b"), question.get("limit")
        if (not isinstance(symbol, str) or not isinstance(size, str) or size not in SIZES
                or type(stop) is not int or stop <= 0 or limit not in (1, 1000)
                or question != _earlier(result["category"], symbol, size, stop, limit)):
            _bad("the answer is for another market or interval")
        return
    if question.get("tag") == "first-month":
        symbol = result.get("symbol")
        if not isinstance(symbol, str) or question != _month(result["category"], symbol):
            _bad("the answer is for another market")
        return
    if url.startswith(_KLINE + "?"):
        category, symbol = _question(question)
        if result.get("symbol") != symbol:
            _bad("the answer is for another symbol")
    else:
        category = _catalogue(url)
    if result["category"] != category:
        _bad("the answer is for another category")


def _text(item: dict[str, Any], key: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value:
        _bad(f"{key} is missing" if key not in item else f"expected text in {key}")
    return value


def _increment(item: dict[str, Any], group: str, key: str) -> str:
    fields = item.get(group)
    if not isinstance(fields, dict):
        _bad(f"expected a list of fields in {group}")
    value = _text(fields, key)
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        _bad(f"{key} isn't a number")
    if not value.strip("0."):
        _bad(f"{key} must be positive")
    return value


def _time(item: dict[str, Any], key: str) -> int | None:
    if key not in item or item[key] in ("", "0"):
        return None
    value = _text(item, key)
    if not re.fullmatch(r"[1-9][0-9]{12}", value):
        _bad(f"expected {key} in milliseconds")
    return int(value)


def _instrument(item: Any, category: str) -> Market | None:
    if not isinstance(item, dict):
        raise FetchError("form", "Expected a Bybit instrument.")
    linear = category == "linear"
    status = _text(item, "status")
    if linear:
        contract = _text(item, "contractType")
        if contract == "LinearFutures":
            return None
        if contract != "LinearPerpetual":
            raise FetchError("form", "Unexpected Bybit linear contract type.")
    elif item.get("contractType"):
        raise FetchError("form", "Unexpected contract in Bybit spot instruments.")
    if status in ("PendingOpen", "PreLaunch"):
        return None
    if status not in ("Trading", "Delivering", "Closed"):
        raise FetchError("form", "Unknown Bybit instrument status.")
    symbol = _text(item, "symbol")
    base, quote_coin = _text(item, "baseCoin"), _text(item, "quoteCoin")
    if not _matches(symbol, base, quote_coin, category):
        _bad("the market and its currencies disagree")
    if linear and item.get("settleCoin", quote_coin) != quote_coin:
        raise FetchError("form", "Bybit linear settlement and quote coins disagree.")
    first, stop = _time(item, "launchTime"), _time(item, "deliveryTime")
    if first is not None and stop is not None and stop <= first:
        raise FetchError("form", "Bybit delivery must follow launch.")
    return Market(
        symbol, symbol + (".P" if linear else ""), base, quote_coin, _KINDS[category],
        _increment(item, "priceFilter", "tickSize"),
        _increment(item, "lotSizeFilter", "qtyStep" if linear else "basePrecision"),
        first, stop,
    )


def markets(
    url: str, body: bytes, *, partial: bool = False,
) -> tuple[list[Market | ListingFault], str | None]:
    """Spot is unpaged. Linear cursors arrive percent-encoded by Bybit."""
    category = _catalogue(url)
    result = _result(body, {})
    if category != result["category"]:
        raise FetchError("form", "Unexpected Bybit catalogue category.")
    items = result["list"]
    if category == "linear" and (
        len(items) > _CATALOGUE_LIMIT
        or (len(items) == _CATALOGUE_LIMIT and "nextPageCursor" not in result)
    ):
        raise FetchError("form", "Bybit did not confirm the end of a linear catalogue page.")
    cursor = result.get("nextPageCursor", "")
    if not isinstance(cursor, str) or cursor.isspace() or (category == "spot" and cursor):
        raise FetchError("form", "Unexpected Bybit catalogue cursor.")
    more = None
    if cursor:
        token = quote_from_bytes(unquote_to_bytes(cursor), safe="")
        more = _LINEAR + "&cursor=" + token
        if more == url:
            raise FetchError("form", "Bybit repeated a catalogue cursor.")
    return catalogue(
        items, "symbol", lambda s: s + ".P" if category == "linear" else s,
        lambda row: _instrument(row, category),
        partial=partial or more is not None or (category == "linear" and url != _LINEAR),
    ), more
