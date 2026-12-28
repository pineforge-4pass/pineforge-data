#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail
prefix="${1:?provide an installation prefix}"
# "inside" as the second word builds the library alone, to be linked into the program (see ../archive.sh).
kind=(-DBUILD_SHARED_LIBS=ON)
if [ "${2:-}" = inside ]; then
  kind=(-DBUILD_SHARED_LIBS=OFF -DBUILD_STATIC_LIBS=ON -DBUILD_CURL_EXE=OFF -DHTTP_ONLY=ON -DUSE_LIBIDN2=OFF)
fi
source_dir="${prefix}-source"
mkdir -p "$source_dir"
archive="$source_dir/curl-8.14.1.tar.xz"
curl --fail --location --retry 3 https://curl.se/download/curl-8.14.1.tar.xz -o "$archive"
printf '%s  %s\n' f4619a1e2474c4bbfedc88a7c2191209c8334b48fa1f4e53fd584cc12e9120dd "$archive" | shasum -a 256 --check
tar -xJf "$archive" -C "$source_dir"
# No manuals: curl names them by replacing ".3" in the whole path, which breaks the build in a folder like pineforge-data-1.2.3.
cmake -S "$source_dir/curl-8.14.1" -B "$source_dir/build" -G Ninja \
  -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$prefix" -DCURL_DISABLE_WEBSOCKETS=OFF \
  -DBUILD_LIBCURL_DOCS=OFF -DBUILD_MISC_DOCS=OFF -DENABLE_CURL_MANUAL=OFF \
  -DCURL_USE_OPENSSL=ON "${kind[@]}" -DBUILD_TESTING=OFF \
  -DCURL_USE_LIBPSL=OFF -DCURL_USE_LIBSSH2=OFF -DCURL_USE_LIBSSH=OFF \
  -DCURL_BROTLI=OFF -DCURL_ZSTD=OFF
cmake --build "$source_dir/build" -j4
cmake --install "$source_dir/build"
if [ -x "$prefix/bin/curl" ]; then
  LD_LIBRARY_PATH="$prefix/lib:${LD_LIBRARY_PATH:-}" \
    DYLD_LIBRARY_PATH="$prefix/lib:${DYLD_LIBRARY_PATH:-}" "$prefix/bin/curl" --version
fi
