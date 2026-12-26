"""Numbers in every common spelling: read right, or asked about, or named. Never silently wrong."""

from __future__ import annotations

from collections.abc import Mapping
from itertools import product

import pytest

from pineforge_data.price_check import Fault, Row
from pineforge_data.price_check.reader import read_into

ROWS = 40
SPELLINGS = {  # The sign between thousands, and the one before the decimals.
    "23,412.50": (",", "."), "23.412,50": (".", ","), "23 412.50": (" ", "."),
    "23 412,50": (" ", ","), "23'412.50": ("'", "."), "23\u2019412,50": ("\u2019", ","),
    "23412.50": ("", "."), "23412,50": ("", ","),
}


class Seen:
    def __init__(self) -> None:
        self.rows: list[Row] = []
        self.faults: list[Fault] = []

    def row(self, bar: Row, /) -> None:
        self.rows.append(bar)

    def fault(self, fault: Fault, /) -> None:
        self.faults.append(fault)

    def read(self, bar: Row, /) -> None: ...


def _seen(file: str, told: Mapping[str, object] | None = None) -> Seen:
    seen = Seen()
    read_into(seen, file, told=told)
    return seen


def _written(units: int, decimals: int, thousands: str, point: str) -> str:
    """2341250 with two decimals is 23,412.50."""
    whole, rest = divmod(units, 10**decimals)
    text = f"{whole:,}".replace(",", thousands)
    return text + (f"{point}{rest:0{decimals}}" if decimals else "")


def _file(
    digits: int, spelling: str, decimals: int, volume: str | None, separator: str
) -> tuple[str, list[float], list[int]]:
    """Forty bars around 9, 95, 950 up to 950,000, so that some files cross a thousand."""
    thousands, point = SPELLINGS[spelling]
    unit = 10**decimals
    base = 95 * 10 ** (digits - 2) * unit if digits > 1 else 9 * unit
    header = ["time", "open", "high", "low", "close"] + (["volume"] if volume else [])
    lines, opens, traded = [separator.join(header)], [], []
    for n in range(ROWS):
        opening = base + (n * 37 % 100) * max(1, base // 1000)
        opens.append(opening / unit)
        traded.append(900 + n * 611)
        cells = [_written(opening + move, decimals, thousands, point) for move in (0, 1, -1, 0)]
        if volume:
            sign = thousands if volume == "grouped" else ""
            cells.append(_written(traded[-1], 0, sign, point))
        if separator == ",":
            cells = [f'"{cell}"' if "," in cell else cell for cell in cells]
        lines.append(separator.join([str(1740960000 + 3600 * n), *cells]))
    return "\n".join(lines) + "\n", opens, traded


@pytest.mark.parametrize("digits", range(1, 7))
@pytest.mark.parametrize("spelling", SPELLINGS)
def test_a_number_is_never_silently_wrong(digits: int, spelling: str) -> None:
    for decimals, volume, separator in product((0, 2, 3), ("grouped", "plain", None), ",;\t"):
        if separator == "," and spelling == "23.412,50" and not decimals:
            continue  # In a file separated by commas a point is taken for the decimal sign.
        file, opens, traded = _file(digits, spelling, decimals, volume, separator)

        def right(seen: Seen) -> bool:
            volumes = [row["volume"] for row in seen.rows]
            return [row["open"] for row in seen.rows] == pytest.approx(opens) and (  # noqa: B023
                not volume or volumes == pytest.approx(traded)  # noqa: B023
            )

        case = (decimals, volume, separator, file.splitlines()[1:3])
        seen = _seen(file)
        said = {fault["kind"] for fault in seen.faults}
        if "question" in said:
            assert seen.faults[0]["values"] == {"ask": "decimal"}, case
        else:
            assert right(seen) or said == {"decimal_point"}, case
            assert said <= {"decimal_point"}, case
        assert right(_seen(file, {"decimal": SPELLINGS[spelling][1]})), case
