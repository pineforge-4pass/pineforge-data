"""Changing market facts after a read must agree with starting with those facts."""

from __future__ import annotations

import json
import math
import re
from array import array
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import pytest

if TYPE_CHECKING:
    from pineforge_data.price_check import Facts, Finding, PriceCheck, Report, Row

CASES = sorted((Path(__file__).with_name("price_check") / "cases").iterdir())
ALTERNATIVES: tuple[Facts | None, ...] = (
    None,
    {"timezone": "America/New_York", "session": "0930-1600", "mintick": 0.01},
    {"timezone": "Etc/UTC", "session": "24x7", "mintick": 0.1},
    {
        "timezone": "Asia/Taipei",
        "session": "1500-0500,0845-1345",
        "session_holidays": [20250303],
        "mintick": 1,
    },
    {"timezone": "America/Chicago", "session": "1700-1600", "mintick": 0.25},
    {"timezone": "Europe/Berlin", "mintick": 1e-8},
    {"mintick": 0.05},
)


def _exact(value: object) -> str:
    return json.dumps(value, sort_keys=True, allow_nan=False)


def _inputs(case: Path) -> tuple[bytes, tuple[Facts | None, ...], dict[str, Any]]:
    options = case / "options.json"
    original = json.loads((case / "facts.json").read_bytes())
    return (
        (case / "file.csv").read_bytes(),
        (original, *ALTERNATIVES),
        json.loads(options.read_bytes()) if options.exists() else {},
    )


def _read_once(
    data: bytes,
    facts: Facts | None,
    *,
    told: Mapping[str, object] | None = None,
    **options: Any,
) -> tuple[Report, PriceCheck | None]:
    """Keep a check only when the file supplies unambiguous intraday openings."""
    from pineforge_data.price_check import PriceCheck
    from pineforge_data.price_check.reader import read_into

    check = PriceCheck(facts=facts, **options)
    reading = read_into(check, data, facts=facts, told=told)
    report = check.end()
    if reading.fault is not None or reading.question is not None or reading.dated:
        return report, None
    if not re.fullmatch(r"[0-9]+S?", report["data"]["bar"] or ""):
        return report, None
    return report, check


@pytest.mark.parametrize("case", CASES, ids=lambda path: path.name)
def test_each_file_with_other_markets(case: Path) -> None:
    from pineforge_data.price_check import check_file

    data, markets, options = _inputs(case)
    fresh = [check_file(data, facts=facts, **options) for facts in markets]
    for index, initial in enumerate(markets[:3]):
        first, check = _read_once(data, initial, **options)
        assert _exact(first) == _exact(fresh[index]), initial
        interval = fresh[index]["data"]["bar"]
        intraday = interval is not None and not interval.endswith(("D", "W", "M"))
        if not intraday or fresh[index]["verdict"] == "stop":
            assert check is None, initial
            continue
        assert check is not None, initial
        for facts, expected in zip(markets, fresh, strict=True):
            assert _exact(check.end(facts)) == _exact(expected), (initial, facts)


def test_most_readings_can_be_used_again() -> None:
    reusable = 0
    for case in CASES:
        data, markets, options = _inputs(case)
        for initial in markets[:3]:
            _, check = _read_once(data, initial, **options)
            reusable += check is not None
    assert reusable > 60


ROWS = 9_000
START = datetime(2025, 1, 6, tzinfo=UTC)
TICKS = (0.01, 0.05, 0.1, 0.25, 0.5, 1, 5, 25, 3, 1e-4, 1e-8, 0.03125, 0.015)
Quote = Callable[[int, int], float]
Field = Literal["open", "high", "low", "close"]
FIELDS: tuple[Field, ...] = ("open", "high", "low", "close")


def _minutes(quote: Quote) -> list[Row]:
    start_ms = int(START.timestamp()) * 1000
    rows: list[Row] = []
    for index in range(ROWS):
        opening = index * 37 % 211
        closing = (opening + 37) % 211
        rows.append(
            {
                "line": index + 2,
                "time": start_ms + index * 60_000,
                "open": quote(opening, index),
                "high": quote(max(opening, closing) + 3, index),
                "low": quote(min(opening, closing) - 2, index),
                "close": quote(closing, index),
                "volume": 1,
            }
        )
    return rows


def _feed(rows: list[Row], facts: Facts | None = None) -> PriceCheck:
    from pineforge_data.price_check import PriceCheck

    check = PriceCheck(facts=facts)
    for row in rows:
        check.row(row.copy())
    return check


def _single(value: float) -> float:
    return array("f", [value])[0]


def _aligned(value: float, tick: float) -> bool:
    units = value / tick
    if not math.isfinite(units):
        return False
    integer, fraction = divmod(units, 1.0)
    if min(fraction, 1 - fraction) <= 1e-6 + 1e-15 * abs(units):
        return True
    candidate = (integer + (fraction >= 0.5)) * tick
    return _single(value) == value == _single(candidate)


def _stamp(index: int) -> str:
    return (START + timedelta(minutes=index)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _expected_misses(rows: list[Row], tick: float, omit_zeros: bool) -> dict[str, object] | None:
    """Group each column separately, then merge runs in row and column order."""
    included = [not omit_zeros or row["low"] != 0 for row in rows]
    runs: list[tuple[int, Field, int]] = []
    for field in FIELDS:
        misses = [
            use and not _aligned(row[field], tick) for use, row in zip(included, rows, strict=True)
        ]
        start = 0
        for missed, group in groupby(misses):
            length = sum(1 for _ in group)
            if missed:
                runs.append((start, field, length))
            start += length
    if not runs:
        return None
    runs.sort(key=itemgetter(0))
    return {
        "count": sum(length for _, _, length in runs),
        "of": 4 * sum(included),
        "places": [
            {
                "line": start + 2,
                "column": field,
                "count": length,
                "from": _stamp(start),
                "to": _stamp(start + length - 1),
            }
            for start, field, length in runs[:20]
        ],
        "more_places": max(0, len(runs) - 20),
    }


def _off_step(report: Report) -> Finding | None:
    return next((item for item in report["findings"] if item["kind"] == "off_step"), None)


def _check_tick(
    check: PriceCheck, rows: list[Row], tick: float, *, omit_zeros: bool = False
) -> Finding | None:
    facts: Facts = {"mintick": tick}
    report = check.end(facts)
    assert _exact(report) == _exact(_feed(rows, facts).end()), tick
    actual = _off_step(report)
    expected = _expected_misses(rows, tick, omit_zeros)
    if expected is None:
        assert actual is None, tick
    else:
        assert actual is not None, tick
        observed = {key: value for key, value in actual.items() if key in expected}
        assert _exact(observed) == _exact(expected), tick
    return actual


def _cents(level: int, _index: int) -> float:
    return (5_000_000 + level) / 100


def _quarters(level: int, _index: int) -> float:
    return (20_000 + level) / 4


@pytest.mark.parametrize(
    ("quote", "affected"),
    [
        pytest.param(_cents, 10, id="cents"),
        pytest.param(_quarters, 7, id="quarters"),
        pytest.param(lambda level, _: 17_000 + level, 4, id="integers"),
        pytest.param(lambda level, _: 17_000 + 10 * level, 3, id="tens"),
        pytest.param(lambda level, _: (2 * level - 199) / 100, 10, id="across-zero"),
        pytest.param(lambda level, _: (1234 + level) / 1e8, 11, id="eight-decimal-places"),
        pytest.param(lambda level, _: _single((18_700 + level) / 100), 10, id="float32"),
        pytest.param(lambda level, _: (100 + level) * math.pi / 3, 13, id="full-precision"),
        pytest.param(lambda level, _: (100 + level) * 0.9871363, 12, id="seven-decimal-places"),
        pytest.param(
            lambda level, index: ((9_000_000 if index % 1000 == 999 else 5_000_000) + level) / 100,
            10,
            id="jumps-beyond-16-bits",
        ),
        pytest.param(lambda level, _: (300_000_000_000 + level) / 100, 10, id="beyond-32-bits"),
        pytest.param(
            lambda level, index: (50_000 + level) * (0.98713 if index < ROWS // 2 else 1),
            12,
            id="first-half-adjusted",
        ),
        pytest.param(
            lambda level, index: 1e308 if index < 3 else _cents(level, index),
            13,
            id="cents-after-overflow",
        ),
        pytest.param(
            lambda level, index: (
                9_007_199_254_740_000.0 + 7 * level if index < 3 else _cents(level, index)
            ),
            10,
            id="cents-after-sixteen-digits",
        ),
        pytest.param(
            lambda level, index: level + (17_000.5 if index == ROWS - 1 else 17_000),
            5,
            id="last-row-only",
        ),
    ],
)
def test_tick_given_later_matches_a_price_by_price_count(quote: Quote, affected: int) -> None:
    rows = _minutes(quote)
    check = _feed(rows)
    initial = check.end()
    assert _off_step(initial) is None
    original = _exact(initial)
    assert sum(_check_tick(check, rows, tick) is not None for tick in TICKS) == affected
    assert _exact(check.end()) == original


def test_zero_price_rows_are_omitted_unless_a_price_is_negative() -> None:
    rows = _minutes(_quarters)
    for index in range(5, ROWS, 700):
        rows[index]["low"] = 0
    check = _feed(rows)
    assert sum(_check_tick(check, rows, tick, omit_zeros=True) is not None for tick in TICKS) == 7
    rows[8_000]["low"] = -1
    check = _feed(rows)
    assert sum(_check_tick(check, rows, tick) is not None for tick in TICKS) == 7


def test_tick_grade_depends_on_both_ends_of_the_file() -> None:
    def grade(adjusted: Callable[[int], bool]) -> str:
        rows = _minutes(lambda level, index: (50_000 + level) * (0.98713 if adjusted(index) else 1))
        check = _feed(rows)
        check.end()
        finding = _check_tick(check, rows, 1)
        assert finding is not None
        return finding["grade"]

    assert grade(lambda _: True) == "wrong"
    assert grade(lambda index: index < 6_000) == "note"
    assert grade(lambda index: index >= 6_000) == "note"
    assert grade(lambda index: 100 < index < 8_900) == "note"
    assert grade(lambda index: index < 30 or index >= 8_970) == "wrong"
