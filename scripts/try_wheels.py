"""CI only: let pip choose from the finished files on this system, then use what it installed.

A new environment first, then one with the version published before this one: up, and back again.
Only that older version comes from PyPI. pip gets the files under test without any index, so it
can't build the source archive, and nothing is imported from the checkout.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.metadata
import runpy
import shutil
import subprocess
import sys
import tempfile
import venv
from importlib import import_module
from itertools import pairwise
from pathlib import Path

PACKAGE = "pineforge-data"
PROGRAM = "pineforge-host"
PLAIN = "py3-none-any"
WINDOWS = sys.platform == "win32"


def bars() -> str:
    """Two hours of made-up minutes that rise and fall without a jump."""
    level = [10_000 + min(minute % 40, 40 - minute % 40) for minute in range(121)]
    return "timestamp,open,high,low,close,volume\n" + "".join(
        f"{1_700_000_040_000 + minute * 60_000},{start},{max(start, end) + 1},"
        f"{min(start, end) - 1},{end},{10 + minute}\n"
        for minute, (start, end) in enumerate(pairwise(level))
    )


def run(*command: object) -> None:
    words = [str(word) for word in command]
    print("+", *words, flush=True)
    subprocess.run(words, check=True)


class Environment:
    """A new virtual environment, used from outside through its own Python and its own pip."""

    def __init__(self, folder: Path, dist: Path, tries: Path) -> None:
        venv.create(folder, with_pip=True, symlinks=not WINDOWS)
        self.programs = folder / ("Scripts" if WINDOWS else "bin")
        self.dist, self.tries = dist, tries
        self.bars = folder / "bars.csv"
        self.bars.write_text(bars())

    def pip(self, *words: object) -> None:
        run(self.programs / "python", "-I", "-m", "pip", "--disable-pip-version-check", *words)

    def published(self, wanted: str) -> None:
        self.pip("install", "--only-binary", ":all:", wanted)

    def from_files(self) -> None:
        self.pip("install", "--no-index", "--find-links", self.dist, "--upgrade", PACKAGE)

    def use(self, tag: str, version: str | None = None) -> None:
        """Look at the installation with its own Python, then run its command on a price file."""
        words = ["--installed", tag, "--tries", self.tries]
        if version is not None:
            words += ["--version", version]
        run(self.programs / "python", "-I", Path(__file__).resolve(), *words)
        run(self.programs / "pineforge-check", self.bars)


def look(tag: str, version: str | None, tries: Path) -> None:
    """Runs inside the environment: every installed file, then the compiled part or its sentence."""
    installed = importlib.metadata.distribution(PACKAGE)
    tags = [
        line.removeprefix("Tag: ")
        for line in (installed.read_text("WHEEL") or "").splitlines()
        if line.startswith("Tag: ")
    ]
    files = {file: Path(str(file.locate())).resolve() for file in installed.files or []}
    for file, path in files.items():
        assert path.is_file(), f"{file} is missing"
        if file.hash is not None:
            digest = hashlib.new(file.hash.mode, path.read_bytes()).digest()
            found = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            assert found == file.hash.value, f"{file} differs from the wheel's list"

    import pineforge_data

    folder = Path(str(pineforge_data.__file__)).resolve().parent
    present = set(folder.glob("_core*"))
    listed = {path for path in files.values() if path.match("pineforge_data/_core*")}
    assert present == listed, f"left behind: {present - listed}, lost: {listed - present}"
    # Look for the program as a shell does: on the path, and with the right to start it.
    command = Path(sys.executable).with_name(f"{PROGRAM}.exe" if WINDOWS else PROGRAM)
    program = shutil.which(PROGRAM, path=str(command.parent))
    promised = any(path.stem == PROGRAM for path in files.values())
    assert command.is_file() == promised, f"{command} disagrees with the wheel's list"
    assert (program is not None) == promised, f"{PROGRAM} on the path: {program}"
    print(f"{PACKAGE} {installed.version} {tags}: {len(files)} files on Python {sys.version}")

    if version is None:  # The version before this one: it may have had the plain wheel alone.
        assert tags in ([PLAIN], [tag]), tags
        return
    assert "pineforge_data._core" not in sys.modules, "import pineforge_data loaded the core"
    assert installed.version == version, installed.version
    assert tags == [tag], f"pip took {tags}, not {tag}"
    if tag == PLAIN:
        assert program is None, program
        try:
            from pineforge_data import _core  # noqa: F401
        except ImportError as error:
            print(error)
            for system in (
                "Linux x86_64 and aarch64", "macOS x86_64 and arm64", "Windows x86_64"
            ):
                assert system in str(error), error
        else:
            raise AssertionError("the plain wheel can't have a compiled part")
        return
    parts = (tries / "parts.txt").read_text(encoding="utf-8").splitlines()
    host = "host" in parts
    assert (program is not None) == host, f"{PROGRAM} for {parts}: {program}"
    if program is not None:
        said = subprocess.run(
            [program, "--version"], check=True, capture_output=True, text=True, timeout=60
        ).stdout.strip()
        print(f"{program} --version: {said}")
        assert said == f"{PROGRAM} {version}", f"{PROGRAM} belongs to another version"
    own = sorted(tries.glob("try_*.py"))
    assert tries / "try_core.py" in own, f"{tries} has no library test"
    assert (tries / "try_host.py" in own) == host, f"try_host.py must match {parts}"
    for script in own:
        runpy.run_path(str(script), run_name="__main__")
        print(f"{script.name} passed")
    library = Path(str(import_module("pineforge_data._core").__file__)).resolve()
    assert library in listed - {folder / "_core.py"}, library


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, help="the folder with the finished files")
    # The child receives its expected tag via --installed instead.
    tag = parser.add_mutually_exclusive_group(required=True)
    tag.add_argument("--tag", help=f"what pip has to take here, for example {PLAIN}")
    tag.add_argument("--installed", help=argparse.SUPPRESS)
    parser.add_argument(
        "--tries", type=Path, required=True, help="the folder with parts.txt and its try_*.py"
    )
    parser.add_argument("--version", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.installed is not None:
        look(args.installed, args.version, args.tries)
        return
    dist, tries = args.dist.resolve(), args.tries.resolve()
    (archive,) = dist.glob("*.tar.gz")
    version = archive.name.removeprefix("pineforge_data-").removesuffix(".tar.gz")
    with tempfile.TemporaryDirectory() as temporary:
        new = Environment(Path(temporary) / "new", dist, tries)
        if WINDOWS:
            new.published("tzdata")  # Our one dependency there; an install without index lacks it.
        new.from_files()
        new.use(args.tag, version)
        if args.tag != PLAIN:
            parts = (tries / "parts.txt").read_text(encoding="utf-8").splitlines()
            extra_disk = sys.platform in {"darwin", "linux"}
            if "check" in parts:
                for script in ("scratch_platform.py", "compare_check.py"):
                    probe = (new.programs / "python", "-I", "-B", tries / script)
                    run(*probe)
                    if extra_disk:
                        run("bash", tries / "with_exfat.sh", *probe)
            if "fetch" in parts and extra_disk:
                # Allow the trial's sibling helper, but no user site or PYTHONPATH.
                probe = (new.programs / "python", "-Es", tries / "exfat_download.py")
                run(*probe)
                if sys.platform in {"darwin", "linux"}:
                    run("bash", tries / "with_exfat.sh", *probe)

        used = Environment(Path(temporary) / "used", dist, tries)
        older = f"{PACKAGE}<{version}"
        used.published(older)
        used.use(args.tag)
        used.from_files()
        used.use(args.tag, version)
        used.published(older)
        used.use(args.tag)


if __name__ == "__main__":
    main()
