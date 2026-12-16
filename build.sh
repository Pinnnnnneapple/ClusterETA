#!/bin/bash
set -eu
cd "$(dirname "$0")"
bundle="${HPC_BUNDLE:-.build/ClusterETA.app}"
mkdir -p "$bundle/Contents/"{MacOS,Resources}
cp Info.plist "$bundle/Contents/"
cp setup_host.py mcp_server.py demo.py settings.py identity.py collect.py predict.py probe.py sources.py "$bundle/Contents/Resources/"
/usr/bin/python3 -B demo.py > "$bundle/Contents/Resources/demo.json"
export MACOSX_DEPLOYMENT_TARGET=14.0
xcrun swiftc -target "$(uname -m)-apple-macosx14.0" -swift-version 5 -parse-as-library App.swift Setup.swift -o "$bundle/Contents/MacOS/ClusterETA"
codesign --force --sign - "$bundle"
codesign --verify --strict "$bundle"
