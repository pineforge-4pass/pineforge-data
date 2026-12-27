"""Try the selected parts of the installed library without contacting a source."""

from pathlib import Path

from pineforge_data import _core

parts = Path(__file__).with_name("parts.txt").read_text(encoding="utf-8").splitlines()
assert parts and set(parts) <= {"fetch", "check", "host"}, parts
assert len(parts) == len(set(parts)), parts

if "fetch" in parts:
    layout = {"format": "json", "path": [], "columns": [0, 1, 2, 3, 4, 5], "unit": "s", "skip": 0}
    body = b"[[60,12,14,11,13,2.50],[0,10,13,9,12,1]]"
    assert _core.decode(body, layout, 0, 120_000, 60_000, 120_000) == [
        [0, "10", "13", "9", "12", "1"],
        [60_000, "12", "14", "11", "13", "2.50"],
    ]
    try:
        _core.decode(b"[[0,10,13,9,12]]", layout, 0, 60_000, 60_000, 60_000)
    except _core.FetchError as error:
        assert (error.code, error.exit_code) == ("format", 1), error
        assert error.details == {"a": 0, "b": 60_000}, error
    else:
        raise AssertionError("a missing volume must not pass as an empty reply")

if "check" in parts:
    prices = (
        b"time,open,high,low,close,volume\n"
        b"2025-03-05T04:00:00Z,40,42,39,41,10\n"
        b"2025-03-05T04:15:00Z,41,43,40,42,11\n"
        b"2025-03-05T04:30:00Z,42,43,40,41,12\n"
    )
    assert _core.check_file(prices)["verdict"] == "clean"
    assert _core.check_file(b"")["verdict"] == "stop"

for part, names in (
    ("fetch", ("fetch", "markets", "decode", "FetchError")),
    ("check", ("check_file", "read_into")),
):
    for name in names:
        if part in parts:
            assert callable(getattr(_core, name)), name
        else:
            assert not hasattr(_core, name), f"unexpected export: {name}"
# A redirected Windows console may not be able to encode the installation path.
print(ascii(_core.__file__))
