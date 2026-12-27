"""The licenses of everything that is compiled for the five systems, in one file.

Cargo resolves the selected binaries' dependencies for each system from Cargo.lock. Each crate
brings its own texts. The Rust toolchain describes its standard library, which is linked as well.
A crate without a text stops the build, and so does a license outside the short list.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import subprocess
from pathlib import Path
from typing import Any, NamedTuple

from . import wheels
from .contract import require

ALLOWED = {
    "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "MIT", "Unicode-3.0", "Unicode-DFS-2016",
    "Zlib",
}
EXCEPTIONS = {"LLVM-exception"}  # An exception adds a permission to the license before it.
TARGETS = {
    "cp311-abi3-macosx_10_12_x86_64": "x86_64-apple-darwin",
    "cp311-abi3-macosx_11_0_arm64": "aarch64-apple-darwin",
    "cp311-abi3-manylinux_2_28_aarch64": "aarch64-unknown-linux-gnu",
    "cp311-abi3-manylinux_2_28_x86_64": "x86_64-unknown-linux-gnu",
    "cp311-abi3-win_amd64": "x86_64-pc-windows-msvc",
}
# The crates that the Rust project itself writes for its standard library.
OF_THE_LIBRARY_ITSELF = {
    "alloc", "compiler_builtins", "core", "panic_abort", "panic_unwind", "proc_macro",
    "profiler_builtins", "rustc_std_workspace_alloc", "rustc_std_workspace_core",
    "rustc_std_workspace_std", "std", "std_detect", "sysroot", "test", "unwind",
}
LICENSE = re.compile(r"(un)?licen[cs]e|copying", re.IGNORECASE)
NOTICE = re.compile(r"copyright|notice", re.IGNORECASE)
NO_TEXT = {".rs", ".toml", ".json", ".html", ".sh", ".py", ".yml", ".yaml"}
HEAD = """\
Licenses of the compiled part of pineforge-data

The compiled files in the Linux, macOS and Windows wheels include the software named below.
The LICENSE of pineforge-data covers everything else.
"""


class Part(NamedTuple):
    """One piece of software in the library, with the texts that have to travel with it."""

    name: str
    license: str
    texts: dict[str, str]


def allowed(expression: str) -> bool:
    """Whether the short list is enough to fulfil a license expression, choices included."""
    words = re.findall(r"[()/]|[^\s()/]+", expression)

    def either() -> bool:
        found = both()
        while words and words[0] in {"OR", "/"}:  # Older crates write MIT/Apache-2.0.
            words.pop(0)
            found = both() or found
        return found

    def both() -> bool:
        found = one()
        while words and words[0] == "AND":
            words.pop(0)
            found = one() and found
        return found

    def one() -> bool:
        word = words.pop(0)
        if word == "(":
            found = either()
            return words.pop(0) == ")" and found
        found = word in ALLOWED
        if words and words[0] == "WITH":
            words.pop(0)
            found = words.pop(0) in EXCEPTIONS and found
        return found

    try:
        return either() and not words
    except IndexError:  # The expression breaks off.
        return False


def linked(core: Path, target: str, package: str, *features: str) -> set[tuple[str, str]]:
    """Ask Cargo for the normal dependencies of one build, with its own feature selection."""
    tree = cargo(
        core, "cargo", "tree", "--locked", "--target", target, "-p", package, *features,
        "--edges", "normal,no-proc-macro", "--prefix", "none", "--format", "{p}",
        "--color", "never",
    )
    found = set()
    for line in tree.splitlines():
        # Cargo can append a path, source URL or a repeated-subtree marker.
        match = re.fullmatch(r"([\w-]+) v(\S+)(?: .*)?", line)
        if not match:
            raise ValueError(f"unexpected cargo tree entry: {line}")
        found.add((match[1], match[2]))
    require(any(name == package for name, _ in found), f"no dependency tree for {package}")
    return found


def third_party(
    metadata: dict[str, Any], core: Path, selected: set[tuple[str, str]]
) -> list[dict[str, Any]]:
    """Resolve each selected name and version to exactly one package and license directory."""
    extension = core / "python/extension"
    ours = {core, core / "fetch", core / "python", extension}
    # Cargo may also make a vendored dependency a workspace member. Only these exact paths
    # are covered by the package's Apache license; still follow their dependencies.
    seen = set()
    dependencies = []
    for package in metadata["packages"]:
        key = package["name"], package["version"]
        if key not in selected:
            continue
        require(key not in seen, f"ambiguous source for {key}")
        seen.add(key)
        folder = Path(package["manifest_path"]).parent
        local = package["id"] in metadata["workspace_members"] and package["source"] is None
        if folder in ours and local:
            require(package["license"] == "Apache-2.0", f"{folder}: expected Apache-2.0")
        else:
            dependencies.append(package)
    require(seen == selected, f"missing Cargo metadata for {sorted(selected - seen)}")
    return dependencies


def clean(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.splitlines()).strip("\n") + "\n"


def decoded(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def crate(package: dict[str, Any]) -> Part:
    """A crate with every text that its package brings, also for what it has taken from others."""
    folder = Path(package["manifest_path"]).parent
    texts = {}
    for path in sorted(folder.rglob("*")):
        name = path.relative_to(folder)
        told = any(LICENSE.match(part) or NOTICE.match(part) for part in name.parts)
        if told and path.is_file() and path.suffix.lower() not in NO_TEXT:
            texts[name.as_posix()] = clean(decoded(path.read_bytes()))
    return Part(f"{package['name']} {package['version']}", package["license"] or "", texts)


def standard_library(sysroot: Path) -> list[Part]:
    """What the toolchain says about its own library and about each crate that lies in it."""
    about = sysroot / "share/doc/rust"
    page = (about / "COPYRIGHT-library.html").read_text(encoding="utf-8")
    own = page.partition('<h2 id="in-tree-files">')[2].partition("</h2>")[2].partition("<h2")[0]
    words = html.unescape(re.sub(r"<[^>]+>", "", own))
    notice = "\n".join(" ".join(line.split()) for line in words.splitlines() if line.strip())
    licenses = list(dict.fromkeys(re.findall(r"^License: (.+)$", notice, re.MULTILINE)))
    require(licenses, "the toolchain describes its library in another form")
    named = set(re.findall(r"[A-Za-z0-9.-]+", " ".join(licenses))) - {"AND", "OR", "WITH"}
    texts = {"COPYRIGHT": clean(notice)}
    for name in sorted(named):
        texts[f"LICENSE-{name}"] = clean((about / "licenses" / f"{name}.txt").read_text("utf-8"))
    inside = {
        match[1]
        for path in sysroot.glob("lib/rustlib/*/lib/*.rlib")
        if (match := re.fullmatch(r"lib(\w+)-[0-9a-f]+\.rlib", path.name))
    }
    # The page about the library leaves some of its crates out; the one about the compiler, which
    # uses them as well, has those.
    others = described(page, inside)
    compiler = (about / "COPYRIGHT.html").read_text(encoding="utf-8")
    others |= described(compiler, inside - others.keys())
    missing = inside - others.keys() - OF_THE_LIBRARY_ITSELF
    require(
        inside and not missing,
        f"the toolchain doesn't describe these parts of its library: {', '.join(sorted(missing))}",
    )
    return [
        Part("Rust standard library", " AND ".join(f"({row})" for row in licenses), texts),
        *(part for _name, parts in sorted(others.items()) for part in parts),
    ]


def described(page: str, wanted: set[str]) -> dict[str, list[Part]]:
    """Every version of the wanted crates on one of the toolchain's pages."""
    found: dict[str, list[Part]] = {}
    for section in page.split("<h3>")[1:]:
        title = re.match(r"\W*([\w-]+)-([0-9][^<]*)</h3>", section)
        license_row = re.search(r"<b>License:</b>(.*?)</p>", section, re.DOTALL)
        if title and license_row and (name := title[1].replace("-", "_")) in wanted:
            rows = re.findall(
                r"<summary><code>(.*?)</code></summary>\s*<pre>(.*?)</pre>", section, re.DOTALL
            )
            found.setdefault(name, []).append(Part(
                f"{title[1]} {title[2]} (in the Rust standard library)",
                html.unescape(license_row[1]).strip(),
                {html.unescape(file): clean(html.unescape(text)) for file, text in rows},
            ))
    return found


def check(parts: list[Part]) -> None:
    problems = [
        f"{part.name}: license {part.license or 'not named'} is not on the short list"
        for part in parts
        if not allowed(part.license)
    ] + [
        f"{part.name}: its package has no license text"
        for part in parts
        # A text in a deeper folder covers only what lies there.
        if not any(LICENSE.match(name) for name in part.texts)
    ]
    require(not problems, "; ".join(problems))


def document(parts: list[Part]) -> str:
    """Name every part, then print each different text once, under all that it belongs to."""
    owners: dict[str, list[str]] = {}
    for part in parts:
        for name, text in part.texts.items():
            owners.setdefault(text, []).append(f"{part.name}: {name}")
    rule = "=" * 80
    return "\n".join([
        HEAD,
        *(f"- {part.name}, {part.license}" for part in parts),
        *(f"\n{rule}\n{chr(10).join(names)}\n{rule}\n\n{text}" for text, names in owners.items()),
    ])


def cargo(core: Path, *words: str) -> str:
    return subprocess.check_output(words, cwd=core, text=True, encoding="utf-8")


def collect(core: Path) -> list[Part]:
    core = core.resolve()
    parts = wheels.parts(core)
    features = ["--no-default-features"]
    for name in sorted(parts - {"host"}):
        features.extend(["--features", name])
    selected = set()
    for target in TARGETS.values():
        selected |= linked(core, target, "pineforge-data-core", *features)
        if "host" in parts:
            selected |= linked(core, target, "pineforge-price-core", "--features", "host")
    # Metadata unifies features across the workspace. Use it for paths, never for selection.
    metadata = json.loads(cargo(core, "cargo", "metadata", "--locked", "--all-features",
                                "--format-version", "1"))
    packages = third_party(metadata, core, selected)
    crates = [
        crate(package)
        for package in sorted(packages, key=lambda row: (row["name"], row["version"]))
    ]
    return crates + standard_library(Path(cargo(core, "rustc", "--print", "sysroot").strip()))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, default=Path("native/core"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    parts = collect(args.core)
    check(parts)
    args.output.write_text(document(parts), encoding="utf-8", newline="\n")
    print(f"{args.output}: the licenses of {len(parts)} parts")


if __name__ == "__main__":
    main()
