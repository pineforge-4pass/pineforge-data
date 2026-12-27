"""The seven files of one version: source archive, plain wheel, and five with a compiled part.

Each of the five adds a library, the program if selected, and their licenses to the plain wheel.
Every system gets the same Python files. The source archive and the plain wheel are only read.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import re
import tarfile
import zipfile
from collections.abc import Iterable
from pathlib import Path

from .contract import require
from .host import check_host

PLAIN = "py3-none-any"
# What native/core/build.sh makes, and its place in a wheel. Python loads the library; the
# program lies where pip takes the commands from that it puts on the path.
UNIX = {
    "_core.abi3.so": "pineforge_data/_core.abi3.so",
    "pineforge-host": "{data}/scripts/pineforge-host",
}
WINDOWS = {
    "_core.pyd": "pineforge_data/_core.pyd",
    "pineforge-host.exe": "{data}/scripts/pineforge-host.exe",
}
# pip's name for each system with a compiled part.
CORES = {
    "cp311-abi3-macosx_10_12_x86_64": UNIX,
    "cp311-abi3-macosx_11_0_arm64": UNIX,
    "cp311-abi3-manylinux_2_28_aarch64": UNIX,
    "cp311-abi3-manylinux_2_28_x86_64": UNIX,
    "cp311-abi3-win_amd64": WINDOWS,
}
LICENSES = "THIRD-PARTY-LICENSES.txt"  # crates.py writes it; the source archive carries it too.


def parts(core: Path) -> set[str]:
    """The release selects parts before compilation; artifacts cannot opt themselves in."""
    path = core / "parts.txt"
    names = path.read_text(encoding="utf-8").splitlines()
    selected = set(names)
    require(
        0 < len(selected) == len(names) and selected <= {"fetch", "check", "host"},
        f"{path}: expected one or more of fetch, check, host, each once on its own line",
    )
    return selected


def file_names(version: str, tags: Iterable[str] = (PLAIN, *CORES)) -> set[str]:
    return {
        f"pineforge_data-{version}.tar.gz",
        *(f"pineforge_data-{version}-{tag}.whl" for tag in tags),
    }


def require_files(names: Iterable[str], *, all_seven: bool = False) -> None:
    """Accept the seven files of one version and, unless told otherwise, an older version's two."""
    found = sorted(names)
    versions = [
        match[1]
        for name in found
        if (match := re.fullmatch(r"pineforge_data-([^-]+)\.tar\.gz", name))
    ]
    require(len(versions) == 1, "expected exactly one source archive of pineforge-data")
    accepted = [file_names(versions[0])]
    if not all_seven:
        accepted.append(file_names(versions[0], (PLAIN,)))
    require(
        found in [sorted(files) for files in accepted],
        f"expected {' or '.join(str(len(files)) for files in accepted)} files of version "
        f"{versions[0]}, each once; found {', '.join(found)}",
    )


def listing(files: dict[str, bytes], record: str) -> bytes:
    """A wheel's own list of its files: each with its sum and size, and at the end the list."""
    lines = []
    for name, data in files.items():
        if name != record:
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
            lines.append(f"{name},sha256={digest.decode()},{len(data)}\n")
    return "".join((*lines, f"{record},,\n")).encode()


def replace_line(data: bytes, old: str, new: str) -> bytes:
    lines = data.decode().split("\n")
    require(lines.count(old) == 1, f"the plain wheel has no single line {old!r}")
    lines[lines.index(old)] = new
    return "\n".join(lines).encode()


def with_core(plain: bytes, tag: str, built: dict[str, bytes], licenses: bytes) -> bytes:
    """Copy the plain wheel, add the files for one system, and describe them as a wheel does.

    A built file goes to its place in CORES; any other one is named by its place in the wheel.
    """
    with zipfile.ZipFile(io.BytesIO(plain)) as source:
        infos = {info.filename: info for info in source.infolist()}
        files = {name: source.read(name) for name in infos}
        require(len(files) == len(source.infolist()), "the plain wheel has a file twice")
    about = next((name.split("/", 1)[0] for name in files if ".dist-info/" in name), "")
    wheel, metadata, record = (f"{about}/{name}" for name in ("WHEEL", "METADATA", "RECORD"))
    require(
        files.get(record) == listing(files, record), "the plain wheel's list of files is wrong"
    )
    data = f"{about.removesuffix('.dist-info')}.data"
    added = {
        CORES[tag].get(name, name).format(data=data): content for name, content in built.items()
    }
    compiled = {
        place.format(data=data) for places in CORES.values() for place in places.values()
    }
    require(
        not files.keys() & (compiled | added.keys()), "the plain wheel has a compiled file already"
    )
    files[wheel] = replace_line(files[wheel], "Root-Is-Purelib: true", "Root-Is-Purelib: false")
    files[wheel] = replace_line(files[wheel], f"Tag: {PLAIN}", f"Tag: {tag}")
    one = "License-File: LICENSE"
    files[metadata] = replace_line(files[metadata], one, f"{one}\nLicense-File: {LICENSES}")
    del files[record]
    # The description of a wheel stands at its end, behind the files that it installs.
    described = {name: files.pop(name) for name in list(files) if name.startswith(f"{about}/")}
    files |= {**added, **described, f"{about}/licenses/{LICENSES}": licenses}
    files[record] = listing(files, record)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as target:
        for name, content in files.items():
            like = infos.get(name, infos[metadata])
            info = zipfile.ZipInfo(name, like.date_time)
            info.compress_type = like.compress_type
            info.create_system = like.create_system
            info.external_attr = like.external_attr
            if name.startswith(f"{data}/scripts/"):
                info.create_system = 3  # Unix: only then the next line says that it may be started.
                info.external_attr = 0o100755 << 16
            target.writestr(info, content)
    return output.getvalue()


def archived_licenses(archive: Path) -> bytes:
    with tarfile.open(archive) as opened:
        for member in opened:
            if member.name.split("/")[1:] == [LICENSES] and (file := opened.extractfile(member)):
                return file.read()
    raise ValueError(f"the source archive has no {LICENSES}")


def pack_one(plain: Path, tag: str, built: Path, licenses: bytes, selected: set[str]) -> Path:
    """Add one system's build directory to a copy of the plain wheel, beside it."""
    library, program = CORES[tag]
    expected = [library, program] if "host" in selected else [library]
    paths = sorted(built.iterdir())
    require(
        [path.name for path in paths] == expected and all(path.is_file() for path in paths),
        f"expected exactly {' and '.join(expected)} for {tag}; "
        f"found {', '.join(path.name for path in paths) or 'nothing'}",
    )
    files = {path.name: path.read_bytes() for path in paths}
    made = with_core(plain.read_bytes(), tag, files, licenses)
    if "host" in selected:
        with zipfile.ZipFile(io.BytesIO(made)) as finished:
            check_host(finished, tag, plain.name.split("-")[1])
    wheel = plain.with_name(plain.name.replace(PLAIN, tag))
    wheel.write_bytes(made)
    return wheel


def pack(dist: Path, cores: Path) -> None:
    """Make the five beside the two finished files; cores holds one folder core-<tag>-* for each."""
    archives, plains = list(dist.glob("*.tar.gz")), list(dist.glob(f"*-{PLAIN}.whl"))
    require(len(archives) == len(plains) == 1, "expected one source archive and one plain wheel")
    selected = parts(Path("native/core"))
    licenses = archived_licenses(archives[0])
    for tag in CORES:
        folders = list(cores.glob(f"core-{tag}-*"))
        require(len(folders) == 1 and folders[0].is_dir(), f"expected one folder for {tag}")
        pack_one(plains[0], tag, folders[0], licenses, selected)
    require_files([path.name for path in dist.iterdir()], all_seven=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--cores", type=Path, required=True)
    args = parser.parse_args()
    pack(args.dist, args.cores)


if __name__ == "__main__":
    main()
