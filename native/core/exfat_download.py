"""Exercise the installed pineforge-fetch command on the disk mounted at TMPDIR."""

import json
import os
import tempfile
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
from unittest.mock import patch

from loopback import server

from pineforge_data import _core
from pineforge_data.cli import fetch

FIRST = b"timestamp,open,high,low,close,volume\n0,5,8,4,6,13\n"
COMPLETE = FIRST + b"60000,6,9,5,7,14\n"


class Fable:
    def describe(self):
        return dict(name="FABLE", sizes={"1m": 60_000}, hosts=["localhost"],
                    concurrency=1, per_minute=6000, notes=[], quiet=False)

    def markets(self):
        return [{"url": "https://localhost/list"}]

    def read_markets(self, question, headers, body):
        return json.loads(body)

    def classify(self, question, status, headers, body):
        return {"kind": "ok"}

    def oldest(self, item, size, replies):
        return None

    def questions(self, item, size, a, b, retry):
        for start in range(a, b, 60_000):
            page = "first" if start == 0 else "second"
            yield {"url": f"https://localhost/{page}", "a": start, "b": start + 60_000}

    def layout(self, question):
        return dict(format="json", path=[], columns=[0, 1, 2, 3, 4, 5], unit="ms")


def trial(folder, calls):
    def run(path, pages, *options, expected=0):
        calls.clear()
        status = fetch.main(["FABLE:LEAF", "1m", "1970-01-01", "1970-01-01T00:02Z",
                             "-o", str(path), *options])
        assert status == expected, (path, status, calls)
        assert calls == ["/list", *pages], calls
        if status == 0:
            assert path.read_bytes() == COMPLETE, path
            assert not list(folder.glob(path.name + ".fetching*")), path

    whole = folder / "whole.csv"
    run(whole, ["/first", "/second"])
    whole.write_bytes(b"old contents\n")
    run(whole, ["/first", "/second"], "--overwrite")

    resumed = folder / "resumed.csv"
    # The core reports progress only after it has committed the page and its cursor.
    with patch.object(fetch._Progress, "__call__", side_effect=KeyboardInterrupt) as stop:
        run(resumed, ["/first"], expected=1)
    stop.assert_called_once()
    assert stop.call_args.args[0]["next_ms"] == 60_000
    assert not resumed.exists()
    assert (folder / "resumed.csv.fetching").read_bytes() == FIRST
    assert (folder / "resumed.csv.fetching.json").is_file()
    run(resumed, ["/second"])
    assert resumed.read_bytes() == whole.read_bytes()


if __name__ == "__main__":
    assert _core.__file__.endswith(tuple(EXTENSION_SUFFIXES)), _core.__file__
    with (
        tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as directory,
        server() as calls,
        patch.object(fetch, "house", return_value=Fable()),
    ):
        trial(Path(directory), calls)
    print("PASS: installed pineforge-fetch download, overwrite and byte-identical resume")
