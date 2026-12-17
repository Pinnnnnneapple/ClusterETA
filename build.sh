#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
umask 022
bundle="${HPC_BUNDLE:-.build/ClusterETA.app}"
case "${1:-}" in
    ''|--universal) ;;
    *) echo "Usage: $0 [--universal]" >&2; exit 2 ;;
esac
mkdir -p "$bundle/Contents/"{MacOS,Resources}
install -m 644 Info.plist "$bundle/Contents/"
install -m 644 assets/ClusterETA.icns "$bundle/Contents/Resources/"
install -m 644 setup_host.py mcp_server.py demo.py settings.py identity.py collect.py predict.py probe.py sources.py alerts.py LICENSE "$bundle/Contents/Resources/"
/usr/bin/python3 -E -S -B demo.py </dev/null > "$bundle/Contents/Resources/demo.json"
export MACOSX_DEPLOYMENT_TARGET=14.0
executable="$bundle/Contents/MacOS/ClusterETA"
if [[ "${1:-}" == --universal ]]; then
    scratch=$(mktemp -d "$bundle/../swift.XXXXXX")
    trap 'rm -rf "$scratch"' EXIT
    for architecture in arm64 x86_64; do
        xcrun swiftc -target "$architecture-apple-macosx14.0" -swift-version 5 -parse-as-library \
            -D CLUSTERETA_BUNDLED_PYTHON App.swift Setup.swift -o "$scratch/$architecture"
    done
    xcrun lipo -create "$scratch/arm64" "$scratch/x86_64" -output "$executable"
else
    xcrun swiftc -target "$(uname -m)-apple-macosx14.0" -swift-version 5 -parse-as-library \
        App.swift Setup.swift -o "$executable"
fi
codesign --force --sign - --timestamp=none "$bundle"
codesign --verify --deep --strict "$bundle"
