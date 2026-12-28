"""Read Massive All Tickers and Custom Bars pages decoded with parse_float=Decimal."""

from decimal import Decimal
from typing import Literal, TypedDict


class Listing(TypedDict):
    kind: Literal["stock"]
    symbol: str
    base: str
    quote: Literal["USD"]
    mintick: None
    first_day: None
    name: str
    type: str | None  # As Massive writes it, such as CS for a common share.
    primary_exchange: str | None
    share_class_figi: str | None


_Bar = tuple[int, Decimal, Decimal, Decimal, Decimal, Decimal]


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("Expected a stock data object")
    return value


def _integer(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Expected a non-negative integer")
    return value


def _results(page: dict[str, object], count: int | None) -> list[object]:
    if "results" not in page and count == 0:
        return []
    rows = page.get("results")
    if not isinstance(rows, list):
        raise ValueError("Expected an array of results")
    if count is not None and len(rows) != count:
        raise ValueError("The result count does not match the number of rows")
    return rows


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected non-empty text in a stock listing")
    return value


def _optional_text(value: object) -> str | None:
    """An empty text says as little as a missing one. It must not cost the whole list."""
    return None if value is None or (isinstance(value, str) and not value.strip()) else _text(value)


def listings(payload: object) -> list[Listing]:
    """Keep what is traded in the US, funds and receipts too, in the order of All Tickers."""
    page = _object(payload)
    if page.get("status", "OK") != "OK" or "error" in page:
        raise ValueError("Unsuccessful stock listing response")
    count = _integer(page["count"]) if "count" in page else None
    stocks: list[Listing] = []
    for value in _results(page, count):
        row = _object(value)
        market = _text(row.get("market"))
        locale = _text(row.get("locale"))
        active = row.get("active", False)
        if not isinstance(active, bool):
            raise ValueError("Expected a boolean active flag")
        kind = _optional_text(row.get("type"))
        if market != "stocks" or locale != "us" or not active:
            continue
        ticker = _text(row.get("ticker"))
        stocks.append({
            "kind": "stock", "symbol": ticker, "base": ticker, "quote": "USD",
            "mintick": None, "first_day": None,
            "name": _optional_text(row.get("name")) or ticker, "type": kind,
            "primary_exchange": _optional_text(row.get("primary_exchange")),
            "share_class_figi": _optional_text(row.get("share_class_figi")),
        })
    return stocks


def _number(value: object) -> Decimal:
    if type(value) is int:
        value = Decimal(value)
    if (isinstance(value, Decimal) and value.is_finite() and abs(value.adjusted()) <= 324
            and (not value or float(value) != 0)):
        return value
    raise ValueError("Expected a representable number in a stock bar")


def _bar(value: object) -> _Bar:
    row = _object(value)
    if row.get("otc", False) is not False:
        raise ValueError("Expected a listed stock bar")
    if "n" in row:
        _integer(row["n"])
    if "vw" in row:
        _number(row["vw"])
    timestamp = _integer(row.get("t"))
    if timestamp >= 2**63:
        raise ValueError("Stock bar timestamp must fit a signed 64-bit integer")
    opening = _number(row.get("o"))
    high = _number(row.get("h"))
    low = _number(row.get("l"))
    close = _number(row.get("c"))
    volume = _number(row.get("v"))
    if not (0 < low <= opening <= high and low <= close <= high):
        raise ValueError("Invalid stock bar price range")
    if volume < 0:
        raise ValueError("Stock bar volume cannot be negative")
    return timestamp, opening, high, low, close, volume


def bars(payload: object, symbol: str, adjusted: bool) -> list[_Bar]:
    """Return UTC start milliseconds and unscaled OHLCV without filling gaps."""
    page = _object(payload)
    if page.get("status") not in ("OK", "DELAYED") or "error" in page:
        raise ValueError("Unsuccessful stock bar response")
    if not isinstance(symbol, str) or not symbol.strip() or page.get("ticker") != symbol:
        raise ValueError("Stock bar ticker does not match the request")
    if not isinstance(adjusted, bool) or page.get("adjusted") is not adjusted:
        raise ValueError("Stock bar adjustment does not match the request")
    if "queryCount" in page:
        _integer(page["queryCount"])
    count = _integer(page.get("resultsCount"))
    return [_bar(value) for value in _results(page, count)]
