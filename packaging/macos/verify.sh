#!/bin/bash
set -euo pipefail
if [[ $# != 1 ]]; then
    echo "Usage: $0 path/to/ClusterETA-macOS.dmg" >&2
    exit 2
fi
dmg=$1
[[ "$dmg" == /* ]] || dmg="$PWD/$dmg"
cd "$(dirname "$0")/../.."
root=$PWD
mkdir -p .build
scratch=$(mktemp -d "$root/.build/verify-macos.XXXXXX")
mountpoint="$scratch/Mounted Image"
attached=false
cleanup() {
    if $attached && ! /usr/bin/hdiutil detach -quiet "$mountpoint"; then
        printf 'Could not detach %s\n' "$mountpoint" >&2
        return 1
    fi
    rm -rf "$scratch"
}
trap cleanup EXIT

mkdir "$mountpoint"
/usr/bin/hdiutil verify -quiet "$dmg"
/usr/bin/hdiutil attach -quiet -readonly -nobrowse -mountpoint "$mountpoint" "$dmg"
attached=true
app="$mountpoint/ClusterETA.app"
resources="$app/Contents/Resources"
main="$app/Contents/MacOS/ClusterETA"
plist="$app/Contents/Info.plist"

[[ $(readlink "$mountpoint/Applications") == /Applications ]]
expected_version=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$root/Info.plist")
actual_version=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$plist")
[[ "$actual_version" == "$expected_version" ]]
[[ $(/usr/libexec/PlistBuddy -c 'Print :LSMinimumSystemVersion' "$plist") == 14.0 ]]
/usr/bin/codesign --verify --deep --strict "$app"
/usr/bin/codesign -dv "$app" 2>&1 | /usr/bin/grep -x 'Signature=adhoc' >/dev/null
xcrun lipo "$main" -verify_arch arm64 x86_64

native=$(uname -m)
for architecture in arm64 x86_64; do
    runtime="$resources/Python/$architecture"
    python="$runtime/bin/python3"
    xcrun lipo "$python" -verify_arch "$architecture"
    test -s "$runtime/licenses/LICENSE.cpython.txt"
    test -s "$runtime/licenses/LICENSE.openssl-3.txt"
    find "$runtime" -type f \( -name '*.so' -o -name '*.dylib' -o -name 'python3.12' \) \
        -exec /usr/bin/codesign --verify --strict {} +

    if [[ "$architecture" == "$native" ]] || /usr/bin/arch -"$architecture" /usr/bin/true 2>/dev/null; then
        home="$scratch/home-$architecture"
        mkdir -p "$home/tmp"
        /usr/bin/env -i HOME="$home" HPC_DATA="$home/data" TMPDIR="$home/tmp" PATH=/usr/bin:/bin \
            PYTHONHOME="$home/missing" PYTHONPATH="$home/missing" LC_ALL=en_US.UTF-8 \
            /usr/bin/arch -"$architecture" "$python" -E -S -B "$root/packaging/macos/smoke.py" \
            "$app" "$architecture" "$runtime" </dev/null
    else
        printf '%s signature, architecture and licenses verified. Execution unavailable on this host.\n' "$architecture"
    fi
done
printf 'Verified %s\n' "$dmg"
