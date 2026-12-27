"""Match a coin pair against the two currency codes in Massive's ticker list."""

import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Literal, NotRequired, TypedDict

from ._ranges import CALENDAR, DAY
from ._request import Refusal
from ._stocks import _integer, _object, _results, _text

_NAME = re.compile(r"(?:X:)?([A-Z0-9]{1,32})(?:[/-]([A-Z0-9]{1,32}))?")
TICKER = re.compile(r"X:[A-Z0-9]{2,64}")


class Coin(TypedDict):
    kind: Literal["spot"]
    symbol: str
    base: str
    quote: str
    name: str
    mintick: None
    min_quantity: None
    first_day: None
    delisted_day: NotRequired[str | None]


def coin_name(name: str) -> tuple[str, str | None]:
    """Keep the requested split so AB/CDE cannot silently turn into ABC/DE."""
    if not isinstance(name, str) or not name.isascii():
        raise Refusal("invalid_request")
    match = _NAME.fullmatch(name.strip().upper())
    if not match:
        raise Refusal("invalid_request")
    left, right = match.groups()
    ticker = "X:" + left + (right or "")
    if not TICKER.fullmatch(ticker):
        raise Refusal("invalid_request")
    return ticker, left if right else None


def _currency(value: object) -> str:
    code = _text(value)
    if not re.fullmatch(r"[a-zA-Z0-9]{1,32}", code):
        raise ValueError("Invalid currency code.")
    return code.upper()


def _last_day(value: object) -> str | None:
    if value is None:
        return None
    stamp = _text(value)
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:[0-5]\d)",
                        stamp):
        raise ValueError("Invalid last trading time.")
    try:
        return datetime.fromisoformat(stamp).astimezone(UTC).date().isoformat()
    except OverflowError:
        raise ValueError("Last trading time out of range.") from None


def check_last_day(day: object, facts: Mapping[str, object]) -> None:
    """A delisting date includes that UTC day. Compare trades, not week labels."""
    if day is None:
        return
    if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
        raise ValueError("Invalid last trading day.")
    key = "last_trade_day_ms" if facts["timeframe"] in CALENDAR else "last_ms"
    last = facts[key]
    if last is not None and (type(last) is not int
                             or last // DAY > (date.fromisoformat(day) - date(1970, 1, 1)).days):
        raise ValueError("Trade after delisting.")


def coins(page: dict[str, object], ticker: str, *, active: bool = True) -> list[Coin]:
    if page.get("status") != "OK" or "error" in page:
        raise ValueError("Unsuccessful pair listing.")
    count = _integer(page["count"]) if "count" in page else None
    found: list[Coin] = []
    for value in _results(page, count):
        row = _object(value)
        if _text(row.get("ticker")) != ticker or row.get("market") != "crypto":
            continue
        if not isinstance(row.get("active"), bool) or row.get("locale") != "global":
            raise ValueError("Invalid coin market.")
        if row["active"] != active:
            continue
        base = _currency(row.get("base_currency_symbol"))
        quote = _currency(row.get("currency_symbol"))
        if ticker != f"X:{base}{quote}" or base == quote:
            raise ValueError("Ticker and currencies disagree.")
        pair: Coin = {
            "kind": "spot", "symbol": ticker, "name": _text(row.get("name")),
            "base": base, "quote": quote, "mintick": None, "min_quantity": None,
            "first_day": None,
        }
        if not active:
            pair["delisted_day"] = _last_day(row.get("delisted_utc"))
        elif row.get("delisted_utc") is not None:
            raise ValueError("Active pair has a delisting date.")
        found.append(pair)
    return found
