"""Transport shared by downloads in a browser and in Python."""

import json
import time
from collections.abc import Awaitable, Callable
from datetime import UTC
from decimal import Decimal, InvalidOperation
from email.utils import format_datetime, parsedate_to_datetime

Reply = tuple[int, dict[str, str], bytes]
Request = Callable[[str, str, dict[str, str], bytes | None], Awaitable[Reply]]

_MESSAGES = {
    "key": "The key wasn't accepted. Check it for a missing character or a blank, and whether "
           "it has expired.",
    "plan": "Your plan doesn't have these data. Its page says which markets and days it covers.",
    "delayed": "The bars you asked for are too new: late trades can still change them. "
               "Ask for a longer range, or again later.",
    "invalid_request": "Check the market, the bar size and the times. A range lies in one month "
                       "(UTC), begins and ends with a whole bar, and at least one of its bars "
                       "has to be over.",
    "unknown_market": "This market is not in the list of tradeable markets.",
    "ambiguous_market": "More than one pair matches. Specify both currencies, separated by /.",
    "rate_limit": "Too many questions for now: wait before you ask again. wait_until_ms has the "
                  "moment.",
    "unavailable": "No usable answer came: the fault lies with the source, or with your own "
                   "function that asks it. No month was saved.",
    "bad_response": "The answer was cut off or has another form than expected. Ask once more.",
    "quality": "The bars do not match the requested times or price rules.",
}


class Refusal(Exception):
    """An unsuccessful download, without the request or reply in its message."""

    def __init__(
        self, code: str, *, wait_until_ms: int | None = None, per_minute: int | None = None
    ) -> None:
        super().__init__(_MESSAGES[code])
        self.code = code
        self.wait_until_ms = wait_until_ms
        self.per_minute = per_minute


def retry_seconds(value: object, default: int = 60) -> int:
    """Honor either a number of seconds or a date, without rounding a wait down."""
    if not isinstance(value, str) or not value or len(value) > 128:
        return default
    value = value.strip()
    if value.isascii() and value.isdigit():
        return int(value)
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0, int(when.timestamp()) - time.time_ns() // 1_000_000_000)
    except (ValueError, TypeError, OverflowError, OSError):
        return default


def _source_time(value: str | None) -> int | None:
    """Only a complete HTTP date can establish the source's clock."""
    if not isinstance(value, str) or len(value) != 29:
        return None
    try:
        instant = parsedate_to_datetime(value)
        if format_datetime(instant, usegmt=True) == value:
            return int(instant.timestamp()) * 1000
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return None


async def get(
    request: Request, url: str, per_minute: int | None = None, *, decimal: bool = False
) -> tuple[object, int | None]:
    """Fetch a JSON reply once. The caller owns retries and the shared clock."""
    try:
        status, headers, content = await request("GET", url, {}, None)
    except Refusal:
        raise
    except Exception:
        raise Refusal("unavailable") from None
    if status == 401:
        raise Refusal("key")
    if status == 403:
        raise Refusal("plan")
    if status == 429:
        seconds = retry_seconds(headers.get("retry-after"))
        raise Refusal(
            "rate_limit",
            wait_until_ms=time.time_ns() // 1_000_000 + max(seconds, 1) * 1000,
            per_minute=per_minute,
        )
    if status != 200:
        raise Refusal("unavailable")
    try:
        payload = json.loads(content, parse_float=Decimal if decimal else float)
        return payload, _source_time(headers.get("date"))
    except (ValueError, RecursionError, InvalidOperation):
        raise Refusal("bad_response") from None
