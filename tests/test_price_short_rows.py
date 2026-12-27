"""A row that ends before the volume has lost something, or the file never had a volume there.

When the last column is empty in sixteen rows one behind another, Excel leaves their last separator
out ("Column delimiters are missing in an Excel spreadsheet that is saved as text", Microsoft).
"""

from __future__ import annotations

import pytest

from pineforge_data.price_check import Finding, Report, check_file, reader

START = 1_704_187_800  # 2 January 2024, 09:30 UTC
HEAD = "time,open,high,low,close,volume"


def bar(n: int, volume: str | None = "", separator: str = ",") -> str:
    """One minute's row. Without a volume (None) the last separator lacks as well."""
    cells = [str(START + 60 * n), str(100 + n % 5), str(108 + n % 5), str(94 + n % 5),
             str(101 + n % 5)]
    return separator.join([*cells, *([] if volume is None else [volume])])


def check(rows: list[str], head: str = HEAD, **told: object) -> Report:
    return check_file("\n".join([head, *rows]) + "\n", told=told)


def short(report: Report) -> Finding | None:
    return next((item for item in report["findings"] if item["kind"] == "columns"), None)


def told(report: Report) -> tuple[int, int | None, object]:
    """How many rows, the first line, the numbers of fields; and nothing is read of these rows."""
    found = short(report)
    assert found is not None and found["grade"] == "stop"
    fields, headings = found["values"]["fields"], found["values"]["headings"]
    assert found["text"] == (
        f"A row has {fields} fields, the heading {headings}: a field or a separator may be missing."
    )
    return found["count"], found["places"][0]["line"], (fields, headings)


def test_a_comma_that_may_stand_between_two_cells_is_no_decimal_sign() -> None:
    """The volume hangs on the close: 101,1200 was read as 101.12, and nobody was told."""
    rows = [bar(n, None, ";") + f",{1200 + n}" for n in range(4)]
    report = check(rows, HEAD.replace(",", ";"))
    assert told(report) == (4, 2, (5, 6))
    assert report["data"]["rows"] == 0


@pytest.mark.parametrize("rows", [
    [bar(n, None, ";") + f",{1200 + n}" for n in range(4)],
    ["1704187800;100,5;108,25;94;101,1200", "1704187860;100;108;94;101,1201"],
])
def test_the_comma_is_the_decimal_sign_where_somebody_or_another_cell_says_so(
    rows: list[str],
) -> None:
    answer = {} if "100,5" in rows[0] else {"decimal": ","}
    report = check(rows, HEAD.replace(",", ";"), **answer)
    assert short(report) is None
    assert report["data"]["rows"] == len(rows)
    assert not report["data"]["volume"]


def test_a_last_line_that_was_cut() -> None:
    report = check([*(bar(n, "12") for n in range(30)), bar(30, None)])
    assert told(report) == (1, 32, (5, 6))
    assert report["data"]["rows"] == 30


def test_one_short_row_among_full_ones() -> None:
    rows = [bar(n, "12") for n in range(40)]
    rows[25] = bar(25, None)
    report = check(rows)
    assert told(report) == (1, 27, (5, 6))
    assert report["data"]["rows"] == 39


@pytest.mark.parametrize("above", [0, 16, 200])
def test_a_file_without_any_volume_is_right(above: int) -> None:
    """Also when no row has the last separator, and when Excel left it out from line 18 on."""
    rows = [*(bar(n, "") for n in range(above)), *(bar(n, None) for n in range(above, 300))]
    report = check(rows)
    assert short(report) is None
    assert (report["data"]["rows"], report["data"]["volume"]) == (300, False)
    assert [item["kind"] for item in report["findings"]] == ["no_volume"]


@pytest.mark.parametrize("blocks", [1, 2, 5])
def test_an_index_whose_volumes_begin_later_is_right(blocks: int) -> None:
    """Excel writes sixteen lines at a time: the heading with fifteen rows, then sixteen rows."""
    first = 15 + 16 * blocks
    rows = [*(bar(n, "") for n in range(15)), *(bar(n, None) for n in range(15, first)),
            *(bar(n, "") for n in range(first, first + 3)),
            *(bar(n, "12") for n in range(first + 3, first + 40))]
    report = check(rows)
    assert short(report) is None
    assert (report["data"]["rows"], report["data"]["volume"]) == (first + 40, True)


@pytest.mark.parametrize(("first", "count", "lost"), [
    (15, 15, 15),  # one row too few for Excel
    (14, 16, 16),  # they begin in line 16: there Excel writes every separator
    (14, 40, 40),
    (0, 20, 20),
    (40, 7, 7),
])
@pytest.mark.parametrize("volumes_first", [False, True])
def test_short_rows_that_excel_never_writes_are_named(
    first: int, count: int, lost: int, volumes_first: bool,
) -> None:
    rows = [bar(n, "12" if volumes_first else "") for n in range(first)]
    rows += [bar(n, None) for n in range(first, first + count)]
    rows += [bar(n, "12") for n in range(first + count, first + count + 30)]
    report = check(rows)
    assert told(report) == (lost, first + 2, (5, 6))
    assert report["data"]["rows"] == first + 30


def test_short_rows_of_two_widths_are_two_stretches() -> None:
    head = HEAD.replace("close,", "close,note,")
    rows = [f"{bar(n, 'n')},12" for n in range(20)]
    rows += [bar(n, None) for n in range(20, 30)] + [bar(n, "n") for n in range(30, 40)]
    rows += [f"{bar(n, 'n')},12" for n in range(40, 60)]
    report = check(rows, head)
    assert told(report) == (20, 22, (5, 7))
    assert report["data"]["rows"] == 40


def test_a_note_that_nobody_reads_may_lack() -> None:
    report = check([bar(n, "12") for n in range(30)], HEAD + ",note")
    assert short(report) is None
    assert report["data"]["rows"] == 30


def test_an_empty_last_cell_is_an_unknown_volume() -> None:
    rows = [bar(n, "12") for n in range(30)]
    rows[20] = bar(20, "")
    report = check(rows)
    assert short(report) is None
    assert report["data"]["rows"] == 30


def test_a_price_without_a_cell_is_still_no_number() -> None:
    rows = [bar(n, "12") for n in range(30)]
    rows[20] = bar(20, "12").rsplit(",", 2)[0]
    report = check(rows)
    assert short(report) is None
    assert report["findings"][0]["kind"] == "number"


def test_a_row_without_its_time_is_named_as_before() -> None:
    rows = [f"100,108,94,101,{START},12", "100,108,94,101", f"100,108,94,101,{START + 120},12"]
    report = check(rows, "open,high,low,close,time,volume")
    assert short(report) is None
    found = report["findings"][0]
    assert (found["kind"], found["count"], found["places"][0]["line"]) == ("time_form", 1, 3)


@pytest.mark.parametrize(("above", "lost"), [(13, 0), (12, 16)])
def test_line_breaks_within_a_cell_are_no_rows_of_excels(above: int, lost: int) -> None:
    """A title, an empty row and the heading are three rows; each note goes over two lines."""
    rows = [bar(n, "7") + ',"two\nlines"' for n in range(above)]
    rows += [bar(n, None) for n in range(above, above + 16)]
    report = check(rows, f"A title\n\n{HEAD},note")
    if lost:
        assert told(report) == (lost, 3 + 2 * above + 1, (5, 7))
    else:
        assert short(report) is None
    assert report["data"]["rows"] == above + 16 - lost


def test_the_line_that_is_named_is_the_first_of_its_row() -> None:
    rows = [bar(0, "12") + ",note", f'{START + 60},"100",108,94,"101\n"', bar(2, "12") + ",note"]
    assert told(check(rows, HEAD + ",note")) == (1, 3, (5, 7))


@pytest.mark.parametrize("count", [3, 400])
def test_a_heading_with_a_name_too_many(count: int) -> None:
    """No row has a cell for the note, so each price stands one column too far to the left."""
    head = "time,note,open,high,low,close,volume"
    report = check([bar(n, "1200") for n in range(count)], head)
    assert told(report) == (count, 2, (6, 7))
    assert report["data"]["rows"] == 0


@pytest.mark.parametrize("reverse", [False, True])
def test_a_volume_far_behind_many_short_rows_is_still_noticed(
    monkeypatch: pytest.MonkeyPatch, reverse: bool,
) -> None:
    """Only so many rows are kept; the first short line is named all the same."""
    monkeypatch.setattr(reader, "_MAX_KEPT", 50, raising=False)
    rows = [bar(-n if reverse else n, None if n < 200 else "12") for n in range(230)]
    report = check(rows)
    assert told(report) == (1, 2, (5, 6))
    assert report["data"]["rows"] == 230
