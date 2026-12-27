#!/usr/bin/env bash
# Exercise the same command on a disk without hard links or exclusive rename.
set -euo pipefail
if [[ $# == 0 ]]; then
    echo "Usage: bash with_exfat.sh command [arg ...]" >&2
    exit 2
fi

skip() {
    echo "Skipping exFAT test: $1"
    exit 0
}
system=$(uname -s)
case "$system" in
    Darwin) ;;
    Linux)
        [[ -c /dev/fuse && -r /dev/fuse && -w /dev/fuse ]] || skip "no usable /dev/fuse"
        for tool in mkfs.exfat mount.exfat-fuse findmnt; do
            command -v "$tool" >/dev/null || skip "$tool unavailable"
        done
        unmount=$(command -v fusermount3 || command -v fusermount) || skip "no fusermount"
        ;;
    *) skip "unsupported platform $system" ;;
esac

# Resolve macOS's /var symlink before comparing with the reported mount point.
base=$(cd "${TMPDIR:-/tmp}" && pwd -P)
work=$(mktemp -d "$base/pf-exfat.XXXXXXXX")
image=$work/store.dmg
volume=$work/volume
mounted=no
cleanup() {
    if [[ $mounted == yes ]]; then
        if [[ $system == Darwin ]]; then
            hdiutil detach "$volume"
        else
            "$unmount" -u "$volume"
        fi
    fi
    # Never recurse into a mount point, even if detach failed.
    if [[ -d $volume ]]; then rmdir "$volume"; fi
    rm -f "$image" "$work/info.plist"
    rmdir "$work"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
mkdir "$volume"
if [[ $system == Darwin ]]; then
    hdiutil create -size 64m -fs ExFAT -layout NONE -volname PFTEST "$image"
    hdiutil attach -nobrowse -mountpoint "$volume" "$image"
    mounted=yes
    diskutil info -plist "$volume" > "$work/info.plist"
    [[ $(plutil -extract MountPoint raw -o - "$work/info.plist") == "$volume" ]]
    [[ $(plutil -extract FilesystemType raw -o - "$work/info.plist") == exfat ]]
else
    truncate -s 64M "$image"
    mkfs.exfat "$image"
    mount.exfat-fuse "$image" "$volume" || skip "unprivileged exFAT mount unavailable"
    mounted=yes
    [[ $(findmnt -n -o FSTYPE --mountpoint "$volume") == fuse* ]]
fi
echo "Running on exFAT: $volume"
TMPDIR="$volume" "$@"
