#!/bin/bash
# Opt-in AppKit regression checks. Run in a signed-in macOS desktop session.
set -euo pipefail
cd "$(dirname "$0")/../../.."
mkdir -p .build
check_dir=$(mktemp -d .build/mac-regression.XXXXXX)
trap 'rm -rf "$check_dir"' EXIT
bundle="$check_dir/Checks.app"
mkdir -p "$bundle/Contents/"{MacOS,Resources}
cp Info.plist "$bundle/Contents/Info.plist"
/usr/libexec/PlistBuddy -c 'Set CFBundleIdentifier io.github.hpcmonitor.regression' "$bundle/Contents/Info.plist"
cp alerts.py "$bundle/Contents/Resources/"
/usr/bin/python3 -E -S -B - "$check_dir/fixture.json" <<'PY'
import json
import sys
import time

now = int(time.time())
group = {
    "host": "test", "id": "@campaign", "name": "campaign", "role": "group", "state": "running",
    "attempt": "test-run", "generation": 1, "generations": 10, "generationSize": 30, "generationDone": 1,
    "accepted": 0, "done": 1, "total": 300, "progress": 0.02, "eta": 86400,
    "etaSource": "combined", "eta_spread": [200, 1000],
}
failed = {
    "host": "test", "id": "11_01", "name": "member", "role": "worker", "parentId": "@campaign",
    "state": "failed", "submitted": now - 1250, "start_hint": str(int(now - 1200)), "finished": now - 25,
}
verified = dict(failed, id="12", name="automatically verified", resolvedBy="15")
verified.pop("role")
verified.pop("parentId")
jobs = [group, failed, dict(failed, id="11_02"), verified]
jobs.extend(dict(group, id=f"@group-{i}", name=f"Group {i}") for i in range(60))
with open(sys.argv[1], "w", encoding="utf-8") as fixture:
    json.dump(dict(updated=now, jobs=jobs, errors=[]), fixture)
PY
sed '/^@main$/,$d' App.swift > "$check_dir/AppChecks.swift"
cat packaging/macos/tests/Regression.swift >> "$check_dir/AppChecks.swift"
xcrun swiftc -target "$(uname -m)-apple-macosx14.0" -swift-version 5 -parse-as-library \
    "$check_dir/AppChecks.swift" Setup.swift -o "$bundle/Contents/MacOS/ClusterETA"
HPC_FIXTURE="$(pwd)/$check_dir/fixture.json" "$bundle/Contents/MacOS/ClusterETA"
