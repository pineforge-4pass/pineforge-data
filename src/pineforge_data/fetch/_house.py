"""Translate a venue's request plans and catalogue into native downloader callbacks."""

import math
import re
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from types import ModuleType
from typing import Any

from ._types import FetchError, ListingFault, Market, Page, checked_pages

Record = dict[str, Any]


def _step(text: str | None) -> str:
    try:
        if (
            isinstance(text, str)
            and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", text)
            and Decimal(text) > 0
        ):
            return text
    except InvalidOperation:
        pass
    raise FetchError("form", "The market needs an exact positive price and size step.")


def _market(item: Record) -> Market:
    if "fault" in item:
        raise FetchError("market", f"{item['tv']}: {item['fault']}")
    return Market(
        item["id"], item["tv"], item["base"], item["quote"], item["kind"],
        item["price_step"], item["size_step"], item["first_ms"], item["end_ms"],
        item["volume_unit"],
    )


class House:
    """An adapter is a set of pure callbacks. Network and file state belong to the caller."""

    def __init__(self, source: ModuleType) -> None:
        self.source = source

    def notes(self, size: str) -> list[str]:
        notes = [self.source.WARNING] if self.source.WARNING else []
        if hasattr(self.source, "notes"):
            notes.extend(self.source.notes(size))
        return notes

    def size_label(self, size: str) -> str:
        return str(getattr(self.source, "SIZE_LABELS", {}).get(size, size))

    def first_trade_ms(self, body: bytes) -> int | None:
        stamp: int | None = self.source.first_trade_ms(body)
        return stamp

    def spot_only(self, size: str) -> bool:
        return size in getattr(self.source, "SPOT_ONLY", ())

    def explain(self, code: str, words: str, market: str) -> str:
        if hasattr(self.source, "explain"):
            return str(self.source.explain(code, words, market))
        return words

    def describe(self) -> Record:
        source = self.source
        facts: Record = {
            "name": source.NAME, "title": source.TITLE,
            "sizes": dict(source.SIZES), "terms": source.TERMS,
            "quiet": source.QUIET, "volume_unit": "base", "per_minute": source.PER_MINUTE,
            "concurrency": source.CONCURRENCY, "hosts": list(source.HOSTS),
            "notes": [source.WARNING] if source.WARNING else [],
        }
        if hasattr(source, "ANCHOR_MS"):
            facts["anchor_ms"] = dict(source.ANCHOR_MS)
        return facts

    def markets(self) -> list[Record]:
        return [{"url": url, "tag": "markets"} for url in self.source.market_urls()]

    def _listing(self, market: Market | ListingFault) -> Record:
        if isinstance(market, ListingFault):
            return {"id": market.symbol, "tv": market.ticker, "fault": market.fault}
        item: Record = {
            "id": market.symbol, "tv": market.ticker, "base": market.base,
            "quote": market.quote, "kind": market.kind, "price_step": _step(market.price_step),
            "size_step": _step(market.size_step), "first_ms": market.first_ms,
            "end_ms": market.stop_ms, "volume_unit": market.volume,
        }
        if hasattr(self.source, "sizes_for"):
            item["sizes"] = list(self.source.sizes_for(market))
        return item

    def read_markets(self, question: Record, headers: dict[str, str], body: bytes) -> Record:
        # The downloader checks usability after joining every category and page.
        if len(self.source.market_urls()) > 1:
            rows, following = self.source.markets(question["url"], body, partial=True)
        else:
            rows, following = self.source.markets(question["url"], body)
        return {
            "items": [self._listing(row) for row in rows],
            "next": {"url": following, "tag": "markets"} if following else None,
        }

    def oldest(
        self, market: Record, size: str, replies: list[tuple[Record, dict[str, str], bytes]],
        start: int = 0, end: int | None = None, exchange_ms: int | None = None,
    ) -> int | Record | None:
        listing = _market(market)
        if hasattr(self.source, "oldest"):
            result: int | Record | None = self.source.oldest(
                listing, size, replies, start, end, exchange_ms,
            )
            return result
        if listing.first_ms is not None:
            step = self.source.SIZES[size]
            anchor = getattr(self.source, "ANCHOR_MS", {}).get(size, 0)
            if not (listing.first_ms - anchor) % step:
                return listing.first_ms
        return None

    def _question(self, listing: Market, page: Page) -> Record:
        return {
            "url": page.url, "a": page.start_ms, "b": page.stop_ms,
            "tag": self.source.tag(listing, page),
        }

    def questions(
        self, market: Record, size: str, a: int, b: int, retry_gap: bool
    ) -> Iterator[Record]:
        listing = _market(market)
        source = self.source
        if size not in source.SIZES or size not in market.get("sizes", source.SIZES):
            raise FetchError("size", f"{size} is unavailable for {listing.ticker}.")
        planner = source.pages if retry_gap else getattr(source, "archive_pages", source.pages)
        pages = planner(listing, size, a, b)
        for page in checked_pages(pages, a, b, source.SIZES[size]):
            question = self._question(listing, page)
            if page.checksum_url is not None:
                if retry_gap:
                    raise FetchError("form", "A gap must be checked directly.")
                question["checksum_url"] = page.checksum_url
                question["fallback"] = list(self.questions(
                    market, size, page.start_ms, page.stop_ms, True,
                ))
            yield question

    def layout(self, question: Record) -> Record:
        return dict(self.source.layout(question))

    def fresh(self, question: Record, attempt: int) -> Record | None:
        """Ask the adapter for another route to the same candle page, if safe."""
        if type(attempt) is not int or not 1 <= attempt <= 3:
            return None
        if question.get("tag") == "markets" or not hasattr(self.source, "fresh"):
            return None
        url: str | None = self.source.fresh(question, attempt)
        return None if url is None else {**question, "url": url}

    def classify(
        self, question: Record, status: int, headers: dict[str, str], body: bytes
    ) -> Record:
        try:
            if "checksum_url" in question and hasattr(self.source, "check_archive"):
                self.source.check_archive(question, status, headers, body)
            elif hasattr(self.source, "check_question"):
                self.source.check_question(question, status, headers, body)
            else:
                try:
                    self.source.check(status, headers, body)
                except FetchError as error:
                    if (question.get("tag") == "first-before" and status == 200
                            and error.code in ("form", "market")):
                        return {"kind": "missing", "message": str(error)}
                    raise
                if hasattr(self.source, "check_identity"):
                    self.source.check_identity(question, body)
        except FetchError as error:
            kind = {
                "country": "region", "form": "format", "market": "market",
                "wait": "wait", "retry": "retry", "missing": "missing",
            }.get(error.code, "format")
            result: Record = {"kind": kind, "message": str(error)}
            if kind == "wait" and error.wait is not None:
                if not 0 <= error.wait <= 2**64 - 1:
                    return {"kind": "format", "message": "The retry delay is out of range."}
                result["seconds"] = math.ceil(error.wait)
                if error.restart_seconds is not None:
                    result["restart_seconds"] = error.restart_seconds
            return result
        return {"kind": "ok"}
