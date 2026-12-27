# The compiled part of pineforge-data

This crate makes two files for the wheels of five systems: the library, which Python loads as
`pineforge_data._core`, and the program `pineforge-host`, which pip puts on the path. What stands
here now are stand-ins; they keep the way to every system tried and open.

`build.sh` compiles both and lays them into `out/`. CI runs it on each of the five systems, and
nothing else, so a new way to compile belongs into it and not into the workflows. Whatever the
crate does:

- the library is called `_core` and is a `cdylib`; `pyo3` keeps the feature `abi3-py311`, which
  makes one library serve Python 3.11 and every later one;
- the program compiles with `--features host --bin pineforge-host`. `pineforge-host --version`
  says `pineforge-host` and the package's number, and nothing else. The number comes from
  `PINEFORGE_HOST_VERSION`, which `build.sh` reads from `pyproject.toml`;
- `build.rs` keeps its one line, or macOS doesn't link the library;
- `.cargo/config.toml` keeps the C runtime inside on Windows, or the program doesn't start where
  the Visual C++ runtime is missing;
- `Cargo.lock` is committed and `rust-toolchain.toml` names the Rust version;
- it compiles in the image `manylinux_2_28` (glibc 2.28, a C compiler, no OpenSSL headers), with
  the Xcode tools on macOS and with MSVC on Windows;
- every crate that is linked in has a license text in its package and a license on
  [the short list](../../docs/releasing.md#the-seven-files), because the wheels carry the texts;
- `try_core.py` uses the installed library and `try_host.py` the installed program, and each fails
  when an answer is wrong. They need nothing but Python, and no network. CI runs every `try_*.py`
  in this folder on every system.

The version in `Cargo.toml` stays `0.0.0`: the package's own number stands in `pyproject.toml`.

To use the library from a checkout (`python -m pip install -e .`), compile it and lay it beside
the package's own files. Git and the build of the plain wheel both leave it out:

```console
bash native/core/build.sh
cp native/core/out/_core.* src/pineforge_data/
python native/core/try_core.py
```

On a Mac, say first which macOS the files have to run on: `export MACOSX_DEPLOYMENT_TARGET=11.0`,
or `10.12` on Intel. How the finished wheels are made stands in
[the releasing guide](../../docs/releasing.md#the-seven-files).
