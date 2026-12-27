# The data extension

`pineforge_data._core` checks price files and writes resumable downloads.
Installing a wheel needs no Rust compiler.
`fetch/` contains the downloader, `src/` the price checker and `python/` its bindings.
`python/extension/` registers the selected functions in one module.
`parts.txt` selects the components; Cargo.lock pins the workspace dependencies.
Run `bash native/core/build.sh` from the repository root to build for this system.
For an editable install, copy the library from `out/` into `src/pineforge_data/`.
Run `python native/core/try_core.py` to check the installed library offline.
The native wheels include dependency notices in `THIRD-PARTY-LICENSES.txt`.
