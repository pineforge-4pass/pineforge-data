"""A command looks at the file that it is asked to write, before anything else and once more."""

from __future__ import annotations

import stat
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path


def quiet_interrupt(error: KeyboardInterrupt) -> None:
    """Silence only the interrupt that the command has already reported."""
    others = sys.excepthook
    sys.excepthook = lambda kind, value, calls: (
        None if value is error else others(kind, value, calls)
    )


class OutputRefused(ValueError):
    """The file must not be written."""


def files_named(settings: object) -> Iterator[Path]:
    """The files that a provider's settings name, at any depth, such as its prices."""
    if isinstance(settings, dict):
        for value in settings.values():
            yield from files_named(value)
    elif isinstance(settings, list):
        for value in settings:
            yield from files_named(value)
    elif isinstance(settings, str):
        try:
            path = Path(settings).expanduser()
            if path.is_file():
                yield path
        except (OSError, RuntimeError, ValueError):
            pass  # an address or another text, no path


def look_at_output(
    path: Path, *, program: str, begins: tuple[bytes, ...], reads: Iterable[Path], overwrite: bool,
) -> None:
    """Refuse to replace a file that this program hasn't made, unless the person says so.

    An older result, known by its first bytes, is replaced. A file that the same command reads is
    refused whatever is said, also behind a link.
    """
    try:
        there = path.stat()
    except OSError:
        if path.parent.exists() and not path.parent.is_dir():
            raise OutputRefused(
                f"{path.parent} is a file, not a folder. Name another file for --output."
            ) from None
        if not path.parent.is_dir():
            raise OutputRefused(
                f"There is no folder {path.parent}. Make it, or name another file for --output."
            ) from None
        return
    if stat.S_ISDIR(there.st_mode):
        raise OutputRefused(f"{path} is a folder. Name a file for --output.")
    if not stat.S_ISREG(there.st_mode):
        return  # a device or a pipe
    if any(source.exists() and path.samefile(source) for source in reads):
        raise OutputRefused(
            f"{path} is a file that this command reads. Name another file for --output."
        )
    if overwrite or not there.st_size:
        return
    with path.open("rb") as file:
        if not file.read(max(map(len, begins))).startswith(begins):
            raise OutputRefused(
                f"{path} is there already and isn't a report of {program}. "
                "Name another file, or add --overwrite."
            )
