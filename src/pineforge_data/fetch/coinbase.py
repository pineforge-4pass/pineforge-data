"""Public Coinbase Exchange spot products and candle request plans."""

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from ._oldest import Question, Replies
from ._types import FetchError, ListingFault, Market, Page, catalogue, retry_after
from ._words import location, retry_message, unreadable, wait_message
from ._words import page as login_page

NAME = "COINBASE"
TITLE = "Coinbase"
HOSTS = ["api.exchange.coinbase.com"]
TERMS = "https://www.coinbase.com/legal/market_data"
QUIET = True
PER_MINUTE = 300  # Half of the public 10 requests/second per IP, without bursts.
CONCURRENCY = 1
WARNING = ""
SIZES = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "6h": 21_600_000,
    "1d": 86_400_000,
}
_PRODUCTS = f"https://{HOSTS[0]}/products"
_DAY = SIZES["1d"]
_HOUR = SIZES["1h"]
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_TRADE_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                         r"(?:\.[0-9]{1,9})?(?:Z|\+00:00)")
_CURRENCY = re.compile(r"[A-Z0-9]+")
_DECIMAL = re.compile(r"[0-9]+(?:\.[0-9]+)?")
# Each alternate start is inside the preceding minute. Even if the server
# rounds down, the extra bucket fits beside all 299 requested openings.
_RETRY_OFFSETS = (17_000, 30_000, 43_000)


def market_urls() -> list[str]:
    return [_PRODUCTS]


def _pair(
    symbol: object, base: object, quote: object, code: str
) -> tuple[str, str, str]:
    if (
        not isinstance(symbol, str)
        or not isinstance(base, str)
        or not isinstance(quote, str)
        or not _CURRENCY.fullmatch(base)
        or not _CURRENCY.fullmatch(quote)
        or base == quote
        or symbol != f"{base}-{quote}"
    ):
        raise FetchError(code, unreadable(TITLE, "the market and its currencies disagree"))
    return symbol, base, quote


def _increment(row: dict[str, object], field: str) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
        reason = "is missing" if field not in row else "isn't a number"
        raise FetchError("form", unreadable(TITLE, f"{field} {reason}"))
    if not value.strip("0."):
        raise FetchError("form", unreadable(TITLE, f"{field} must be positive"))
    return value


def _invalid_number(token: str) -> None:
    raise ValueError(token)


def _unique_fields(items: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(items)
    if len(fields) != len(items):
        raise FetchError("form", unreadable(TITLE, "repeated JSON field"))
    return fields


def _json(body: bytes) -> object:
    # Keep decimal tokens out of binary floating point. Rust reads the original rows.
    try:
        return json.loads(
            body.decode(),
            parse_float=Decimal,
            parse_constant=_invalid_number,
            object_pairs_hook=_unique_fields,
        )
    except (ValueError, InvalidOperation, RecursionError):
        raise FetchError("form", unreadable(TITLE, "broken JSON")) from None


def markets(url: str, body: bytes) -> tuple[list[Market | ListingFault], None]:
    if url != _PRODUCTS:
        raise FetchError("form", "Expected the Coinbase Exchange product list.")
    rows = _json(body)
    if not isinstance(rows, list) or not rows:
        raise FetchError("form", unreadable(TITLE, "expected a nonempty product list"))

    def read(row: dict[str, object]) -> Market | None:
        if not isinstance(row, dict) or row.get("product_type", "SPOT") not in ("SPOT", "spot"):
            raise FetchError("form", unreadable(TITLE, "expected a spot product"))
        symbol, base, quote = _pair(
            row.get("id"), row.get("base_currency"), row.get("quote_currency"), "form"
        )
        # Trading status does not establish either bound on historical candles.
        return Market(
            symbol, base + quote, base, quote, "spot",
            price_step=_increment(row, "quote_increment"),
            size_step=_increment(row, "base_increment"),
        )

    return catalogue(rows, "id", lambda s: s.replace("-", ""), read), None


def _validate_market(market: Market) -> None:
    _pair(market.symbol, market.base, market.quote, "market")
    if (
        market.kind != "spot"
        or market.volume != "base"
        or market.ticker != market.base + market.quote
    ):
        raise FetchError("market", "Expected a Coinbase Exchange spot pair.")


def _utc(ms: int) -> str:
    try:
        return (_EPOCH + timedelta(milliseconds=ms)).isoformat().replace("+00:00", "Z")
    except OverflowError:
        raise FetchError("form", "Candle time is outside the UTC calendar.") from None


def _url(symbol: str, step: int, start: int, stop: int) -> str:
    # Exchange includes the final second. A quiet page must not return only
    # the first opening of the following page, even when asked for again.
    query = urlencode({"granularity": step // 1000, "start": _utc(start), "end": _utc(stop - 1000)})
    return f"{_PRODUCTS}/{symbol}/candles?{query}"


def _first_trade(symbol: str) -> Question:
    return {"url": f"{_PRODUCTS}/{symbol}/trades?limit=1&after=2", "tag": "first-trade"}


def first_trade_ms(body: bytes, symbol: str | None = None) -> int | None:
    """Return the timestamp of a single, dated trade number one."""
    try:
        rows = _json(body)
    except FetchError:
        return None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return None
    trade = rows[0]
    number, stamp = trade.get("trade_id"), trade.get("time")
    if ("message" in trade or "error" in trade or type(number) is not int or number != 1
            or (symbol is not None and trade.get("product_id", symbol) != symbol)
            or not isinstance(stamp, str) or not _TRADE_TIME.fullmatch(stamp)):
        return None
    try:
        elapsed = datetime.fromisoformat(stamp) - _EPOCH
    except ValueError:
        return None
    return elapsed // timedelta(milliseconds=1) if elapsed.days >= 0 else None


def _before(symbol: str, step: int, start: int, stop: int) -> Question:
    return {"url": _url(symbol, step, start, stop), "tag": "first-before",
            "a": start, "b": stop}


def _first_opening(rows: object, step: int, start: int, stop: int) -> int | None:
    """Return the first opening on a page of candles, or the page's end if it is empty."""
    if not isinstance(rows, list):
        return None
    for row in rows:  # newest first
        if not isinstance(row, list) or len(row) != 6 or type(row[0]) is not int:
            return None
        opening = row[0] * 1000
        if opening % step or not start <= opening < stop:
            return None
        stop = opening
    return stop


def oldest(
    market: Market, size: str, replies: Replies, start: int = 0, end: int | None = None,
    exchange_ms: int | None = None,
) -> int | Question | None:
    _validate_market(market)
    if size not in SIZES:
        raise FetchError("size", f"{TITLE} has no bars of {size}.")
    # Coinbase can return hours before trade one even on days with no daily
    # candle. Read these sizes directly from the requested start.
    if SIZES[size] >= _HOUR:
        return None
    question = _first_trade(market.symbol)
    if not replies:
        return question
    if replies[0][0] != question:
        raise FetchError("form", "First trade reply belongs to another request.")
    trade = first_trade_ms(replies[0][2], market.symbol)
    if trade is None or (exchange_ms is not None and trade > exchange_ms):
        return None
    # Check the cheaper daily history first, then the hours. Include the
    # opening of a partial first day or hour. Only empty lists prove absence.
    trade_day = trade // _DAY * _DAY
    index = 1
    for step in (_DAY, _HOUR):
        for cursor in range(start // step * step, trade_day, 300 * step):
            stop = min(cursor + 300 * step, trade_day)
            question = _before(market.symbol, step, cursor, stop)
            if index == len(replies):
                return question
            actual, _, body = replies[index]
            if actual != question:
                raise FetchError("form", "Candle reply belongs to another request.")
            index += 1
            try:
                first = _first_opening(_json(body), step, cursor, stop)
            except FetchError:
                return None
            if first != stop:
                # Most products have an hour at the very beginning of the month
                # and of the week of trade one, and nothing else before that day.
                # Where neither a day nor an hour has a candle, no minute has one.
                return first if step == _HOUR else None
    if index != len(replies):
        raise FetchError("form", "Unexpected reply after the first trade.")
    # Smaller candles can also precede the trade on its own UTC day.
    return trade_day


def pages(market: Market, size: str, start_ms: int, stop_ms: int) -> Iterator[Page]:
    _validate_market(market)
    step = SIZES.get(size)
    if (
        step is None
        or type(start_ms) is not int
        or type(stop_ms) is not int
        or start_ms >= stop_ms
        or start_ms % step
        or stop_ms % step
    ):
        raise FetchError("form", "Use a native Coinbase size and a whole range of UTC bars.")
    # Keep each page below the exchange's 300-candle limit.
    while start_ms < stop_ms:
        end = min(start_ms + 299 * step, stop_ms)
        yield Page(_url(market.symbol, step, start_ms, end), start_ms, end)
        start_ms = end


def _page_step(
    symbol: str, url: object, start: object, stop: object, *, retries: bool = False,
) -> int:
    if type(start) is int and type(stop) is int and 0 <= start < stop:
        for step in SIZES.values():
            if start % step or stop % step or stop - start > 299 * step:
                continue
            for offset in ((0, *_RETRY_OFFSETS) if retries else (0,)):
                if start >= offset and url == _url(symbol, step, start - offset, stop):
                    return step
    raise FetchError("form", "Candle request does not match the Coinbase pair or range.")


def tag(market: Market, page: Page) -> str:
    _validate_market(market)
    step = _page_step(market.symbol, page.url, page.start_ms, page.stop_ms)
    return f"spot:{market.symbol}:{step // 1000}"


def _route(question: dict[str, object], *, retries: bool) -> tuple[str, int, int, int]:
    label = question.get("tag")
    if not isinstance(label, str) or not re.fullmatch(r"spot:[A-Z0-9]+-[A-Z0-9]+:[0-9]+", label):
        raise FetchError("form", "Expected a Coinbase Exchange candle tag.")
    symbol = label.split(":")[1]
    start, stop = question.get("a"), question.get("b")
    if type(start) is not int or type(stop) is not int:
        raise FetchError("form", "Expected Coinbase candle bounds.")
    step = _page_step(symbol, question.get("url"), start, stop, retries=retries)
    if label != f"spot:{symbol}:{step // 1000}":
        raise FetchError("form", "Coinbase candle tag does not match the request.")
    return symbol, step, start, stop


def fresh(question: dict[str, object], attempt: int) -> str | None:
    symbol, step, start, stop = _route(question, retries=False)
    offset = _RETRY_OFFSETS[attempt - 1]
    return _url(symbol, step, start - offset, stop) if start >= offset else None


def layout(question: dict[str, object]) -> dict[str, object]:
    _route(question, retries=True)
    # Exchange rows: opening second, low, high, open, close, base volume.
    return {"format": "json", "path": [], "columns": [0, 3, 2, 1, 4, 5], "unit": "s", "skip": 0}


def check_question(
    question: dict[str, object], status: int, headers: dict[str, str], body: bytes,
) -> None:
    if question.get("tag") in ("first-trade", "first-before"):
        url = question.get("url")
        symbol = url.split("/")[-2] if isinstance(url, str) and "/" in url else ""
        if not re.fullmatch(r"[A-Z0-9]+-[A-Z0-9]+", symbol):
            raise FetchError("form", "Expected a Coinbase market.")
        if question.get("tag") == "first-before":
            start, stop = question.get("a"), question.get("b")
            if (type(start) is not int or type(stop) is not int or not 0 <= start < stop
                    or not any(start % step == stop % step == 0 and stop - start <= 300 * step
                               and question == _before(symbol, step, start, stop)
                               for step in (_DAY, _HOUR))):
                raise FetchError("form", "Expected a Coinbase daily or hourly opening request.")
        elif question != _first_trade(symbol):
            raise FetchError("form", "Expected a Coinbase first trade request.")
        try:
            check(status, headers, body)
        except FetchError as error:
            if error.code in ("market", "form") and status in (200, 404):
                raise FetchError("missing", "Coinbase did not confirm an opening.") from None
            raise
        return
    products = question.get("tag") == "markets" and question.get("url") == _PRODUCTS
    check(status, headers, body, products=products)
    if not products:
        _route(question, retries=True)


def check(
    status: int, headers: dict[str, str], body: bytes, *, products: bool = False,
) -> None:
    try:
        reply = _json(body)
    except FetchError:
        if status == 200:
            if body[:512].removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<"):
                raise FetchError("form", login_page(TITLE)) from None
            raise
        reply = None
    if isinstance(reply, list):
        # Check the envelope, leaving candle values to Rust.
        for item in reply:
            if isinstance(item, dict) and ("message" in item or "error" in item):
                reply = item
                break
            # Product decoding isolates bad entries. Never skip an exchange error.
            if not products and not isinstance(item, (dict, list)):
                break
        else:
            if status == 200:
                return
    reason = reply.get("message", reply.get("error")) if isinstance(reply, dict) else None
    if not isinstance(reason, str) or not reason:
        if status == 200:
            raise FetchError("form", unreadable(TITLE, "expected a list"))
        reason = body[:512].decode(errors="replace")
    detail = reason.lower()
    words = " ".join(re.sub(r"<[^>]*>", " ", reason[:512]).split())
    if status == 429 or "too many requests" in detail or "rate limit" in detail:
        wait = retry_after(headers, TITLE)
        raise FetchError("wait", wait_message(TITLE, words), wait=wait)
    if status == 408 or 500 <= status < 600:
        raise FetchError("retry", retry_message(TITLE, status, words))
    if status == 451 or re.search(r"\b(region|country|geographic|jurisdiction)\b", detail):
        raise FetchError("country", location(TITLE, words))
    if detail == "notfound" or re.search(r"(unknown|invalid) product|product not found", detail):
        raise FetchError("market", f"{TITLE}: {words}")
    raise FetchError("form", unreadable(TITLE, words or f"HTTP {status}"))
