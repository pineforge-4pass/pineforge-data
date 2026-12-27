"""The file with the licenses of everything that is compiled into the five libraries."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from release_chain import crates, wheels

PAGE = """<!DOCTYPE html>
<h1>Copyright notices for The Rust Standard Library</h1>
<h2 id="in-tree-files">In-tree files</h2>
<p>These cover the in-tree source files:</p>
<div><p><b>File/Directory:</b> <code>.</code></p>

    <p><b>License:</b> Apache-2.0 OR MIT</p>
    <p><b>Copyright:</b> The Rust Project Developers</p></div>
<div><p><b>File/Directory:</b> <code>library/unicode</code></p>
    <p><b>License:</b> {unicode}</p></div>
<h2 id="out-of-tree-dependencies">Out-of-tree dependencies</h2>
    <h3>\N{PACKAGE} hash-table-0.15.2</h3>
    <p><b>License:</b> MIT OR Apache-2.0</p>
        <details><summary><code>LICENSE-MIT</code></summary>
                <pre>
Copyright (c) A &#34;hashing&#34; person

MIT words
                </pre></details>
    <h3>\N{PACKAGE} only-for-its-tests-1.0.0</h3>
    <p><b>License:</b> GPL-3.0-only</p>
"""
COMPILER_PAGE = """<h1>Copyright notices for The Rust Toolchain</h1>
    <h3>\N{PACKAGE} hash-table-0.99.0</h3>
    <p><b>License:</b> GPL-3.0-only</p>
    <h3>\N{PACKAGE} left_out-1.0.0</h3>
    <p><b>License:</b> Apache-2.0/MIT</p>
        <details><summary><code>LICENSE-MIT</code></summary>
                <pre>
MIT words of one
                </pre></details>
    <h3>\N{PACKAGE} left_out-2.0.0</h3>
    <p><b>License:</b> MIT</p>
        <details><summary><code>LICENSE</code></summary>
                <pre>
MIT words of two
                </pre></details>
"""


def package(root: Path, name: str, license: str | None, *, kind: str = "lib", **texts: str) -> str:
    """Lay a crate's folder down as cargo unpacks it."""
    folder = root / "registry" / f"{name}-1.2.3"
    (folder / "src").mkdir(parents=True)
    (folder / "src/license.rs").write_text("// code, no license text\n")
    (folder / "Cargo.toml").write_text("[package]\n")
    for file, text in texts.items():
        path = folder / file.replace("__", "/").replace("_", "-")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return json.dumps({
        "id": name, "name": name, "version": "1.2.3", "license": license,
        "manifest_path": str(folder / "Cargo.toml"), "targets": [{"kind": [kind]}],
    })


def metadata(packages: list[str], **uses: list[tuple[str, str | None]]) -> dict[str, Any]:
    """What `cargo metadata` prints; uses says for each crate what it needs and for what."""
    rows = [json.loads(row) for row in packages]
    return {
        "packages": rows,
        "resolve": {
            "root": "core",
            "nodes": [
                {
                    "id": row["id"],
                    "deps": [
                        {"pkg": name, "dep_kinds": [{"kind": kind}]}
                        for name, kind in uses.get(row["id"], [])
                    ],
                }
                for row in rows
            ],
        },
    }


@pytest.fixture
def toolchain(tmp_path: Path) -> Path:
    about = tmp_path / "sysroot/share/doc/rust"
    (about / "licenses").mkdir(parents=True)
    (about / "COPYRIGHT-library.html").write_text(PAGE.replace("{unicode}", "Unicode-3.0"))
    (about / "COPYRIGHT.html").write_text(COMPILER_PAGE)
    for name in ("Apache-2.0", "MIT", "Unicode-3.0", "GPL-3.0-only"):
        (about / "licenses" / f"{name}.txt").write_text(f"{name} words\n")
    library = tmp_path / "sysroot/lib/rustlib/x86_64-unknown-linux-gnu/lib"
    library.mkdir(parents=True)
    for name in ("std", "core", "hash_table", "left_out"):
        (library / f"lib{name}-0123456789abcdef.rlib").write_bytes(b"")
    return tmp_path / "sysroot"


@pytest.mark.parametrize(
    "expression,answer",
    [
        ("MIT", True),
        ("MIT OR Apache-2.0", True),
        ("MIT/Apache-2.0", True),
        ("Apache-2.0 WITH LLVM-exception", True),
        ("Apache-2.0 AND ISC", True),
        ("Unlicense OR MIT", True),
        ("(MIT OR Apache-2.0) AND Unicode-3.0", True),
        ("MIT OR Zlib OR GPL-3.0-only", True),
        ("BSD-3-Clause", True),
        ("Apache-2.0 WITH LLVM-exception AND (Apache-2.0 OR MIT)", True),
        ("MPL-2.0", False),
        ("CDLA-Permissive-2.0", False),
        ("GPL-3.0-only", False),
        ("MIT AND GPL-3.0-only", False),
        ("(MIT OR GPL-3.0-only) AND MPL-2.0", False),
        ("MIT AND (GPL-3.0-only OR MPL-2.0)", False),
        ("MIT OR", False),
        ("(MIT", False),
        ("MIT Apache-2.0", False),
        ("Apache-2.0 WITH Other-exception", False),
        ("mit", False),
        ("", False),
    ],
)
def test_the_short_list_decides_every_expression(expression: str, answer: bool) -> None:
    assert crates.allowed(expression) is answer


def test_only_what_is_linked_counts(tmp_path: Path) -> None:
    rows = [
        package(tmp_path, "core", "Apache-2.0"),
        package(tmp_path, "direct", "MIT"),
        package(tmp_path, "behind", "MIT"),
        package(tmp_path, "macro", "MIT", kind="proc-macro"),
        package(tmp_path, "of-the-macro", "MIT"),
        package(tmp_path, "builder", "MIT"),
        package(tmp_path, "tester", "MIT"),
    ]
    data = metadata(
        rows,
        core=[("direct", None), ("macro", None), ("builder", "build"), ("tester", "dev")],
        direct=[("behind", None), ("core", None)],
        macro=[("of-the-macro", None)],
    )
    assert {row["name"] for row in crates.linked(data)} == {"direct", "behind"}


def test_a_crate_brings_all_its_texts_and_no_code(tmp_path: Path) -> None:
    row = json.loads(package(
        tmp_path, "direct", "MIT", LICENSE_MIT="One  \r\nTwo\r\n\r\n", NOTICE="Named",
        third__LICENSE="Another's\n", LICENSES__ISC="A folder of them\n", README="Words",
    ))
    old = Path(row["manifest_path"]).with_name("COPYING")
    old.write_bytes("\N{COPYRIGHT SIGN} 1998 in an old encoding".encode("latin-1"))
    part = crates.crate(row)
    assert part == ("direct 1.2.3", "MIT", {
        "COPYING": "\N{COPYRIGHT SIGN} 1998 in an old encoding\n",
        "LICENSE-MIT": "One\nTwo\n", "LICENSES/ISC": "A folder of them\n", "NOTICE": "Named\n",
        "third/LICENSE": "Another's\n",
    })


@pytest.mark.parametrize(
    "license,texts,message",
    [
        ("MIT", {}, "direct 1.2.3: its package has no license text"),
        ("MIT", {"NOTICE": "Named"}, "direct 1.2.3: its package has no license text"),
        ("MIT", {"third__LICENSE": "One"}, "direct 1.2.3: its package has no license text"),
        ("MPL-2.0", {"LICENSE": "Words"}, "direct 1.2.3: license MPL-2.0 is not on the short list"),
        (None, {"LICENSE": "Words"}, "direct 1.2.3: license not named is not on the short list"),
    ],
)
def test_a_crate_without_a_text_or_with_another_license_stops_the_build(
    tmp_path: Path, license: str | None, texts: dict[str, str], message: str
) -> None:
    part = crates.crate(json.loads(package(tmp_path, "direct", license, **texts)))
    with pytest.raises(ValueError, match=f"^{message}$"):
        crates.check([part])


def test_the_standard_library_is_named_with_what_lies_in_it(toolchain: Path) -> None:
    own, table, *left_out = crates.standard_library(toolchain)
    assert own.name == "Rust standard library"
    assert own.license == "(Apache-2.0 OR MIT) AND (Unicode-3.0)"
    assert own.texts == {
        "COPYRIGHT": "These cover the in-tree source files:\nFile/Directory: .\n"
        "License: Apache-2.0 OR MIT\nCopyright: The Rust Project Developers\n"
        "File/Directory: library/unicode\nLicense: Unicode-3.0\n",
        "LICENSE-Apache-2.0": "Apache-2.0 words\n",
        "LICENSE-MIT": "MIT words\n",
        "LICENSE-Unicode-3.0": "Unicode-3.0 words\n",
    }
    # What only its tests use isn't linked, so its license doesn't matter.
    assert table == (
        "hash-table 0.15.2 (in the Rust standard library)", "MIT OR Apache-2.0",
        {"LICENSE-MIT": 'Copyright (c) A "hashing" person\n\nMIT words\n'},
    )
    # The library's own page doesn't know this one, the compiler's page has two versions of it.
    assert left_out == [
        ("left_out 1.0.0 (in the Rust standard library)", "Apache-2.0/MIT",
         {"LICENSE-MIT": "MIT words of one\n"}),
        ("left_out 2.0.0 (in the Rust standard library)", "MIT",
         {"LICENSE": "MIT words of two\n"}),
    ]
    crates.check([own, table, *left_out])


@pytest.mark.parametrize("fault", ["another-license", "another-form", "a-crate-unnamed"])
def test_a_toolchain_that_says_something_else_stops_the_build(toolchain: Path, fault: str) -> None:
    page = toolchain / "share/doc/rust/COPYRIGHT-library.html"
    if fault == "another-license":
        page.write_text(PAGE.replace("{unicode}", "GPL-3.0-only"))
        with pytest.raises(ValueError, match="is not on the short list"):
            crates.check(crates.standard_library(toolchain))
    elif fault == "another-form":
        page.write_text("<h1>Copyright notices in a new form</h1>")
        with pytest.raises(ValueError, match="describes its library in another form"):
            crates.standard_library(toolchain)
    else:
        library = toolchain / "lib/rustlib/x86_64-unknown-linux-gnu/lib"
        (library / "libnew_thing-0123456789abcdef.rlib").write_bytes(b"")
        with pytest.raises(ValueError, match=r"these parts of its library: new_thing$"):
            crates.standard_library(toolchain)


def test_each_text_stands_once_under_everything_that_it_belongs_to() -> None:
    parts = [
        crates.Part("one 1.0", "MIT", {"LICENSE": "The same words\n"}),
        crates.Part("two 2.0", "MIT OR ISC", {"LICENSE-MIT": "The same words\n", "ISC": "Other\n"}),
    ]
    text = crates.document(parts)
    assert text.startswith(crates.HEAD)
    assert "- one 1.0, MIT\n- two 2.0, MIT OR ISC\n" in text
    assert text.count("The same words") == 1
    assert "one 1.0: LICENSE\ntwo 2.0: LICENSE-MIT\n" in text
    assert text.endswith("Other\n")


def test_the_crates_of_all_five_systems_are_collected(
    tmp_path: Path, toolchain: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert set(crates.TARGETS) == set(wheels.CORES)
    core = package(tmp_path, "core", "Apache-2.0")
    everywhere = package(tmp_path, "everywhere", "MIT", LICENSE="A\n")
    windows = package(tmp_path, "a-windows-thing", "MIT", LICENSE="B\n")
    asked = []

    def cargo(folder: Path, *words: str) -> str:
        assert folder == tmp_path / "core"
        if words[0] == "rustc":
            return f"{toolchain}\n"
        assert words[:4] == ("cargo", "metadata", "--locked", "--all-features")
        asked.append(words[-1])
        uses = [("everywhere", None)]
        rows = [core, everywhere]
        if "windows" in words[-1]:
            uses.append(("a-windows-thing", None))
            rows.append(windows)
        return json.dumps(metadata(rows, core=uses))

    monkeypatch.setattr(crates, "cargo", cargo)
    names = [part.name for part in crates.collect(tmp_path / "core")]
    assert sorted(asked) == sorted(crates.TARGETS.values())
    assert names == [
        "a-windows-thing 1.2.3", "everywhere 1.2.3", "Rust standard library",
        "hash-table 0.15.2 (in the Rust standard library)",
        "left_out 1.0.0 (in the Rust standard library)",
        "left_out 2.0.0 (in the Rust standard library)",
    ]
