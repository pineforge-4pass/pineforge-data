#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# pineforge-feed ready to run, for people who have pineforge-live 2.0.2 and no compiler: curl, OpenSSL and
# zlib lie inside the program, so it needs nothing but the C and C++ libraries of the system.
#
# Usage: bash native/feed/archive.sh NEW_FOLDER [COMMIT]
#
# It builds for the machine that it runs on. Built on Ubuntu 22.04, the program runs on every Linux of the same
# processor with glibc 2.35 or newer. The build needs cmake, curl, g++, libssl-dev, ninja-build, perl, python3,
# xz-utils and zlib1g-dev. NEW_FOLDER has the archive and its SHA-256 afterwards. COMMIT is the one that the
# archive's page links to; if you don't name it, it is the one that this checkout stands at.
set -euo pipefail
export LC_ALL=C

folder=${1:?name a folder that is not there yet}
feed=$(cd "$(dirname "$0")" && pwd)
commit=${2:-$(git -C "$feed" rev-parse HEAD)}
mkdir "$folder"
cd "$folder"
platform="linux-$(uname -m)"
libraries="/usr/lib/$(uname -m)-linux-gnu"
name="pineforge-feed-for-live-2.0.2-$platform"

bash "$feed/tests/build_ci_curl.sh" "$PWD/curl" inside
cmake -S "$feed" -B build -G Ninja -DCMAKE_BUILD_TYPE=Release -DCURL_DIR="$PWD/curl/lib/cmake/CURL" \
  -DOPENSSL_USE_STATIC_LIBS=TRUE -DZLIB_LIBRARY="$libraries/libz.a"
cmake --build build -j4
ctest --test-dir build --output-on-failure

needed=$(readelf -d build/pineforge-feed | sed -n 's/.*(NEEDED).*\[\(.*\)\].*/\1/p' | grep -v '^ld-linux-' | sort | tr '\n' ' ')
if [ "$needed" != "libc.so.6 libgcc_s.so.1 libm.so.6 libstdc++.so.6 " ]; then
  echo "the program needs other libraries of the system: $needed" >&2
  exit 1
fi
glibc=$(objdump -T build/pineforge-feed | grep -o 'GLIBC_[0-9.]*' | sort -Vu | tail -n 1)
if [ "$(printf '%s\n' GLIBC_2.35 "$glibc" | sort -V | tail -n 1)" != GLIBC_2.35 ]; then
  echo "the program needs $glibc; build it on Ubuntu 22.04" >&2
  exit 1
fi

mkdir -p "$name/bin" "$name/licenses"
cp build/pineforge-feed "$name/bin/"
licence() { # <name in the archive> <its text>
  [ -s "$2" ] || { echo "no licence text: $2" >&2; exit 1; }
  cp "$2" "$name/licenses/$1.txt"
}
licence pineforge-feed-LICENSE "$feed/LICENSE"
licence pineforge-feed-NOTICE "$feed/NOTICE"
licence curl curl-source/curl-8.14.1/COPYING
licence openssl /usr/share/doc/libssl-dev/copyright
licence zlib /usr/share/doc/zlib1g-dev/copyright
licence civetweb build/_deps/civetweb-src/LICENSE.md
chmod 644 "$name"/licenses/*

cat > "$name/README.md" <<EOF
# A newer pineforge-feed for pineforge-live 2.0.2, $platform

OKX has moved its price stream from port 8443 to port 443 and shuts the old one on 11 January 2027. The
\`pineforge-feed\` that came with \`pineforge-live\` 2.0.2 gets no price there already today, and the run doesn't
stop: only its log repeats \`source_retiring_reconnect\`. This one asks at the new port, and its log says why it
connects anew and when a source gives no data. Binance and Bybit work with both.

**Read this page before you start a run again:**
https://github.com/pineforge-4pass/pineforge-data/releases/tag/feed-for-live-2.0.2

It says how to put this program in place of the old one, and when to begin anew and when to go on. If your strategy
sends real orders, that matters: a run that has waited without prices holds its position all that time, and what it
missed would send its orders now, at today's price.

It needs a Linux with glibc 2.35 or newer (Ubuntu 22.04, Debian 12 and later) and the certificates in
/etc/ssl/certs/ca-certificates.crt (package ca-certificates).

All options: https://github.com/pineforge-4pass/pineforge-data/blob/$commit/native/feed/README.md

\`licenses/\` holds the licences and notices of the program and of what is inside it: curl, OpenSSL, zlib and
CivetWeb.
EOF

tar --owner=0 --group=0 --sort=name -czf "$name.tar.gz" "$name"
sha256sum "$name.tar.gz" > "$name.tar.gz.sha256"
cat "$name.tar.gz.sha256"
