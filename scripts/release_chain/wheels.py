"""The seven files of one version: source archive, plain wheel, and five with a compiled part.

Each of the five is the finished plain wheel with one library added, so every system gets the same
Python files. The source archive and the plain wheel are only read here.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import re
import zipfile
from collections.abc import Iterable
from pathlib import Path

from .contract import require

PLAIN = "py3-none-any"
# pip's name for each system with a compiled part, and the file that Python loads there.
CORES = {
    "cp311-abi3-macosx_10_12_x86_64": "pineforge_data/_core.abi3.so",
    "cp311-abi3-macosx_11_0_arm64": "pineforge_data/_core.abi3.so",
    "cp311-abi3-manylinux_2_28_aarch64": "pineforge_data/_core.abi3.so",
    "cp311-abi3-manylinux_2_28_x86_64": "pineforge_data/_core.abi3.so",
    "cp311-abi3-win_amd64": "pineforge_data/_core.pyd",
}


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


def record_line(name: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return f"{name},sha256={digest},{len(data)}"


def replace_line(text: str, old: str, new: str) -> str:
    lines = text.splitlines()
    require(lines.count(old) == 1, f"the plain wheel has no single line {old!r}")
    return "".join(f"{new if line == old else line}\n" for line in lines)


def with_core(plain: bytes, tag: str, library: bytes) -> bytes:
    """Copy the plain wheel, add the library and say so in the two files that describe a wheel."""
    member = CORES[tag]
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(plain)) as source, zipfile.ZipFile(output, "w") as target:
        infos = source.infolist()
        files = {info.filename: source.read(info) for info in infos}
        about = [name for name in files if ".dist-info/" in name]
        require(
            len(files) == len(infos) and about and not files.keys() & set(CORES.values()),
            "the plain wheel has doubled files, no description or a library already",
        )
        folder = about[0].split("/", 1)[0]
        wheel, record = f"{folder}/WHEEL", f"{folder}/RECORD"
        text = replace_line(
            files[wheel].decode(), "Root-Is-Purelib: true", "Root-Is-Purelib: false"
        )
        described = replace_line(text, f"Tag: {PLAIN}", f"Tag: {tag}").encode()
        listed = replace_line(
            files[record].decode(),
            record_line(wheel, files[wheel]),
            record_line(wheel, described),
        )
        first = record_line(about[0], files[about[0]])
        files[record] = replace_line(
            listed, first, f"{record_line(member, library)}\n{first}"
        ).encode()
        files[wheel] = described
        for info in infos:
            # The description of a wheel stands at its end, so the library goes in front of it.
            if info.filename == about[0]:
                target.writestr(entry(member, info), library)
            target.writestr(entry(info.filename, info), files[info.filename])
    return output.getvalue()


def entry(name: str, like: zipfile.ZipInfo) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, like.date_time)
    info.compress_type = like.compress_type
    info.create_system = like.create_system
    info.external_attr = like.external_attr
    return info


def pack(dist: Path, cores: Path) -> None:
    """Make the five beside the two finished files; cores holds one folder core-<tag>-* for each."""
    plains = list(dist.glob(f"*-{PLAIN}.whl"))
    require(len(plains) == 1, "expected exactly one plain wheel")
    plain = plains[0].read_bytes()
    for tag in CORES:
        libraries = [path for path in cores.glob(f"core-{tag}-*/*") if path.is_file()]
        require(len(libraries) == 1, f"expected exactly one compiled library for {tag}")
        name = plains[0].name.replace(PLAIN, tag)
        (dist / name).write_bytes(with_core(plain, tag, libraries[0].read_bytes()))
    require_files([path.name for path in dist.iterdir()], all_seven=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--cores", type=Path, required=True)
    args = parser.parse_args()
    pack(args.dist, args.cores)


if __name__ == "__main__":
    main()
