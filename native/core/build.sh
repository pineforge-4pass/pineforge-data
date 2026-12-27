#!/usr/bin/env bash
# Compile the library and the program for the system that this runs on, and lay them into
# native/core/out under the names that they have in the wheels. CI runs this on all five.
set -euo pipefail
cd "$(dirname "$0")"
PATH="${CARGO_HOME:-$HOME/.cargo}/bin:$PATH"
export PYO3_BUILD_EXTENSION_MODULE=1 # Python itself brings what the library needs from it.
PINEFORGE_HOST_VERSION="$(awk -F '"' '/^version = / {print $2; exit}' ../../pyproject.toml)"
export PINEFORGE_HOST_VERSION
cargo build --release --locked --lib
cargo build --release --locked --features host --bin pineforge-host

mkdir -p out
case "$(uname -s)" in
  Linux)
    cp target/release/lib_core.so out/_core.abi3.so
    cp target/release/pineforge-host out/
    ;;
  Darwin)
    cp target/release/lib_core.dylib out/_core.abi3.so
    cp target/release/pineforge-host out/
    # CI has no Mac as old as the wheel's name promises, so the files themselves are asked.
    for file in out/_core.abi3.so out/pineforge-host; do
      oldest="$(vtool -show-build "$file" | awk '$1 == "minos" || $1 == "version" {print $2; exit}')"
      echo "$file runs from macOS $oldest on"
      test "$oldest" = "$MACOSX_DEPLOYMENT_TARGET"
    done
    ;;
  *)
    cp target/release/_core.dll out/_core.pyd
    cp target/release/pineforge-host.exe out/
    # A Windows without the Visual C++ runtime has to start them; CI's own machine has it.
    if grep -l -i -a vcruntime out/_core.pyd out/pineforge-host.exe; then
      echo "these files need the Visual C++ runtime" >&2
      exit 1
    fi
    ;;
esac
ls -l out
