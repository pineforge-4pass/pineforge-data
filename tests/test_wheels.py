"""The seven files of one version: what lies in them, and which one pip takes on which system."""

from __future__ import annotations

import base64
import hashlib
import io
import subprocess
import sys
import tarfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version
from pathlib import Path

import pytest
from release_chain import wheels
from test_host import head

ROOT = Path(__file__).resolve().parents[1]
VERSION = "9.8.7"
ABOUT = f"pineforge_data-{VERSION}.dist-info"
LINUX = "cp311-abi3-manylinux_2_28_x86_64"
LINUX_ARM = "cp311-abi3-manylinux_2_28_aarch64"
MAC = "cp311-abi3-macosx_10_12_x86_64"
MAC_ARM = "cp311-abi3-macosx_11_0_arm64"
WINDOWS = "cp311-abi3-win_amd64"
PLAIN = "py3-none-any"


def test_trial_requires_a_tag_before_opening_the_distribution(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-I", str(ROOT / "scripts/try_wheels.py"),
         "--dist", str(tmp_path / "absent"), "--tries", str(ROOT / "native/core")],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 2, result.stderr
    assert "--tag" in result.stderr.splitlines()[-1]
    assert "Traceback" not in result.stderr


def built(tag: str) -> dict[str, bytes]:
    """What native/core/build.sh lays down on the system of this tag."""
    library, program = f"library for {tag}".encode(), head(tag) + f"program for {tag}".encode()
    if tag == WINDOWS:
        return {"_core.pyd": library, "pineforge-host.exe": program}
    return {"_core.abi3.so": library, "pineforge-host": program}


def hashed(name: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return f"{name},sha256={digest},{len(data)}\n"


def plain_wheel(**changed: bytes) -> bytes:
    """A small wheel in the form that hatchling writes."""
    files = {
        "pineforge_data/__init__.py": b'"""A made-up package."""\n',
        "pineforge_data/_core.py": b'raise ImportError("no compiled part")\n',
        f"{ABOUT}/METADATA": f"Metadata-Version: 2.4\nName: pineforge-data\nVersion: {VERSION}\n"
        "License-File: LICENSE\nRequires-Python: >=3.11\n\n# A guide\x0cwith odd lines \n".encode(),
        f"{ABOUT}/WHEEL": b"Wheel-Version: 1.0\nGenerator: hatchling 1.33.0\n"
        b"Root-Is-Purelib: true\nTag: py3-none-any\n",
        f"{ABOUT}/licenses/LICENSE": b"Our own license\n",
    }
    files.update({f"{ABOUT}/{name}": data for name, data in changed.items()})
    files[f"{ABOUT}/RECORD"] = (
        "".join(hashed(name, data) for name, data in files.items()) + f"{ABOUT}/RECORD,,\n"
    ).encode()
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as target:
        for name, data in files.items():
            info = zipfile.ZipInfo(name, (2026, 12, 27, 4, 12, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            target.writestr(info, data)
    return output.getvalue()


def source_archive(**files: bytes) -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as target:
        for name, data in files.items():
            info = tarfile.TarInfo(f"pineforge_data-{VERSION}/{name.replace('__', '/')}")
            info.size = len(data)
            target.addfile(info, io.BytesIO(data))
    return output.getvalue()


@pytest.fixture
def selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "native/core/parts.txt"
    path.parent.mkdir(parents=True)
    path.write_text("fetch\nhost\n", encoding="utf-8")
    return path


@pytest.fixture
def folders(tmp_path: Path, selection: Path) -> tuple[Path, Path]:
    """The two files that hatchling has built, and the compiled ones of each system."""
    dist, cores = tmp_path / "dist", tmp_path / "cores"
    dist.mkdir()
    (dist / f"pineforge_data-{VERSION}-py3-none-any.whl").write_bytes(plain_wheel())
    licenses = {"THIRD-PARTY-LICENSES.txt": b"Licenses of the crates\n"}
    (dist / f"pineforge_data-{VERSION}.tar.gz").write_bytes(
        source_archive(**{"tests__THIRD-PARTY-LICENSES.txt": b"another\n"}, **licenses)
    )
    for tag in wheels.CORES:
        folder = cores / f"core-{tag}-3"
        folder.mkdir(parents=True)
        for name, data in built(tag).items():
            (folder / name).write_bytes(data)
    return dist, cores


def members(wheel: Path) -> dict[str, tuple[bytes, tuple[int, ...], int, int]]:
    with zipfile.ZipFile(wheel) as zipped:
        assert zipped.testzip() is None
        return {
            info.filename: (
                zipped.read(info), info.date_time, info.external_attr, info.compress_type
            )
            for info in zipped.infolist()
        }


def test_five_wheels_join_the_two_files_and_leave_them_alone(folders) -> None:
    dist, cores = folders
    before = {path.name: path.read_bytes() for path in dist.iterdir()}
    wheels.pack(dist, cores)
    after = {path.name: path.read_bytes() for path in dist.iterdir()}
    assert set(after) == {
        f"pineforge_data-{VERSION}.tar.gz",
        f"pineforge_data-{VERSION}-py3-none-any.whl",
        f"pineforge_data-{VERSION}-cp311-abi3-manylinux_2_28_x86_64.whl",
        f"pineforge_data-{VERSION}-cp311-abi3-manylinux_2_28_aarch64.whl",
        f"pineforge_data-{VERSION}-cp311-abi3-macosx_10_12_x86_64.whl",
        f"pineforge_data-{VERSION}-cp311-abi3-macosx_11_0_arm64.whl",
        f"pineforge_data-{VERSION}-cp311-abi3-win_amd64.whl",
    }
    assert {name: after[name] for name in before} == before


@pytest.mark.parametrize("parts", ["fetch\n", "check\n", "fetch\ncheck\n"])
def test_five_libraries_without_the_program(folders, selection: Path, parts: str) -> None:
    dist, cores = folders
    selection.write_text(parts, encoding="utf-8")
    for tag in wheels.CORES:
        _, program = built(tag)
        (cores / f"core-{tag}-3" / program).unlink()
    wheels.pack(dist, cores)
    plain = members(dist / f"pineforge_data-{VERSION}-{PLAIN}.whl")
    for tag in wheels.CORES:
        library, _ = built(tag)
        made = members(dist / f"pineforge_data-{VERSION}-{tag}.whl")
        assert set(made) - set(plain) == {
            f"pineforge_data/{library}", f"{ABOUT}/licenses/THIRD-PARTY-LICENSES.txt",
        }
        assert made[f"pineforge_data/{library}"][0] == built(tag)[library]
        assert not any(row[2] >> 16 & 0o111 for row in made.values())


def test_a_program_cannot_select_itself(folders, selection: Path) -> None:
    dist, cores = folders
    selection.write_text("fetch\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"expected exactly _core\.abi3\.so for .*pineforge-host"):
        wheels.pack(dist, cores)
    assert len(list(dist.iterdir())) == 2


@pytest.mark.parametrize("parts", ["", "fetch\nhost\nhost\n", "unknown\nhost\n", "fetch host\n"])
def test_an_ambiguous_selection_stops_the_build(folders, selection: Path, parts: str) -> None:
    dist, cores = folders
    selection.write_text(parts, encoding="utf-8")
    with pytest.raises(ValueError, match=r"parts\.txt"):
        wheels.pack(dist, cores)
    assert len(list(dist.iterdir())) == 2


@pytest.mark.parametrize("tag", [LINUX, LINUX_ARM, MAC, MAC_ARM, WINDOWS])
def test_each_of_the_five_is_the_plain_wheel_and_its_compiled_files(folders, tag: str) -> None:
    dist, cores = folders
    wheels.pack(dist, cores)
    plain = members(dist / f"pineforge_data-{VERSION}-py3-none-any.whl")
    made = members(dist / f"pineforge_data-{VERSION}-{tag}.whl")
    library = "pineforge_data/_core" + (".pyd" if tag == WINDOWS else ".abi3.so")
    program = f"pineforge_data-{VERSION}.data/scripts/pineforge-host"
    program += ".exe" if tag == WINDOWS else ""
    licenses = f"{ABOUT}/licenses/THIRD-PARTY-LICENSES.txt"
    assert set(made) - set(plain) == {library, program, licenses}
    assert not set(plain) - set(made)
    assert [made[name][0] for name in (library, program)] == list(built(tag).values())
    assert made[licenses][0] == b"Licenses of the crates\n"
    # pip gives a file the right to be started when the wheel says so, and only the program has it.
    assert {name for name, row in made.items() if row[2] >> 16 & 0o111} == {program}
    assert made[program][2] >> 16 == 0o100755
    changed = {name for name in plain if plain[name] != made[name]}
    assert changed == {f"{ABOUT}/WHEEL", f"{ABOUT}/METADATA", f"{ABOUT}/RECORD"}
    assert made[f"{ABOUT}/METADATA"][0] == plain[f"{ABOUT}/METADATA"][0].replace(
        b"License-File: LICENSE\n",
        b"License-File: LICENSE\nLicense-File: THIRD-PARTY-LICENSES.txt\n",
    )
    assert made[f"{ABOUT}/WHEEL"][0].decode().splitlines() == [
        "Wheel-Version: 1.0",
        "Generator: hatchling 1.33.0",
        "Root-Is-Purelib: false",
        f"Tag: {tag}",
    ]
    # The list names every file once, in the archive's own order, with its true sum and size.
    assert made[f"{ABOUT}/RECORD"][0].decode() == "".join(
        f"{name},,\n" if name == f"{ABOUT}/RECORD" else hashed(name, row[0])
        for name, row in made.items()
    )
    names = list(made)
    assert names[names.index(f"{ABOUT}/METADATA") - 2 :][:2] == [library, program]
    assert names[-1] == f"{ABOUT}/RECORD"


def test_the_same_cores_give_the_same_bytes(folders, tmp_path: Path) -> None:
    dist, cores = folders
    again = tmp_path / "again"
    again.mkdir()
    for path in dist.iterdir():
        (again / path.name).write_bytes(path.read_bytes())
    wheels.pack(dist, cores)
    wheels.pack(again, cores)
    assert {path.name: path.read_bytes() for path in dist.iterdir()} == {
        path.name: path.read_bytes() for path in again.iterdir()
    }


@pytest.mark.parametrize("tag", [LINUX, LINUX_ARM, MAC, MAC_ARM, WINDOWS])
@pytest.mark.parametrize("fault", ["library", "program", "both", "extra"])
def test_anything_but_the_two_compiled_files_is_refused(folders, tag: str, fault: str) -> None:
    dist, cores = folders
    folder = cores / f"core-{tag}-3"
    library, program = built(tag)
    if fault in {"library", "both"}:
        (folder / library).unlink()
    if fault in {"program", "both"}:
        (folder / program).unlink()
    if fault == "extra":
        (folder / "notes.txt").write_bytes(b"what else lay there")
    with pytest.raises(ValueError, match=f"expected exactly {library} and {program} for {tag};"):
        wheels.pack(dist, cores)
    assert not list(dist.glob(f"*{tag}*"))


@pytest.mark.parametrize("tag", [LINUX, LINUX_ARM, MAC, MAC_ARM, WINDOWS])
@pytest.mark.parametrize("split", [False, True], ids=["duplicate", "split"])
def test_two_attempts_never_make_one_wheel(folders, tag: str, split: bool) -> None:
    dist, cores = folders
    another = cores / f"core-{tag}-4"
    another.mkdir()
    _, name = built(tag)
    program = cores / f"core-{tag}-3" / name
    (another / program.name).write_bytes(program.read_bytes())
    if split:
        program.unlink()
    with pytest.raises(ValueError, match=tag):
        wheels.pack(dist, cores)
    assert not list(dist.glob(f"*{tag}*"))


@pytest.mark.parametrize("tag", [LINUX, LINUX_ARM, MAC, MAC_ARM, WINDOWS])
def test_a_program_for_another_system_stops_the_build(folders, tag: str) -> None:
    dist, cores = folders
    other = LINUX if tag != LINUX else LINUX_ARM
    program = list(built(tag))[1]
    (cores / f"core-{tag}-3" / program).write_bytes(head(other))
    with pytest.raises(ValueError, match=f"{program}: expected a program for {tag}"):
        wheels.pack(dist, cores)
    assert not list(dist.glob(f"*{tag}*"))


def test_without_the_licenses_of_the_crates_nothing_is_made(folders) -> None:
    dist, cores = folders
    archive = dist / f"pineforge_data-{VERSION}.tar.gz"
    archive.write_bytes(source_archive(**{"tests__THIRD-PARTY-LICENSES.txt": b"another\n"}))
    with pytest.raises(ValueError, match=r"the source archive has no THIRD-PARTY-LICENSES\.txt"):
        wheels.pack(dist, cores)
    assert len(list(dist.iterdir())) == 2


@pytest.mark.parametrize(
    "described",
    [
        b"Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: py3-none-any\n",
        b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: cp311-abi3-win_amd64\n",
        b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\nTag: py3-none-any\n",
    ],
    ids=["not-plain", "another-system", "doubled-tag"],
)
def test_a_wheel_that_is_not_the_plain_one_is_refused(described: bytes) -> None:
    with pytest.raises(ValueError, match="the plain wheel has no single line"):
        wheels.with_core(plain_wheel(WHEEL=described), LINUX, built(LINUX), b"licenses")


@pytest.mark.parametrize("tag", [LINUX, WINDOWS])
@pytest.mark.parametrize("name", ["_core.abi3.so", "pineforge-host"])
def test_a_wheel_that_has_a_compiled_file_already_is_refused(tag: str, name: str) -> None:
    once = wheels.with_core(plain_wheel(), LINUX, {name: b"compiled"}, b"licenses")
    with pytest.raises(ValueError, match="a compiled file already"):
        wheels.with_core(once, tag, built(tag), b"licenses")


def test_another_file_goes_where_its_name_says(tmp_path: Path) -> None:
    added = {"_core.abi3.so": b"library", "pineforge_data/_other.abi3.so": b"another library"}
    wheel = tmp_path / "made.whl"
    wheel.write_bytes(wheels.with_core(plain_wheel(), LINUX, added, b"licenses"))
    made = members(wheel)
    assert made["pineforge_data/_core.abi3.so"][0] == b"library"
    assert made["pineforge_data/_other.abi3.so"][0] == b"another library"
    assert hashed("pineforge_data/_other.abi3.so", b"another library") in (
        made[f"{ABOUT}/RECORD"][0].decode()
    )
    with pytest.raises(ValueError, match="a compiled file already"):
        wheels.with_core(plain_wheel(), LINUX, {"pineforge_data/__init__.py": b""}, b"licenses")


@pytest.mark.parametrize("changed", [b"Our own license, changed\n", None], ids=["sum", "lost"])
def test_a_wheel_whose_own_list_is_wrong_is_refused(changed: bytes | None) -> None:
    broken = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(plain_wheel())) as source,
        zipfile.ZipFile(broken, "w") as target,
    ):
        for info in source.infolist():
            if not info.filename.endswith("/LICENSE"):
                target.writestr(info, source.read(info))
            elif changed is not None:
                target.writestr(info, changed)
    with pytest.raises(ValueError, match="the plain wheel's list of files is wrong"):
        wheels.with_core(broken.getvalue(), LINUX, built(LINUX), b"licenses")


def test_a_library_in_the_source_tree_stays_out_of_the_plain_wheel() -> None:
    # Whoever works on the core lays it there; hatchling leaves out what .gitignore names.
    ignored = (ROOT / ".gitignore").read_text().splitlines()
    libraries = {place for places in wheels.CORES.values() for place in places.values()}
    assert {f"/src/{place}" for place in libraries if "_core" in place} <= set(ignored)
    assert {"/src/pineforge_data/_core.abi3.so", "/src/pineforge_data/_core.pyd"} <= set(ignored)


SEVEN = [
    f"pineforge_data-{VERSION}.tar.gz",
    *(f"pineforge_data-{VERSION}-{tag}.whl" for tag in (PLAIN, *wheels.CORES)),
]


def test_the_seven_files_count_and_so_do_the_two_of_an_older_version() -> None:
    wheels.require_files(SEVEN)
    wheels.require_files(SEVEN, all_seven=True)
    wheels.require_files(SEVEN[:2])
    with pytest.raises(ValueError, match="expected 7 files"):
        wheels.require_files(SEVEN[:2], all_seven=True)


@pytest.mark.parametrize("missing", SEVEN)
def test_any_missing_file_is_noticed(missing: str) -> None:
    with pytest.raises(ValueError, match="expected"):
        wheels.require_files([name for name in SEVEN if name != missing])


@pytest.mark.parametrize(
    "extra",
    [
        SEVEN[0],
        SEVEN[1],
        f"pineforge_data-{VERSION}-cp311-abi3-win_arm64.whl",
        f"pineforge_data-{VERSION}-cp312-abi3-win_amd64.whl",
        "pineforge_data-9.8.6-py3-none-any.whl",
        "pineforge_data-9.8.6.tar.gz",
        "another_package-9.8.7-py3-none-any.whl",
        "notes.txt",
    ],
)
@pytest.mark.parametrize("names", [SEVEN, SEVEN[:2]], ids=["seven", "two"])
def test_anything_else_beside_them_is_refused(names: list[str], extra: str) -> None:
    with pytest.raises(ValueError, match="expected"):
        wheels.require_files([*names, extra])


def glibc(minor: int, machine: str) -> list[str]:
    """The names that pip gives to a Linux with glibc 2.<minor>, from the newest to the oldest."""
    oldest = 5 if machine == "x86_64" else 17
    return [f"manylinux_2_{older}_{machine}" for older in range(minor, oldest - 1, -1)]


# A person's system, as the options that make pip choose for it, and the file it has to take.
SYSTEMS = {
    "Linux x86_64 with glibc 2.28": (glibc(28, "x86_64"), [], LINUX),
    "Linux x86_64 with glibc 2.43": (glibc(43, "x86_64"), [], LINUX),
    "Linux aarch64 with glibc 2.28": (glibc(28, "aarch64"), [], LINUX_ARM),
    "Linux aarch64 with glibc 2.43": (glibc(43, "aarch64"), [], LINUX_ARM),
    "macOS 10.12 x86_64": (["macosx_10_12_x86_64"], [], MAC),
    "macOS 15 x86_64": (["macosx_15_0_x86_64"], [], MAC),
    "macOS 11 arm64": (["macosx_11_0_arm64"], [], MAC_ARM),
    "macOS 26 arm64": (["macosx_26_0_arm64"], [], MAC_ARM),
    "Windows x86_64": (["win_amd64"], [], WINDOWS),
    "Windows x86_64, Python 3.12": (["win_amd64"], ["--python-version", "3.12"], WINDOWS),
    "Windows x86_64, Python 3.15": (["win_amd64"], ["--python-version", "3.15"], WINDOWS),
    "macOS 15 arm64, Python 3.15": (
        ["macosx_15_0_arm64"], ["--python-version", "3.15"], MAC_ARM
    ),
    "Linux x86_64, Python 3.15": (glibc(39, "x86_64"), ["--python-version", "3.15"], LINUX),
    "Linux x86_64 with glibc 2.27": (glibc(27, "x86_64"), [], PLAIN),
    "Linux aarch64 with glibc 2.27": (glibc(27, "aarch64"), [], PLAIN),
    "Alpine x86_64": (["musllinux_1_2_x86_64", "musllinux_1_1_x86_64"], [], PLAIN),
    "Alpine aarch64": (["musllinux_1_2_aarch64", "musllinux_1_1_aarch64"], [], PLAIN),
    "Linux on a 32-bit ARM": (["manylinux_2_36_armv7l", "linux_armv7l"], [], PLAIN),
    "Linux i686": (["manylinux_2_28_i686"], [], PLAIN),
    "Linux ppc64le": (["manylinux_2_28_ppc64le"], [], PLAIN),
    "Linux s390x": (["manylinux_2_28_s390x"], [], PLAIN),
    "Linux riscv64": (["manylinux_2_39_riscv64"], [], PLAIN),
    "macOS 10.11 x86_64": (["macosx_10_11_x86_64"], [], PLAIN),
    "Windows arm64": (["win_arm64"], [], PLAIN),
    "Windows 32-bit": (["win32"], [], PLAIN),
    "FreeBSD": (["freebsd_14_1_release_amd64"], [], PLAIN),
    "Linux x86_64, free-threaded Python 3.14": (
        glibc(39, "x86_64"), ["--python-version", "3.14", "--abi", "cp314t"], PLAIN
    ),
    "Linux x86_64, PyPy 3.11": (
        glibc(39, "x86_64"), ["--implementation", "pp", "--abi", "pypy311_pp73"], PLAIN
    ),
}


def choose(dist: Path, target: Path, platforms: list[str], options: list[str]) -> list[str]:
    """pip's own choice for another system, from the folder alone."""
    words = ["--implementation", "cp", "--python-version", "3.11", *options]
    if "--implementation" in options:
        words = words[2:]
    for platform in platforms:
        words += ["--platform", platform]
    completed = subprocess.run(
        [
            sys.executable, "-I", "-m", "pip", "--disable-pip-version-check", "download", "-q",
            "--no-index", "--find-links", str(dist), "--no-deps", "--only-binary", ":all:",
            "--dest", str(target), *words, "pineforge-data",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return [path.name for path in target.iterdir()]


def test_pip_takes_the_right_file_on_every_system(folders, tmp_path: Path) -> None:
    dist, cores = folders
    wheels.pack(dist, cores)
    systems = dict(SYSTEMS)
    if tuple(int(part) for part in version("pip").split(".")[:2]) < (24, 1):
        # Every free-threaded Python brings a newer pip; this one doesn't know them yet.
        del systems["Linux x86_64, free-threaded Python 3.14"]
    with ThreadPoolExecutor(4) as pool:
        chosen = {
            system: pool.submit(choose, dist, tmp_path / str(index), platforms, options)
            for index, (system, (platforms, options, _tag)) in enumerate(systems.items())
        }
    assert {system: found.result() for system, found in chosen.items()} == {
        system: [f"pineforge_data-{VERSION}-{tag}.whl"]
        for system, (_platforms, _options, tag) in systems.items()
    }


@pytest.mark.parametrize(
    "statement",
    ["from pineforge_data import _core", "import pineforge_data._core"],
)
def test_without_a_compiled_part_one_sentence_names_the_five_systems(statement: str) -> None:
    code = f"""
import sys
sys.path.insert(0, {str(ROOT / "src")!r})
import pineforge_data
assert not hasattr(pineforge_data, "_core")
try:
    {statement}
except ImportError as error:
    print(error)
"""
    completed = subprocess.run(
        [sys.executable, "-IS", "-"], input=code, capture_output=True, text=True, check=True
    )
    sentence = completed.stdout.strip()
    for words in (
        "Linux x86_64 and aarch64 (glibc 2.28 or newer)", "macOS x86_64 and arm64",
        "Windows x86_64", "Python 3.11 or newer", "works without it",
    ):
        assert words in sentence
    assert "\n" not in sentence and sentence.endswith(".") and ". " not in sentence
