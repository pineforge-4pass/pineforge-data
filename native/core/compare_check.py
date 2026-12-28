"""Compare the installed pineforge-check command with and without its compiled checker."""

import io
import json
import os
import subprocess
import sys
import sysconfig
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from importlib.machinery import EXTENSION_SUFFIXES
from importlib.metadata import distribution
from pathlib import Path
from secrets import randbelow
from time import monotonic
from types import BuiltinFunctionType
from unittest.mock import patch

HEADER = "time,open,high,low,close,volume\n"
FIRST = 1_700_000_040
LARGE = 300_000


def row(i, sign=1):
    return f"{FIRST + 60 * i},{21 + i % 2},23,20,{22 - i % 2},{sign * (5 + i % 7)}\n"


def cases(folder):
    """File, expected rows and findings, extra command arguments."""
    def write(name, text, encoding="utf-8"):
        path = folder / f"{name}.csv"
        with path.open("xb") as stream:
            stream.write(text.encode(encoding))
        return path

    lines = [row(i) for i in range(5)]
    clean = HEADER + "".join(lines)
    yield write("clean", clean), 5, [], []
    spoiled = HEADER + lines[0] + "".join(row(i, -1) for i in range(1, 4)) + lines[4]
    yield write("spoiled", spoiled), 5, [("volume_negative", 3)], []
    yield write("newest", HEADER + "".join(reversed(lines))), 5, [], []
    commas = HEADER.replace(",", ";") + "".join(
        f"{FIRST + 60 * i};{21 + i % 2},25;23,25;20,25;{22 - i % 2},25;{5 + i}\n"
        for i in range(5)
    )
    yield write("commas", commas), 5, [], []
    # The times already say UTC. The unused option puts a warning on stderr in JSON mode.
    yield write("utf16", clean, "utf-16"), 5, [], ["--clock", "UTC+2"]
    ambiguous = HEADER.replace("volume", "close") + lines[0]
    yield write("question", ambiguous), 0, [("question", 1)], []
    large = folder / "large.csv"
    with large.open("x", encoding="ascii", newline="") as stream:
        stream.write(HEADER)
        stream.writelines(row(i) for i in range(LARGE))
    yield large, LARGE, [], []


class Output(io.BytesIO):
    def write(self, data):
        if self.tell() + len(data) > 65_536:
            raise AssertionError("unexpectedly long pineforge-check output")
        return super().write(data)


def capture(stream):
    return io.TextIOWrapper(
        Output(), encoding=stream.encoding, errors=stream.errors, write_through=True
    )


def invoke(command, args):
    with (
        capture(sys.stdout) as out,
        capture(sys.stderr) as err,
        redirect_stdout(out),
        redirect_stderr(err),
    ):
        try:
            # As a shell starts it: the installed function takes its words from sys.argv.
            with patch.object(sys, "argv", ["pineforge-check", *args]):
                status = command()
        except SystemExit as exc:
            # argparse exits on a command error. Still run the other checker.
            status = exc.code
        return status, out.buffer.getvalue(), err.buffer.getvalue()


def compare(command, args):
    from pineforge_data import _core
    from pineforge_data.price_check import files

    # The extension can itself delegate to _check_file. Count both calls on each run.
    with (
        patch.object(_core, "check_file", wraps=_core.check_file) as compiled,
        patch.object(files, "_check_file", wraps=files._check_file) as python,
    ):
        actual = invoke(command, args)
        compiled.assert_called_once()
        python.assert_not_called()
        compiled.reset_mock()
        with patch.dict(sys.modules, {"pineforge_data._core": None}):
            expected = invoke(command, args)
        python.assert_called_once()
        compiled.assert_not_called()
    for name, got, wanted in zip(("status", "stdout", "stderr"), actual, expected, strict=True):
        if got != wanted:
            raise AssertionError(
                f"{args}: {name} differs: compiled={got!r}, Python={wanted!r}; "
                f"compiled stderr ends with {actual[2][-200:]!r}"[:1000]
            )
    return actual


def check_case(command, path, rows, findings, options):
    args = [str(path), *options]
    status, screen, err = compare(command, args)
    code, output, warning = compare(command, [*args, "--json"])
    report = json.loads(output)
    if (
        status != code or code != int(bool(findings))
        or err or bool(warning) != bool(options)
        or report["report"] != "price-check/1"
        or report["verdict"] != ("stop" if findings else "clean")
        or report["data"]["rows"] != rows
        or [(f["kind"], f["count"]) for f in report["findings"]] != findings
        or not report["summary"] or not screen.startswith(report["summary"].encode())
    ):
        raise AssertionError(
            f"{path.name}: unexpected report: {screen[:500]!r} {warning[:200]!r}"
        )
    print(f"{path.name}: rows={rows} status={status} screen and JSON match", flush=True)
    return report


def trial(folder, missing):
    from pineforge_data import _core

    extension = Path(_core.__file__).resolve(strict=True)
    if (
        extension.parent != Path(sysconfig.get_path("platlib")).resolve() / "pineforge_data"
        or not extension.name.endswith(tuple(EXTENSION_SUFFIXES))
        or not isinstance(_core.check_file, BuiltinFunctionType)
    ):
        raise AssertionError(f"expected an installed native checker, found {extension}")
    entry, = distribution("pineforge-data").entry_points.select(
        group="console_scripts", name="pineforge-check"
    )
    command = entry.load()
    if not missing:
        for case in cases(folder):
            check_case(command, *case)
        return

    # Cross both the bar storage and sort thresholds. Vary the length so the
    # checker must find the inversion at the very end of this particular file.
    rows = 131_073 + randbelow(4096)
    path = folder / f"missing-temp-{rows}.csv"
    with path.open("x", encoding="ascii", newline="") as stream:
        stream.write(HEADER)
        stream.writelines(row(i) for i in range(rows - 2))
        stream.write(row(rows - 1))
        stream.write(row(rows - 2))
    report = check_case(command, path, rows, [("times_back", 1)], [])
    places = report["findings"][0]["places"]
    if [place["line"] for place in places] != [rows + 1]:
        raise AssertionError(f"{path.name}: expected the last line, got {places!r}")


if __name__ == "__main__":
    if not sys.flags.isolated:
        raise SystemExit("use python -I -B compare_check.py")
    if len(sys.argv) == 1:
        # Start fresh for each temp selection, including libraries that cache it.
        deadline = monotonic() + 180
        for mode in ("ordinary", "missing"):
            with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as root:
                directory = Path(root).resolve()
                scratch = str(directory / "absent" if mode == "missing" else directory)
                subprocess.run(
                    [sys.executable, "-I", "-B", __file__, directory, mode],
                    env=dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch),
                    check=True, timeout=deadline - monotonic(),
                )
                if not (directory / "complete").is_file():
                    raise AssertionError(f"{mode}: exited before completing the comparison")
    else:
        directory = Path(sys.argv[1])
        missing = sys.argv[2] == "missing"
        if any(directory.iterdir()):
            raise ValueError("expected a fresh temporary directory")
        if missing:
            absent = directory / "absent"
            if absent.exists() or any(
                os.environ[key] != str(absent) for key in ("TEMP", "TMP", "TMPDIR")
            ):
                raise ValueError("expected a nonexistent temporary directory")
        elif Path(tempfile.gettempdir()).resolve() != directory:
            raise ValueError("expected a fresh temporary directory on the requested disk")
        trial(directory, missing)
        if missing and absent.exists():
            raise AssertionError("missing temporary directory was created during the trial")
        (directory / "complete").touch(exist_ok=False)
