# The compiled part of pineforge-data

This crate becomes the module `pineforge_data._core` in the wheels for five systems. What stands
here now is a stand-in with two functions; it keeps the way to every system tried and open.

CI runs `cargo build --release --locked` here on each of the five and takes one file, the library
`_core`. So whatever the crate does:

- the library is called `_core` and is a `cdylib`; `pyo3` keeps the feature `abi3-py311`, which
  makes one library serve Python 3.11 and every later one;
- `build.rs` keeps its one line, or macOS doesn't link;
- `Cargo.lock` is committed and `rust-toolchain.toml` names the Rust version;
- it compiles in the image `manylinux_2_28` (glibc 2.28, a C compiler, no OpenSSL headers), with
  the Xcode tools on macOS and with MSVC on Windows;
- every crate that is linked in has a license text in its package and a license on
  [the short list](../../docs/releasing.md#the-seven-files), because the wheels carry the texts;
- `try_core.py` lies beside it, uses the installed module and fails when an answer is wrong. It
  needs nothing but Python, and no network. CI runs it on every system.

The version in `Cargo.toml` stays `0.0.0`: the package's own number stands in `pyproject.toml`.

To use it from a checkout (`python -m pip install -e .`), compile it and lay the library beside
the package's own files. Git and the build of the plain wheel both leave it out:

```console
PYO3_BUILD_EXTENSION_MODULE=1 cargo build --release --locked --manifest-path native/core/Cargo.toml
cp native/core/target/release/lib_core.so src/pineforge_data/_core.abi3.so
python native/core/try_core.py
```

On macOS the library is called `lib_core.dylib` and gets the same new name; on Windows it is
`_core.dll` and becomes `_core.pyd`. How the finished wheels are made stands in
[the releasing guide](../../docs/releasing.md#the-seven-files).
