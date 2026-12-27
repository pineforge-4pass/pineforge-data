#!/usr/bin/env bash
# Build only the selected parts, under the names pip will install.
set -euo pipefail
cd "$(dirname "$0")"
PATH="${CARGO_HOME:-$HOME/.cargo}/bin:$PATH"
features=()
host=no
fetch=no
while IFS= read -r part || [[ -n $part ]]; do
    case "${part%$'\r'}" in
        fetch) features+=(--features fetch); fetch=yes ;;
        check) features+=(--features check) ;;
        host) host=yes ;;
        *) echo "Unknown part in parts.txt: $part" >&2; exit 1 ;;
    esac
done < parts.txt
test -s parts.txt
cargo build --release --locked -p pineforge-data-core --lib --no-default-features "${features[@]}"
if [[ $fetch == yes ]]; then
    # Exercise locking, resume and publication on the filesystem of each builder.
    store_tests=(cargo test --release --locked -p pineforge-fetch-core --lib store::tests)
    "${store_tests[@]}"
    case "$(uname -s)" in
        Darwin|Linux) bash with_exfat.sh "${store_tests[@]}" ;;
    esac
fi
if [[ $host == yes ]]; then
    PINEFORGE_HOST_VERSION="$(awk -F '"' '/^version = / {print $2; exit}' ../../pyproject.toml)"
    export PINEFORGE_HOST_VERSION
    cargo build --release --locked -p pineforge-price-core --features host --bin pineforge-host
fi
mkdir -p out
# A reused build directory must not contribute a previous selection to the upload.
rm -f out/_core.abi3.so out/_core.pyd out/pineforge-host out/pineforge-host.exe
case "$(uname -s)" in
  Linux)
    cp target/release/lib_core.so out/_core.abi3.so
    if [[ $host == yes ]]; then cp target/release/pineforge-host out/; fi
    ;;
  Darwin)
    cp target/release/lib_core.dylib out/_core.abi3.so
    if [[ $host == yes ]]; then cp target/release/pineforge-host out/; fi
    # CI has no Mac as old as the wheel's name promises, so the files themselves are asked.
    for file in out/*; do
      oldest="$(vtool -show-build "$file" | awk '$1 == "minos" || $1 == "version" {print $2; exit}')"
      echo "$file runs from macOS $oldest on"
      test "$oldest" = "$MACOSX_DEPLOYMENT_TARGET"
    done
    ;;
  *)
    cp target/release/_core.dll out/_core.pyd
    if [[ $host == yes ]]; then cp target/release/pineforge-host.exe out/; fi
    # A Windows without the Visual C++ runtime has to start them; CI's own machine has it.
    if grep -l -i -a vcruntime out/*; then
      echo "these files need the Visual C++ runtime" >&2
      exit 1
    fi
    ;;
esac
ls -l out
