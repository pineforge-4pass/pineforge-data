"""A duplicate place selects exactly its extra rows, even across file runs."""

from pineforge_data.price_check import Finding, Place, PriceCheck
from pineforge_data.price_check.report import iso_of


def _place(line: int | None, start: int, end: int, count: int) -> Place:
    return {
        "line": line, "from": iso_of(start * 60_000), "to": iso_of(end * 60_000), "count": count,
    }


def _check(
    minutes: list[int], *, unnumbered: int | None = None, changed: int | None = None,
) -> dict[str, Finding]:
    check = PriceCheck(bar="1")
    for line, minute in enumerate(minutes, 2):
        check.row({
            "line": None if line == unnumbered else line, "time": minute * 60_000,
            "open": 10, "high": 12, "low": 9, "close": 11, "volume": 2 if line == changed else 1,
        })
    return {item["kind"]: item for item in check.end()["findings"]}


def _selected(minutes: list[int], place: Place) -> list[int]:
    start, end = place["from"], place["to"]
    assert start is not None and end is not None
    seen: set[int] = set()
    selected = []
    for line, minute in enumerate(minutes, 2):
        if minute in seen and start <= iso_of(minute * 60_000) <= end:
            selected.append(line)
        seen.add(minute)
    return selected


def test_selecting_one_place_counts_every_extra_row_and_keeps_firsts() -> None:
    minutes = [0, 1, 2, 3, 4, 1, 4, 2, 5, 3]
    doubles = _check(minutes, changed=11)["doubles"]
    first = doubles["places"][0]
    selected = _selected(minutes, first)
    assert len(selected) == first["count"]
    assert selected == [7, 8, 9, 11]
    assert doubles["places"] == [_place(7, 1, 4, 4)]
    assert doubles["count"] == 4 and doubles["of"] == len(minutes)
    assert doubles["values"] == {"same": 3, "different": 1}
    assert doubles["more_places"] == 0


def test_late_bridge_joins_both_endpoints_in_file_order() -> None:
    minutes = [*range(11), 9, 7, 11, 10, 12, 3, 1, 13, 7, 3, 14, 0]
    doubles = _check(minutes, unnumbered=13)["doubles"]
    assert doubles["places"] == [
        _place(None, 1, 9, 6), _place(16, 10, 10, 1), _place(24, 0, 0, 1),
    ]
    for place in doubles["places"]:
        assert len(_selected(minutes, place)) == place["count"]
    assert doubles["more_places"] == 0


def test_merge_before_limiting_examples_and_counting_unlisted_places() -> None:
    minutes = list(range(23))
    for minute in reversed(range(23)):
        minutes.extend((minute, 45 - minute))
    minutes.extend((20, 22))
    doubles = _check(minutes)["doubles"]
    assert doubles["count"] == 25
    assert doubles["more_places"] == 1
    assert doubles["places"] == [
        _place(25, 20, 22, 5),
        *(_place(25 + 2 * (22 - minute), minute, minute, 1) for minute in range(19, 0, -1)),
    ]
    for place in doubles["places"]:
        assert len(_selected(minutes, place)) == place["count"]


def test_same_point_in_separate_runs_does_not_merge_backwards_rows() -> None:
    findings = _check([5, 4, 3, 5, 2, 1, 5, 5])
    assert findings["times_back"]["places"] == [_place(3, 4, 3, 2), _place(6, 2, 1, 2)]
    assert findings["doubles"]["places"] == [_place(5, 5, 5, 3)]
