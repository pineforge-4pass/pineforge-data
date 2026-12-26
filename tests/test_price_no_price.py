"""Neither the JSON nor the text report should disclose a price or volume."""

from __future__ import annotations

import json
import re
from decimal import ROUND_HALF_UP, Decimal, localcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from pineforge_data.price_check import Report

CASES = sorted((Path(__file__).with_name("price_check") / "cases").iterdir())
CLOCK = r"[0-9]{2}:[0-9]{2}"
TIMESTAMPS = re.compile(
    rf"\b[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}T{CLOCK}:[0-9]{{2}}(?:\.[0-9]{{3}})?Z"
    rf"|\b[0-9]{{1,2}} [A-Z][a-z]+ [0-9]{{4}} {CLOCK}(?::[0-9]{{2}})?\b",
    re.ASCII,
)


def _mark_columns(data: bytes) -> tuple[bytes, set[float]]:
    """Scale numeric fields without repairing damaged bytes or resolving ambiguous decimals."""
    delimiter = next((sign for sign in (b";", b",") if sign in data), b" ")
    decimal_comma = delimiter == b";" and b"," in data
    ambiguous = delimiter == b";" and not decimal_comma
    price, volume = (43.215, 47.53) if ambiguous else (731.915, 739.13)
    markers: set[float] = set()

    def replace(cell: bytes, factor: float) -> bytes:
        plain = cell.replace(b".", b"").replace(b",", b".", 1) if decimal_comma else cell
        if len(cell) > 32 or not re.fullmatch(rb"-?[0-9]+(?:\.[0-9]+)?", plain):
            return cell
        value = float(plain)
        if not value:
            return cell
        scaled = f"{Decimal.from_float(value * factor):.3f}"
        markers.add(float(scaled))
        if not ambiguous:
            scaled = scaled.rstrip("0").rstrip(".")
        if decimal_comma:
            scaled = scaled.replace(".", ",")
        return scaled.encode("ascii")

    lines = data.split(b"\n")
    with localcontext(rounding=ROUND_HALF_UP):
        for index, line in enumerate(lines):
            fields = line.split(delimiter)
            for column in range(1, min(len(fields), 6)):
                fields[column] = replace(fields[column], volume if column == 5 else price)
            lines[index] = delimiter.join(fields)
    return b"\n".join(lines), markers


def _spellings(value: float) -> re.Pattern[str]:
    """Recognize the leading digits, as well as rounded or abbreviated amounts."""
    magnitude = Decimal.from_float(abs(value))
    forms: set[str] = set()
    with localcontext(rounding=ROUND_HALF_UP):
        prefix = f"{magnitude:.8e}".replace(".", "")[:5]
        for decimals in range(1, 5):
            rounded = Decimal(f"{magnitude:.{decimals}e}").normalize()
            grouped = f"{rounded:,.3f}".rstrip("0").rstrip(".")
            scientific = f"{rounded:e}"
            forms.update(
                (
                    f"{rounded:f}",
                    grouped,
                    grouped.translate(str.maketrans(",.", ".,")),
                    scientific,
                    scientific.replace("+", ""),
                    str(float(rounded) / 1000).removesuffix(".0") + "k",
                )
            )
    patterns = [r"[^0-9]?".join(prefix), *(re.escape(form) for form in sorted(forms))]
    return re.compile("|".join(patterns), re.IGNORECASE)


def test_recognizes_prices_in_different_formats_but_ignores_times() -> None:
    price = _spellings(73_191.5)
    for sample in (
        "73191.5",
        "73191.50",
        "73,191.5",
        "73.191,5",
        "73 191,5",
        "73'191.5",
        "7.31915e4",
        "7.31915E+04",
        "731915",
        "73192",
        "73,192",
        "73190",
        "73200",
        "73.2k",
        "7.3e+4",
        "73.000",
    ):
        line = f"7 March 2025 19:15 {sample} 2025-03-07T14:31:00Z"
        assert price.search(TIMESTAMPS.sub("TIME", line)), sample
    for other in (
        "line 731: 7 March 2025 19:15 UTC, 3 bars",
        "-90 percent",
        "1:20",
        "2025-03-07T14:31:00Z",
    ):
        assert price.search(other) is None, other
    assert _spellings(301_431.9).search("2025-01-30T14:30:00Z")
    text = '"from":"2025-01-30T14:30:00Z", 30 January 2025 14:30 UTC, 9 April 2025 09:30:15 to'
    assert TIMESTAMPS.sub("TIME", text) == '"from":"TIME", TIME UTC, TIME to'


def _check_marked(data: bytes, **options: Any) -> tuple[Report, set[float]]:
    from pineforge_data.price_check import check_file

    marked, markers = _mark_columns(data)
    return check_file(marked, **options), markers


def _case_report(case: Path) -> tuple[Report, set[float]]:
    options = case / "options.json"
    return _check_marked(
        (case / "file.csv").read_bytes(),
        facts=json.loads((case / "facts.json").read_bytes()),
        **(json.loads(options.read_bytes()) if options.exists() else {}),
    )


def _assert_no_values(report: Report, markers: set[float]) -> None:
    from pineforge_data.price_check import report_text

    findings = []
    text = report_text(report)
    for item in report["findings"]:
        if item["kind"] == "off_step" and item["of"] == 4 * report["data"]["rows"]:
            count = f" of {item['of']:,} prices "
            replacement = " of the checked prices "
            findings.append({
                **item, "of": "four prices per bar",
                "text": item["text"].replace(count, replacement, 1),
            })
            text = text.replace(count, replacement, 1)
        else:
            findings.append(item)
    encoded = json.dumps(
        {**report, "facts": None, "findings": findings},
        separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    )
    contents = TIMESTAMPS.sub("TIME", encoded + "\n" + text)
    for marker in sorted(markers):
        assert _spellings(marker).search(contents) is None, marker


def test_a_price_prefix_matching_a_verified_count_still_fails_in_text() -> None:
    from pineforge_data.price_check import check_file

    rows = 3_123
    marker = float(f"{4 * rows}37.81")
    report = check_file(
        "time,open,high,low,close,volume\n" + "".join(
            f"{1_700_000_000 + minute * 60},3,4.1,2,3,10\n" for minute in range(rows)
        ),
        facts={"mintick": 1}, bar="1",
    )
    finding = next(item for item in report["findings"] if item["kind"] == "off_step")
    assert finding["of"] == 4 * rows
    assert finding["count"] == rows
    _assert_no_values(report, {marker})
    finding["text"] += f" {marker}"
    with pytest.raises(AssertionError):
        _assert_no_values(report, {marker})


@pytest.mark.parametrize("case", CASES, ids=lambda path: path.name)
def test_report_does_not_disclose_file_values(case: Path) -> None:
    report, markers = _case_report(case)
    lines = (case / "file.csv").read_bytes().splitlines()
    assert bool(markers) == any(line.strip() for line in lines[1:])
    _assert_no_values(report, markers)


def test_every_kind_of_finding_is_checked() -> None:
    from pineforge_data.price_check import KINDS

    expected = {
        item["kind"]
        for case in CASES
        for item in json.loads((case / "report.json").read_bytes())["findings"]
    }
    seen = {item["kind"] for case in CASES for item in _case_report(case)[0]["findings"]}
    assert seen == expected

    daily = ["time,open,high,low,close,volume"]
    for day in range(6, 26):
        daily.append(f"2025-01-{day:02}T12:00:00Z,100,104,99,102,{40 if day < 16 else 40_000}")
    report, markers = _check_marked(
        "\n".join(daily).encode("ascii"),
        bar="D",
        facts={"timezone": "UTC", "session": "24x7"},
        asked={"from": 1_735_689_600_000},
    )
    assert markers
    _assert_no_values(report, markers)
    additional = {item["kind"] for item in report["findings"]}
    assert {"cut_short", "volume_unit"} <= additional
    assert seen | additional == set(KINDS)
