"""Read the same price files, whole or in pieces, against the same reports."""

import hashlib
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).with_name("price_check")
CASES = ROOT / "cases"


@pytest.mark.parametrize(
    ("zone", "session"),
    [("Etc/UTC", "24x7"), ("America/New_York", "0930-1600:1234567")],
)
@pytest.mark.parametrize("width", [None, 1])
def test_one_saturday_does_not_settle_a_seven_day_market(
    zone: str, session: str, width: int | None,
) -> None:
    from pineforge_data.price_check import PriceCheck
    from pineforge_data.price_check.reader import read_into

    case = CASES / "one-saturday-two-mondays"
    data = (case / "file.csv").read_bytes()
    facts = dict(json.loads((case / "facts.json").read_bytes()), timezone=zone, session=session)
    check = PriceCheck(facts=facts, bar="D")
    reading = read_into(
        check, data if width is None else (data[pos : pos + 1] for pos in range(len(data))),
        facts=facts, bar="D",
    )
    assert reading.question == "day_stamp"
    assert reading.example == json.loads((case / "question.json").read_bytes())
    report = check.end()
    assert report["data"]["rows"] == 0
    assert report["findings"] == json.loads((case / "report.json").read_bytes())["findings"]


def test_shared_files() -> None:
    files = sorted((path for path in CASES.rglob("*") if path.is_file()), key=Path.as_posix)
    actual = "".join(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.relative_to(ROOT).as_posix()}\n"
        for path in files
    )
    assert actual == (ROOT / "cases.sha256").read_text(encoding="ascii"), (
        "Another program reads the same files and has to give the same reports. Change a case in "
        "both places or in none, and renew cases.sha256 in both."
    )


@pytest.mark.parametrize(
    "case", sorted([*CASES.iterdir(), *(ROOT / "new-cases").iterdir()]), ids=lambda path: path.name
)
@pytest.mark.parametrize("width", [None, 1, 7, 4096])
def test_shared_report(case: Path, width: int | None) -> None:
    from pineforge_data.price_check import check_file

    data = (case / "file.csv").read_bytes()
    options = case / "options.json"
    facts = json.loads((case / "facts.json").read_bytes())
    expected = json.loads((case / "report.json").read_bytes())
    report = check_file(
        data if width is None else (data[pos : pos + width] for pos in range(0, len(data), width)),
        facts=facts,
        **(json.loads(options.read_bytes()) if options.exists() else {}),
    )
    assert json.dumps(report, sort_keys=True, allow_nan=False) == json.dumps(
        expected, sort_keys=True
    )


@pytest.mark.parametrize("path", sorted(CASES.glob("*/question.json")))
def test_examples_belong_to_the_reader_not_to_the_report(path: Path) -> None:
    from pineforge_data.price_check import PriceCheck
    from pineforge_data.price_check.reader import read_into

    facts = json.loads(path.with_name("facts.json").read_bytes())
    check = PriceCheck(facts=facts)
    reading = read_into(check, path.with_name("file.csv").read_bytes(), facts=facts)
    wanted = json.loads(path.read_bytes())
    assert reading.example == wanted
    assert reading.question == wanted["ask"]
    assert check.end()["findings"][0]["values"] == {"ask": wanted["ask"]}


@pytest.mark.parametrize("case", sorted(CASES.iterdir()), ids=lambda path: path.name)
def test_openings_behind_each_finding(case: Path) -> None:
    from pineforge_data.price_check import PriceCheck
    from pineforge_data.price_check.reader import read_into

    facts = json.loads((case / "facts.json").read_bytes())
    path = case / "options.json"
    options = json.loads(path.read_bytes()) if path.exists() else {}
    told = options.pop("told", None)
    check = PriceCheck(facts=facts, **options)
    read_into(check, (case / "file.csv").read_bytes(), facts=facts, told=told)
    report = check.end()
    for finding in report["findings"]:
        kind = finding["kind"]
        if kind not in ("empty_days", "outside_hours", "missing_bars", "long_gaps"):
            continue
        places = check.where(kind)
        times = places["at"]
        assert len(times) == len(places["day"])
        assert list(times) == sorted(set(times))
        if kind == "empty_days" and report["data"]["bar"] is None:
            assert not times and not places["day"]
        elif kind == "empty_days":
            assert len(set(places["day"])) == finding["count"]
        elif kind == "long_gaps":
            assert len(times) == sum(place["count"] for place in finding["places"])
        else:
            assert len(times) + places["kept"] == finding["count"]
        if kind != "outside_hours":
            assert places["kept"] == 0
