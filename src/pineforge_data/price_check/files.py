"""Check text, bytes or a stream of either without opening a path."""

from __future__ import annotations

from collections.abc import Mapping

from ._native import implementation
from .check import PriceCheck
from .reader import File, _read_into
from .report import Facts, Report

# What somebody can answer, and the answers where only these few have a meaning.
_TOLD: dict[str, tuple[object, ...]] = {
    "clock": (), "closing": (), "columns": (), "day_first": (True, False),
    "day_stamp": ("beginning", "end", "unknown"), "decimal": (",", "."), "market": (),
}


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
    return check(file, facts=facts, told=_answers(told), bar=bar, gaps=gaps, prices=prices,
                 asked=asked)


def _answers(told: Mapping[str, object] | None) -> dict[str, object] | None:
    """The answers by the reader's names. A slip must not pass for no answer, or for another."""
    if told is None:
        return None
    answers: dict[str, object] = {}
    for name, answer in told.items():
        # The report asks by the names in _TOLD; the two older spellings stay.
        name = {"dayStamp": "day_stamp", "dayFirst": "day_first"}.get(name, name)
        if name not in _TOLD:
            *names, last = _TOLD
            raise ValueError(f"told has no {name!r}. It can have {', '.join(names)} and {last}")
        if _TOLD[name] and answer is not None and answer not in _TOLD[name]:
            *choices, last = map(repr, _TOLD[name])
            raise ValueError(f"{name} is {', '.join(choices)} or {last}, not {answer!r}")
        if answers.setdefault("dayStamp" if name == "day_stamp" else name, answer) != answer:
            raise ValueError(f"told has two answers to {name}")
    return answers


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
