"""Exercise the installed checker in a fresh folder on the selected temporary disk."""

import errno
import os
import stat
import subprocess
import sys
import sysconfig
import tempfile
from datetime import UTC, datetime
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
from unittest.mock import patch

MEMORY_ROWS = 131_072
DISTINCT = MEMORY_ROWS + 1024
PAIRS_FROM = MEMORY_ROWS // 2
REPEATS = DISTINCT - PAIRS_FROM
ROWS = DISTINCT + REPEATS
FIRST = 1_704_067_200
SWAP = 4095


def expect(label, actual, expected):
    if actual != expected:
        raise AssertionError(f"{label}: expected {expected!r}, got {actual!r}")


def directory(argument):
    path = Path(argument)
    if not path.is_absolute() or not path.is_dir() or path.is_symlink():
        raise ValueError("supply an absolute path to a fresh, empty scratch directory")
    path = path.resolve(strict=True)
    if path == path.parent:
        raise ValueError("use a new directory, not the volume root")
    for key in ("TEMP", "TMP", "TMPDIR"):
        value = Path(os.environ[key])
        if not value.is_absolute() or value.resolve(strict=True) != path:
            raise ValueError(f"{key} must point at {path}")
    expect("initial directory", os.listdir(path), [])
    expect("tempfile selection", Path(tempfile.gettempdir()).resolve(strict=True), path)
    return path


def descriptors():
    # POSIX anonymous temporary files have no directory entry. The process
    # is single-threaded and open() allocates the lowest free descriptor.
    result = {}
    for fd in range(256):
        try:
            info = os.fstat(fd)
        except OSError as error:
            if error.errno != errno.EBADF:
                raise
        else:
            result[fd] = info.st_dev, info.st_ino, info.st_mode, info.st_size
    return result


class ProducerError(Exception):
    pass


def stream(path, before, abort, observed):
    yield b"time,open,high,low,close,volume\n"
    # Force an inversion and enough separate duplicate ranges to cross
    # both external sort thresholds. The last copy refers to the first run.
    for start in range(0, DISTINCT, 1024):
        block = bytearray()
        for i in range(start, min(start + 1024, DISTINCT)):
            stamp = i if i not in (SWAP, SWAP + 1) else 2 * SWAP + 1 - i
            row = f"{FIRST + stamp * 60},3,6,2,5,{-1 if i == 0 else 7}\n".encode()
            block.extend(row)
            if PAIRS_FROM <= i < DISTINCT - 1:
                block.extend(row)
        yield bytes(block)

    # The previous block has been consumed but finish() has not yet run.
    if os.name == "nt":
        # tempfile on Windows keeps the name until the last handle closes.
        with os.scandir(path) as entries:
            files = [entry.is_file(follow_symlinks=False) for entry in entries]
        expect("live delete-on-close file", files, [True])
        observed.append("delete-on-close")
    else:
        live = descriptors()
        fd, = live.keys() - before.keys()
        device, _, mode, size = live[fd]
        expect("spill volume", device, path.stat().st_dev)
        expect("regular file", stat.S_ISREG(mode), True)
        expect("spilled bytes", size, MEMORY_ROWS * 56)
        observed.append(f"fd={fd} bytes={size}")
    if abort:
        raise ProducerError("stop after spilling")
    yield f"{FIRST},3,6,2,5,-2\n".encode()


def iso(index):
    return datetime.fromtimestamp(FIRST + index * 60, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def place(line, index, **extra):
    return {"line": line, "from": iso(index), "to": iso(index), "count": 1, **extra}


def verify(report):
    expect("schema", report["report"], "price-check/1")
    expect("verdict", report["verdict"], "stop")
    expect("data", report["data"], {
        "rows": ROWS, "bar": "1", "first": iso(0), "last": iso(DISTINCT - 1), "volume": True,
    })
    doubles = [place(PAIRS_FROM + 3 + 2 * i, PAIRS_FROM + i) for i in range(20)]
    expected = {
        "doubles": (
            REPEATS, doubles, REPEATS - len(doubles), {"same": REPEATS - 1, "different": 1},
        ),
        "times_back": (1, [place(SWAP + 3, SWAP)], 0, {}),
        "volume_negative": (2, [
            place(2, 0, column="volume"), place(ROWS + 1, 0, column="volume"),
        ], 0, {}),
    }
    expect("findings", [item["kind"] for item in report["findings"]], list(expected))
    for item in report["findings"]:
        kind = item["kind"]
        expect(kind, (item["grade"], item["of"], item["count"], item["places"],
                      item["more_places"], item["values"]), ("stop", ROWS, *expected[kind]))


def exercise(path, check, abort):
    before = {} if os.name == "nt" else descriptors()
    observed = []
    try:
        report = check(stream(path, before, abort, observed), bar="1")
    except ProducerError:
        if not abort:
            raise
    else:
        if abort:
            raise AssertionError("producer exception did not propagate")
        verify(report)
    finally:
        expect("scratch files after return", os.listdir(path), [])
        if os.name != "nt":
            expect("open descriptors after return", descriptors().keys(), before.keys())
    expect("live spill observations", len(observed), 1)
    return observed[0]


def main(path):
    from pineforge_data import _core
    from pineforge_data.price_check import check_file, files

    extension = Path(_core.__file__).resolve(strict=True)
    expect("installed package", extension.parent,
           Path(sysconfig.get_path("platlib")).resolve() / "pineforge_data")
    expect("native extension", extension.name.endswith(tuple(EXTENSION_SUFFIXES)), True)
    selected = files.implementation("check_file", files._check_file)
    expect("native dispatch", selected, _core.check_file)
    with patch.object(files, "_check_file", side_effect=AssertionError("Python fallback")):
        success = exercise(path, check_file, False)
        error = exercise(path, check_file, True)
    print(
        f"{str(extension)!a} scratch={str(path)!a} rows={ROWS} doubles={REPEATS} "
        f"same={REPEATS - 1} different=1 times_back=1 volume_negative=2 "
        f"success=({success}) producer_error=({error}) both released"
    )


if __name__ == "__main__":
    if not sys.flags.isolated:
        raise SystemExit("use python -I scratch_platform.py")
    if len(sys.argv) == 1:
        # Use the requested volume explicitly: tempfile can silently select a fallback.
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as folder:
            scratch = str(Path(folder).resolve())
            subprocess.run(
                [sys.executable, "-I", "-B", __file__, scratch],
                env=dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch),
                check=True, timeout=120,
            )
    else:
        main(directory(sys.argv[1]))
