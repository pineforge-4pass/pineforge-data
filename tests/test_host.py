"""The look at the program in a finished wheel. The wheels are made up and no program is run."""

from __future__ import annotations

import io
import struct
import warnings
import zipfile

import pytest
from release_chain import host, wheels

VERSION = "0.1.0"
ROOT = f"pineforge_data-{VERSION}"
HOST = f"{ROOT}.data/scripts/pineforge-host"
LINUX = "cp311-abi3-manylinux_2_28_x86_64"
ARM = "cp311-abi3-manylinux_2_28_aarch64"
MAC = "cp311-abi3-macosx_10_12_x86_64"
M1 = "cp311-abi3-macosx_11_0_arm64"
WINDOWS = "cp311-abi3-win_amd64"
TAGS = (LINUX, ARM, MAC, M1, WINDOWS)
# A path in the wheel, what lies there, and its mode; 0 is a file that Windows has packed.
Entry = tuple[str, bytes, int]


def head(tag: str) -> bytes:
    """The first bytes of a program for this system."""
    if tag in (LINUX, ARM):
        return struct.pack(
            "<16sHHIQQQIHHHHHH", b"\x7fELF\x02\x01\x01", 3, 62 if tag == LINUX else 183,
            1, 0x1010, 64, 0, 0, 64, 56, 1, 0, 0, 0,
        )
    if tag in (MAC, M1):
        processor = 0x01000007 if tag == MAC else 0x0100000C
        return struct.pack("<8I", 0xFEEDFACF, processor, 0, 2, 0, 0, 0, 0)
    return (
        b"MZ" + bytes(58) + struct.pack("<I", 64) + b"PE\0\0"
        + struct.pack("<HHIIIHHH", 0x8664, 1, 0, 0, 0, 240, 0x22, 0x20B) + bytes(238)
    )


def place(tag: str) -> str:
    return HOST + (".exe" if tag == WINDOWS else "")


def wheel(*entries: Entry) -> zipfile.ZipFile:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{ROOT}.dist-info/WHEEL", b"Wheel-Version: 1.0\n")
        archive.writestr("pineforge_data/__init__.py", b"")
        for path, content, mode in entries:
            entry = zipfile.ZipInfo(path)
            entry.create_system = 3 if mode else 0
            entry.external_attr = mode << 16 if mode else 0x20
            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", "Duplicate name:", UserWarning)
                archive.writestr(entry, content)
    return zipfile.ZipFile(data)


def refused(tag: str, *entries: Entry) -> None:
    with wheel(*entries) as archive:
        assert archive.testzip() is None  # The archive itself is sound; that alone says nothing.
        with pytest.raises(ValueError, match="pineforge-host"):
            host.check_host(archive, tag, VERSION)


@pytest.mark.parametrize("tag", TAGS)
def test_a_program_for_its_own_system_passes(tag: str) -> None:
    assert set(host.MACHINES) == set(wheels.CORES) == set(TAGS)
    modes = (0, 0o100755) if tag == WINDOWS else (0o100755,)
    for mode in modes:
        with wheel((place(tag), head(tag), mode)) as archive:
            host.check_host(archive, tag, VERSION)


@pytest.mark.parametrize("tag", TAGS)
def test_a_missing_or_doubled_program_is_refused(tag: str) -> None:
    good = (place(tag), head(tag), 0o100755)
    refused(tag)
    refused(tag, good, good)
    refused(tag, good, (place(tag).upper(), *good[1:]))
    refused(tag, good, ("bin/pineforge-host", *good[1:]))


@pytest.mark.parametrize(
    "path",
    [
        "pineforge-host",
        HOST.replace(".data/", "/"),
        f"{HOST}.exe",
        HOST.replace(VERSION, "0.2.0"),
        HOST.replace("scripts/", "scripts/sub/"),
    ],
)
def test_a_program_in_another_place_is_refused(path: str) -> None:
    refused(LINUX, (path, head(LINUX), 0o100755))


def test_windows_needs_the_ending_of_a_program() -> None:
    refused(WINDOWS, (HOST, head(WINDOWS), 0))


@pytest.mark.parametrize("mode", [0, 0o100644, 0o120777, 0o040755])
@pytest.mark.parametrize("tag", [LINUX, ARM, MAC, M1])
def test_what_may_not_be_started_is_refused(tag: str, mode: int) -> None:
    refused(tag, (HOST, head(tag), mode))


@pytest.mark.parametrize("tag", TAGS)
def test_a_file_for_another_system_is_refused(tag: str) -> None:
    for other in TAGS:
        if other != tag:
            refused(tag, (place(tag), head(other), 0o100755))
    refused(tag, (place(tag), head(tag)[:20], 0o100755))
    refused(tag, (place(tag), b"#!/bin/sh\nexit 0\n", 0o100755))


@pytest.mark.parametrize(
    "tag,offset,value",
    [
        (LINUX, 16, b"\x01"),  # an object file
        (ARM, 24, bytes(8)),  # a library: nowhere to begin
        (MAC, 12, b"\x06"),  # a library
        (WINDOWS, 68, b"\x64\xaa"),  # for another processor
        (WINDOWS, 86, b"\x22\x20"),  # a library
        (WINDOWS, 88, b"\x0b\x01"),  # 32 bit
    ],
)
def test_a_file_of_another_kind_is_refused(tag: str, offset: int, value: bytes) -> None:
    data = bytearray(head(tag))
    data[offset : offset + len(value)] = value
    refused(tag, (place(tag), bytes(data), 0o100755))


def test_a_system_without_a_program_is_refused() -> None:
    with (
        wheel((HOST, head(LINUX), 0o100755)) as archive,
        pytest.raises(ValueError, match="no program is made for py3-none-any"),
    ):
        host.check_host(archive, "py3-none-any", VERSION)
