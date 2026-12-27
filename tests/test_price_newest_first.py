"""Many pages give their bars newest first. Such a file is in order, however long it is."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from pineforge_data.price_check import PriceCheck, check_file, reader

START = 1_704_067_200  # 1 January 2024, 00:00 UTC
FACTS = {"timezone": "UTC", "session": "24x7", "mintick": 1}


def _lines(minutes: list[int]) -> Iterator[str]:
    yield "Unix,Open,High,Low,Close,Volume\n"
    for n in minutes:
        a, b = 100 + n * 7 % 13, 100 + (n + 1) * 7 % 13
        yield f"{START + 60 * n},{a},{max(a, b) + 1},{min(a, b) - 1},{b},{n % 9 + 1}\n"


def test_a_year_of_minutes_newest_first_is_in_order() -> None:
    report = check_file(_lines(list(range(525_599, -1, -1))), facts=FACTS)
    assert report["findings"] == []
    assert report["data"]["rows"] == 525_600


def _heard(minutes: list[int], monkeypatch: pytest.MonkeyPatch) -> tuple[list[Any], Any]:
    monkeypatch.setattr(reader, "_BLOCK_ROWS", 3, raising=False)
    bars: list[Any] = []
    check = PriceCheck(facts=FACTS)
    reader.read_into(check, _lines(minutes), facts=FACTS, hear=lambda bar, _: bars.append(bar))
    return bars, check.end()


@pytest.mark.parametrize("count", [2, 3, 4, 5, 6, 7, 11, 12, 13])
def test_every_bar_comes_once_and_in_time(
    count: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whether the last block is full, begun or empty."""
    bars, report = _heard(list(range(count - 1, -1, -1)), monkeypatch)
    assert [bar["time"] for bar in bars] == [(START + 60 * n) * 1000 for n in range(count)]
    assert [bar["line"] for bar in bars] == list(range(count + 1, 1, -1))
    assert report["data"]["rows"] == count


@pytest.mark.parametrize("at", [1, 2, 3, 6, 7, 9])
def test_one_bar_out_of_its_place_is_named(at: int, monkeypatch: pytest.MonkeyPatch) -> None:
    minutes = list(range(10, -1, -1))
    minutes[at], minutes[at + 1] = minutes[at + 1], minutes[at]
    bars, report = _heard(minutes, monkeypatch)
    assert [bar["time"] for bar in bars] == [(START + 60 * n) * 1000 for n in minutes[::-1]]
    (fault,) = report["findings"]
    assert (fault["kind"], fault["grade"], fault["count"]) == ("times_back", "stop", 1)
    assert [place["line"] for place in fault["places"]] == [at + 2]


def test_a_file_that_goes_up_behind_its_first_rows_is_read_as_it_stands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    minutes = [30, 29, 28, 27, *range(20)]
    bars, report = _heard(minutes, monkeypatch)
    assert [bar["time"] for bar in bars] == [(START + 60 * n) * 1000 for n in minutes]
    assert any(item["kind"] == "times_back" for item in report["findings"])
