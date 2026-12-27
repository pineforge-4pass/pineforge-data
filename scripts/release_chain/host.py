"""Look at the program in a finished wheel: its place, its right to be started, and its head.

This tells a program for the wrong system, a library or a text from the right one. That it runs
is proven where it runs, by scripts/try_wheels.py.
"""

from __future__ import annotations

import stat
import zipfile

from .contract import require

# pip's name for each system, and its processor as ELF, Mach-O or PE name it in a file's head.
MACHINES = {
    "cp311-abi3-macosx_10_12_x86_64": 0x01000007,
    "cp311-abi3-macosx_11_0_arm64": 0x0100000C,
    "cp311-abi3-manylinux_2_28_aarch64": 183,
    "cp311-abi3-manylinux_2_28_x86_64": 62,
    "cp311-abi3-win_amd64": 0x8664,
}


def check_host(wheel: zipfile.ZipFile, tag: str, version: str) -> None:
    require(tag in MACHINES, f"pineforge-host: no program is made for {tag}")
    windows = tag.endswith("win_amd64")
    name = f"pineforge_data-{version}.data/scripts/pineforge-host{'.exe' if windows else ''}"
    hosts = [
        entry
        for entry in wheel.infolist()
        if entry.filename.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].casefold()
        in ("pineforge-host", "pineforge-host.exe")
    ]
    require(
        [entry.filename for entry in hosts] == [name],
        f"expected exactly one {name}; found {[entry.filename for entry in hosts]}",
    )
    host = hosts[0]
    mode = host.external_attr >> 16
    require(
        stat.S_IFMT(mode) in (0, stat.S_IFREG) and not host.external_attr & 0x10,
        f"{name}: expected a regular file",
    )
    require(
        windows or (host.create_system == 3 and mode & stat.S_IXUSR),
        f"{name}: missing Unix execute permission",
    )
    with wheel.open(host) as stream:
        head = stream.read(65536)
    require(is_program(head, tag), f"{name}: expected a program for {tag}")


def is_program(head: bytes, tag: str) -> bool:
    def number(offset: int, size: int) -> int:
        return int.from_bytes(head[offset : offset + size], "little")

    if "manylinux" in tag:  # 64 bit, little endian, and with an entry that a library lacks.
        return (
            len(head) >= 64
            and head[:7] == b"\x7fELF\x02\x01\x01"
            and number(16, 2) in (2, 3)
            and number(18, 2) == MACHINES[tag]
            and number(24, 8) != 0
        )
    if "macosx" in tag:  # One processor, not several in one file, and of the type "execute".
        return (
            len(head) >= 32
            and number(0, 4) == 0xFEEDFACF
            and number(4, 4) == MACHINES[tag]
            and number(12, 4) == 2
        )
    pe = number(60, 4)  # Executable and not a DLL, with the head of a 64-bit file.
    return (
        head[:2] == b"MZ"
        and 64 <= pe <= len(head) - 26
        and head[pe : pe + 4] == b"PE\0\0"
        and number(pe + 4, 2) == MACHINES[tag]
        and number(pe + 22, 2) & 0x2002 == 2
        and number(pe + 24, 2) == 0x20B
    )
