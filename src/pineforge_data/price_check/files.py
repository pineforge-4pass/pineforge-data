"""Check text, bytes or a stream of either without opening a path."""

from __future__ import annotations

from collections.abc import Mapping

from ._native import implementation
from .check import PriceCheck
from .reader import File, _read_into
from .report import Facts, Report


def check_file(
    file: File,
    *,
    facts: Facts | None = None,
    told: Mapping[str, object] | None = None,
    bar: str | None = None,
    gaps: str | None = None,
    prices: str | None = None,
    asked: Mapping[str, int | None] | None = None,
) -> Report:
    """Return a price report, stopping at any question that requires an answer."""
    check = implementation("check_file", _check_file)
    return check(file, facts=facts, told=told, bar=bar, gaps=gaps, prices=prices, asked=asked)


def _check_file(
    file: File,
    *,
    facts: Facts | None = None,
    told: Mapping[str, object] | None = None,
    bar: str | None = None,
    gaps: str | None = None,
    prices: str | None = None,
    asked: Mapping[str, int | None] | None = None,
) -> Report:
    """Run the entire Python check without entering the optional core again."""
    check = PriceCheck(facts=facts, bar=bar, gaps=gaps, prices=prices, asked=asked)
    _read_into(check, file, facts=facts, told=told, bar=bar)
    return check.end()
