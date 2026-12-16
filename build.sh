#!/bin/bash
set -eu
cd "$(dirname "$0")"
bundle=".build/HPC Monitor.app"
mkdir -p "$bundle/Contents/"{MacOS,Resources}
cp Info.plist "$bundle/Contents/"
cp identity.py collect.py predict.py probe.py sources.py "$bundle/Contents/Resources/"
export MACOSX_DEPLOYMENT_TARGET=14.0
xcrun swiftc -target "$(uname -m)-apple-macosx14.0" -swift-version 5 -parse-as-library App.swift -o "$bundle/Contents/MacOS/HPCMonitor"
codesign --force --sign - "$bundle"
codesign --verify --strict "$bundle"
