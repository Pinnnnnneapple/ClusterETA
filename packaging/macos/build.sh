#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
root=$PWD
umask 022
export COPYFILE_DISABLE=1

cache="$root/.build/macos-cache"
release="$root/.build/release"
mkdir -p "$cache" "$release"
scratch=$(mktemp -d "$root/.build/macos.XXXXXX")
trap 'rm -rf "$scratch"' EXIT

image="$scratch/image"
bundle="$image/ClusterETA.app"
python="$bundle/Contents/Resources/Python"
mkdir -p "$python"

tag=20261215
release_url="https://github.com/astral-sh/python-build-standalone/releases/download/$tag"
prefix="cpython-3.12.16%2B$tag"

checksum() {
    [[ -f "$2" ]] && printf '%s  %s\n' "$1" "$2" | shasum -a 256 -c --status
}

download() {
    local url=$1 sha=$2 name=$3 path="$cache/$3"
    if ! checksum "$sha" "$path"; then
        local partial="$scratch/$name"
        curl --fail --silent --show-error --location --retry 3 --proto '=https' \
            --output "$partial" "$url" || return 1
        if ! checksum "$sha" "$partial"; then
            echo "SHA-256 verification failed: $name" >&2
            return 1
        fi
        mv -f "$partial" "$path" || return 1
    fi
    printf '%s\n' "$path"
}

stage_python() {
    local architecture=$1 target=$2 runtime_sha=$3 full_sha=$4
    local runtime="$python/$architecture" archive full
    archive=$(download "$release_url/$prefix-$target-apple-darwin-install_only_stripped.tar.gz" \
        "$runtime_sha" "python-$architecture.tar.gz")
    # The install-only archive omits the licenses of libraries built into Python.
    full=$(download "$release_url/$prefix-$target-apple-darwin-pgo%2Blto-full.tar.zst" \
        "$full_sha" "licenses-$architecture.tar.zst")
    mkdir -p "$runtime"
    /usr/bin/tar -xf "$archive" --strip-components 1 -C "$runtime"
    /usr/bin/tar -xf "$full" --strip-components 1 -C "$runtime" python/licenses
    test -f "$runtime/licenses/LICENSE.cpython.txt"
    test -f "$runtime/licenses/LICENSE.openssl-3.txt"
    find "$runtime" -type f \( -name '*.so' -o -name '*.dylib' -o -name 'python3.12' \) \
        -exec /usr/bin/codesign --force --sign - --timestamp=none {} + 2> "$scratch/codesign.log" || {
        cat "$scratch/codesign.log" >&2
        return 1
    }
}

stage_python arm64 aarch64 \
    608715a9847420a9928bdf8d2fb8138b85fdd688880a5f957c25513160597255 \
    048c169011966390a1532ff083434b22a8e2fbbf8d70d8a315f4ed1b65152ba2
stage_python x86_64 x86_64 \
    c6383b7e07bfda82bde259e716b1a66b57e794601bc883c4a60a14d5685fa995 \
    beacaf10cf261413ce75dfd844c1af9569d76c3883b5393df549eb077dfb63e4

HPC_BUNDLE="$bundle" bash "$root/build.sh" --universal
ln -s /Applications "$image/Applications"
/usr/bin/hdiutil create -quiet -fs HFS+ -format UDZO -volname ClusterETA \
    -srcfolder "$image" "$scratch/ClusterETA-macOS.dmg"
mv -f "$scratch/ClusterETA-macOS.dmg" "$release/ClusterETA-macOS.dmg"
printf 'Built %s\n' "$release/ClusterETA-macOS.dmg"
