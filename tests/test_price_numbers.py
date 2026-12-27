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


def _short(value: float, thousands: str, point: str) -> str:
    """With as few decimals as it needs: 1,234 and 1,235.5."""
    whole, _, rest = f"{value:.2f}".partition(".")
    rest = rest.rstrip("0")
    return f"{int(whole):,}".replace(",", thousands) + (point + rest if rest else "")


@pytest.mark.parametrize("quotes", ["where needed", "everywhere"])
@pytest.mark.parametrize("separator", [",", ";", "\t"], ids=["comma", "semicolon", "tab"])
@pytest.mark.parametrize("spelling", SPELLINGS)
def test_a_sign_that_shows_late_is_not_too_late(
    spelling: str, separator: str, quotes: str
) -> None:
    """Whole numbers first, then some that may be grouped, and only then one with decimals."""
    thousands, point = SPELLINGS[spelling]
    for plain, grouped, volume, proof in product(
        (1, 2, 3), (1, 2, 30), ("same", "small", None), (True, False)
    ):
        numbers = [980 + n for n in range(plain)] + [1234 + n for n in range(grouped)]
        numbers += [1235.5, 1236, 990.25] if proof else [991, 1236]
        header = ["time", "open", "high", "low", "close"] + (["volume"] if volume else [])
        lines = [separator.join(header)]
        for n, number in enumerate(numbers):
            cells = [_short(number + move, thousands, point) for move in (0, 1, -1, 0)]
            if volume:
                cells.append(_short(number if volume == "same" else 7, thousands, point))
            cells.insert(0, f"2025-01-{6 + n // 24:02}T{n % 24:02}:00:00Z")
            lines.append(separator.join(
                f'"{cell}"' if quotes == "everywhere" or separator in cell else cell
                for cell in cells
            ))
        file, case = "\n".join(lines) + "\n", (plain, grouped, volume, proof)
        seen = _seen(file)
        kinds = [(fault["kind"], fault["line"]) for fault in seen.faults]
        if "question" in dict(kinds):
            assert seen.faults[0]["values"] == {"ask": "decimal"}, case
        elif thousands == "." and not proof:
            assert kinds == [("decimal_point", plain + 2)], case
        else:
            assert [row["open"] for row in seen.rows] == numbers, case
            assert not seen.faults, case
        told = _seen(file, {"decimal": point})
        assert [row["open"] for row in told.rows] == numbers and not told.faults, case


FILE = """time,open,high,low,close,volume
2025-01-06T09:30Z,10,12,9,11,980
2025-01-06T09:31Z,11,12,9,10,991
2025-01-06T09:32Z,10,12,9,11,1.234
2025-01-06T09:33Z,11,12,9,10,"1.235,5"
"""


def test_a_point_that_was_read_as_decimals_is_asked_about_when_a_comma_proves_them() -> None:
    seen = _seen(FILE)
    assert [(fault["kind"], fault["line"]) for fault in seen.faults] == [("question", 4)]
    assert seen.faults[0]["values"] == {"ask": "decimal"}
    comma = _seen(FILE, {"decimal": ","})
    assert [row["volume"] for row in comma.rows] == [980, 991, 1234, 1235.5] and not comma.faults
    point = _seen(FILE, {"decimal": "."})
    assert [(fault["kind"], fault["line"]) for fault in point.faults] == [("number", 5)]


def test_a_quoted_number_waits_for_the_sign_or_is_named() -> None:
    quoted = FILE.replace("1.234", '"1.234"')
    seen = _seen(quoted)
    assert [row["volume"] for row in seen.rows] == [980, 991, 1234, 1235.5] and not seen.faults
    open_end = _seen(quoted.replace('"1.235,5"', "992"))
    assert [(fault["kind"], fault["line"]) for fault in open_end.faults] == [("decimal_point", 4)]


@pytest.mark.parametrize(("last", "kinds"), [
    ('"1,235.5"', []), ("1235.5", []), ("0.5", []), ("12", ["decimal_point"]),
])
def test_points_before_decimals_are_not_asked_about(last: str, kinds: list[str]) -> None:
    file = FILE.replace("1.234", "157.123").replace('"1.235,5"', last)
    seen = _seen(file)
    assert [row["volume"] for row in seen.rows][:3] == [980, 991, 157.123]
    assert len(seen.rows) == 4 and [fault["kind"] for fault in seen.faults] == kinds
