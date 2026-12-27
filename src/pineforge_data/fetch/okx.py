"""Public OKX v5 instruments and history requests, with UTC bar boundaries."""

import json
import re
import sys
from collections.abc import Iterator
from contextlib import suppress
from decimal import Decimal, InvalidOperation, localcontext
from html.parser import HTMLParser
from typing import NoReturn
from urllib.parse import parse_qs, urlencode

from ._oldest import Question, Replies, discover
from ._types import FetchError, ListingFault, Market, Page, catalogue, retry_after
from ._words import location, page, retry_message, unreadable, wait_message

NAME = "OKX"
TITLE = "OKX"
HOSTS = ["openapi.okx.com"]
TERMS = "https://www.okx.com/help/terms-of-service"
WARNING = ""
PER_MINUTE = 300  # Half the limit of 20 calls per two seconds.
CONCURRENCY = 1
QUIET = False

_API = f"https://{HOSTS[0]}/api/v5"
_INSTRUMENTS = {
    f"{_API}/public/instruments?instType={kind}": kind for kind in ("SPOT", "SWAP")
}
_HISTORY = f"{_API}/market/history-candles"
_LIMIT = 300
_DAY = 86_400_000
_BARS = {
    "1s": ("1s", 1_000),
    "1m": ("1m", 60_000),
    "3m": ("3m", 180_000),
    "5m": ("5m", 300_000),
    "15m": ("15m", 900_000),
    "30m": ("30m", 1_800_000),
    "1h": ("1H", 3_600_000),
    "2h": ("2H", 7_200_000),
    "4h": ("4H", 14_400_000),
    "6h": ("6Hutc", 21_600_000),
    "12h": ("12Hutc", 43_200_000),
    # Nothing longer, as at the other exchanges: a week is made of its days.
    "1d": ("1Dutc", _DAY),
}
SIZES = {size: step for size, (_, step) in _BARS.items()}
_SIZE_BY_BAR = {bar: size for size, (bar, _) in _BARS.items()}


def notes(size: str) -> list[str]:
    if size == "1s":
        return [
            "OKX advertises three months of one-second candles. Older bars may also be available."
        ]
    return []


def _bad(message: str) -> NoReturn:
    raise FetchError("form", unreadable(TITLE, message[:1].lower() + message[1:].rstrip(".")))


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        _bad("Repeated JSON field.")
    return result


class _WaitPage(HTMLParser):
    """Read visible challenge text, falling back to the title on script-only pages."""

    def __init__(self) -> None:
        super().__init__()
        self.title: list[str] = []
        self.text: list[str] = []
        self.in_title = False
        self.hidden = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self.hidden = True
        elif tag == "title":
            self.in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self.hidden = False
        elif tag == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if not self.hidden and data.strip():
            parts = self.title if self.in_title else self.text
            parts.append(data)


def _wait_sentence(body: bytes) -> str:
    page = _WaitPage()
    # Broken markup does not override HTTP 429.
    with suppress(AssertionError, ValueError):
        page.feed(body[:32768].decode(errors="replace"))
    sentence = " ".join(" ".join(page.text or page.title).split())
    return sentence[:512]


def _data(status: int, headers: dict[str, str], body: bytes) -> list[object]:
    try:
        response = json.loads(
            body.decode("utf-8"), object_pairs_hook=_unique, parse_float=Decimal,
            parse_constant=_bad,
        )
    except (ValueError, RecursionError, InvalidOperation, FetchError):
        # A malformed error body must not cancel an HTTP wait or regional refusal.
        response = None
    envelope = response if isinstance(response, dict) else {}
    code = envelope.get("code")
    detail = envelope.get("msg", "")
    words = " ".join(detail.split())[:512] if isinstance(detail, str) else ""
    reason = f"{code}: {words}" if words and code and code != "0" else words
    if status == 451 or code in ("50051", "51024", "51773"):
        if response is None:
            words = _wait_sentence(body)
        raise FetchError("country", location(TITLE, words))
    if status == 429 or code in ("50011", "50040"):
        if status == 429 and response is None:
            reason = _wait_sentence(body)
        raise FetchError("wait", wait_message(TITLE, reason), wait=retry_after(headers, TITLE))
    if code == "51001":
        raise FetchError("market", f"{TITLE}: {reason or 'unknown market'}")
    if (
        status in (408, 425)
        or 500 <= status < 600
        or code in ("50001", "50004", "50013", "50026", "50046")
    ):
        raise FetchError("retry", retry_message(TITLE, status, reason))
    rows = envelope.get("data")
    if status != 200 or code != "0" or not isinstance(detail, str) or not isinstance(rows, list):
        if body[:512].removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<"):
            raise FetchError("form", page(TITLE))
        if response is None:
            _bad("broken JSON")
        raise FetchError("form", unreadable(TITLE, reason or "expected a list in data"))
    return rows


def check(status: int, headers: dict[str, str], body: bytes) -> None:
    """OKX may send a logical failure with HTTP 200 and an empty data array."""
    _data(status, headers, body)


def market_urls() -> list[str]:
    return list(_INSTRUMENTS)


def _step(row: dict[str, object], key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        _bad(f"{key} is missing" if key not in row else f"{key} isn't a number")
    if Decimal(value) <= 0:
        _bad(f"Expected a positive {key}.")
    return value


def _time(row: dict[str, object], key: str) -> int | None:
    value = row.get(key, "")
    if value == "":
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,16}", value):
        _bad(f"Invalid {key} in milliseconds.")
    return int(value)


def _identity(symbol: str, kind: str) -> tuple[str, str, str]:
    """For USD, the linear family is USD_UM; the plain USD swap is inverse."""
    match = re.fullmatch(r"([A-Z0-9]+)-([A-Z0-9]+)(?:_UM)?(?:-SWAP)?", symbol)
    if not match or kind not in ("spot", "perpetual"):
        raise FetchError("market", f"OKX: invalid {kind} identifier {symbol!r}.")
    base, quote = match.groups()
    family = f"{base}-{quote}"
    if kind == "perpetual" and quote == "USD":
        family += "_UM"
    expected = family + ("-SWAP" if kind == "perpetual" else "")
    if symbol != expected or base == quote:
        raise FetchError("market", f"OKX: unsupported {kind} identifier {symbol!r}.")
    ticker = family.replace("-", "") + (".P" if kind == "perpetual" else "")
    return base, quote, ticker


def markets(
    url: str, body: bytes, *, partial: bool = False,
) -> tuple[list[Market | ListingFault], None]:
    expected = _INSTRUMENTS.get(url)
    if expected is None:
        _bad("Unrecognized instruments request.")
    kind = "spot" if expected == "SPOT" else "perpetual"

    def read(row: dict[str, object]) -> Market | None:
        if not isinstance(row, dict) or row.get("instType") != expected:
            _bad(f"Expected a {expected} instrument.")
        state = row.get("state")
        if state in ("test", "preopen"):
            return None
        if state not in ("live", "suspend", "expired", "delisted", "rebase", "post_only"):
            _bad("Unknown instrument state.")
        symbol = row.get("instId")
        if not isinstance(symbol, str):
            _bad("Missing instrument identifier.")
        if kind == "perpetual" and row.get("ctType") == "inverse":
            # A fixed number of quote units cannot be a fixed step in base coins.
            # Do not silently discard a linear instrument mislabeled as inverse.
            family = symbol.removesuffix("-SWAP")
            base, _, quote = family.partition("-")
            if (
                symbol != family + "-SWAP" or not base or not quote or base == quote
                or row.get("uly") != family or row.get("instFamily", family) != family
                or row.get("ctValCcy") != quote or row.get("settleCcy", "") not in ("", base)
            ):
                _bad(f"Inconsistent inverse contract currencies for {symbol}.")
            return None
        base, quote, ticker = _identity(symbol, kind)
        if kind == "spot":
            if (row.get("baseCcy"), row.get("quoteCcy")) != (base, quote):
                _bad(f"Inconsistent currencies for {symbol}.")
        else:
            family = symbol.removesuffix("-SWAP")
            if row.get("uly") != f"{base}-{quote}" or row.get("instFamily", family) != family:
                _bad(f"Inconsistent underlying or family for {symbol}.")
            settlement = "USDⓈ" if quote == "USD" else quote
            if (
                row.get("baseCcy", "") not in ("", base)
                or row.get("quoteCcy", "") not in ("", quote)
                or row.get("settleCcy", "") not in ("", settlement, quote)
            ):
                _bad(f"Inconsistent contract currencies for {symbol}.")
            if row.get("ctType") != "linear" or row.get("ctValCcy") != base:
                _bad(f"Expected a contract valued in {base} for {symbol}.")
        price = _step(row, "tickSz")
        size = _step(row, "lotSz")
        if kind == "perpetual":
            face = _step(row, "ctVal")
            with localcontext() as ctx:
                ctx.prec = len(size) + len(face)
                size = format(Decimal(size) * Decimal(face), "f")
            if "." in size:
                size = size.rstrip("0").rstrip(".")
        first, stop = _time(row, "listTime"), _time(row, "expTime")
        if first is not None and stop is not None and first >= stop:
            _bad(f"Invalid listing interval for {symbol}.")
        return Market(symbol, ticker, base, quote, kind, price, size, first, stop)

    def ticker(symbol: str) -> str:
        if kind == "perpetual":
            return symbol.removesuffix("-SWAP").replace("-", "") + ".P"
        return symbol.replace("-", "")

    return catalogue(_data(200, {}, body), "instId", ticker, read, partial=partial), None


def _validate(market: Market) -> None:
    if market.volume != "base" or _identity(market.symbol, market.kind) != (
        market.base, market.quote, market.ticker
    ):
        raise FetchError("market", "OKX: inconsistent market identifiers or volume unit.")


def _before(market: Market, size: str, stop: int, single: bool) -> Question:
    limit = 1 if single else _LIMIT
    query = urlencode({"instId": market.symbol, "bar": _BARS[size][0],
                       "after": stop, "limit": limit})
    return {"url": f"{_HISTORY}?{query}", "tag": "first-before", "b": stop, "limit": limit}


def oldest(market: Market, size: str, replies: Replies, start: int = 0) -> int | Question | None:
    _validate(market)
    query = urlencode({"instId": market.symbol, "bar": "1Mutc", "limit": _LIMIT})
    month = {"url": f"{_HISTORY}?{query}", "tag": "first-month"}
    return discover(sys.modules[__name__], market, size, replies, 9, start, month)


def _opening_rows(q: Question, headers: dict[str, str], body: bytes) -> list[object]:
    return _data(200, headers, body)


def pages(market: Market, size: str, start_ms: int, stop_ms: int) -> Iterator[Page]:
    _validate(market)
    return _plan(market.symbol, size, start_ms, stop_ms)


def _plan(symbol: str, size: str, start_ms: int, stop_ms: int) -> Iterator[Page]:
    if size not in _BARS:
        _bad(f"Unsupported bar size {size!r}.")
    bar, step = _BARS[size]
    if (
        type(start_ms) is not int or type(stop_ms) is not int
        or not 0 <= start_ms < stop_ms
        or start_ms % step or stop_ms % step
    ):
        _bad(f"Expected whole {size} bars in increasing UTC order.")
    while start_ms < stop_ms:
        end = min(stop_ms, start_ms + _LIMIT * step)
        # Both cursors exclude the supplied timestamp. "after" points into the past.
        query = urlencode({
            "instId": symbol, "bar": bar, "after": end, "before": start_ms - 1,
            "limit": (end - start_ms) // step,
        })
        yield Page(f"{_HISTORY}?{query}", start_ms, end)
        start_ms = end


def tag(market: Market, page: Page) -> str:
    _validate(market)
    query = parse_qs(page.url.partition("?")[2])
    size = _SIZE_BY_BAR.get(query.get("bar", [""])[0], "")
    if page != next(_plan(market.symbol, size, page.start_ms, page.stop_ms)):
        raise FetchError("market", "OKX: request does not match the instrument and range.")
    return f"{market.kind}:{market.symbol}:{size}"


def layout(question: dict[str, object]) -> dict[str, object]:
    """Spot vol is in coins. For swaps vol counts contracts and volCcy counts coins."""
    label = question.get("tag")
    start, stop = question.get("a"), question.get("b")
    if not isinstance(label, str) or type(start) is not int or type(stop) is not int:
        _bad("Unknown candle layout.")
    kind, _, request = label.partition(":")
    symbol, _, size = request.partition(":")
    _identity(symbol, kind)
    page = next(_plan(symbol, size, start, stop))
    if page.url != question.get("url") or page.stop_ms != stop:
        _bad("Candle URL, tag and range disagree.")
    return {
        "format": "json", "path": ["data"], "columns": [0, 1, 2, 3, 4, 5 if kind == "spot" else 6],
        "unit": "ms", "skip": 0, "closed": [8, "1"],
    }
