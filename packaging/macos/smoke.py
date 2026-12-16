"""Exercise the mounted app helpers with synthetic data and no cluster access."""

import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys


def check_links_and_libraries(app):
    for path in app.rglob("*"):
        if path.is_symlink():
            assert not path.readlink().is_absolute(), path
            assert path.resolve(strict=True).is_relative_to(app), path
            continue
        if not (path.suffix in (".so", ".dylib") or path.name in ("ClusterETA", "python3.12")):
            continue
        if not path.is_file():
            continue
        info = subprocess.check_output(["/usr/bin/otool", "-arch", "all", "-l", path], text=True)
        for version in re.findall(r"^\s+minos (\d+(?:\.\d+)*)$", info, re.MULTILINE):
            assert tuple(map(int, (version + ".0.0").split(".")[:3])) <= (14, 0, 0), (path, version)
        for linked in re.findall(r"^\s+(?:name|path) (.+?) \(offset \d+\)$", info, re.MULTILINE):
            if linked.startswith("/"):
                assert linked.startswith(("/System/Library/", "/usr/lib/")), (path, linked)


def helper(resources, script, *args, stdin=""):
    result = subprocess.run([sys.executable, "-E", "-S", "-B", resources / script, *args],
                            input=stdin, text=True, capture_output=True, timeout=20, check=True)
    return result.stdout


def check_helpers(resources):
    home = Path.home()
    (home / ".ssh").mkdir()
    (home / ".ssh" / "config").write_text("Host packaging-sample\n", encoding="utf-8")
    setup = json.loads(helper(resources, "setup_host.py", stdin='{"action":"list"}'))
    assert setup == {"status": "ok", "hosts": [], "aliases": ["packaging-sample"]}, setup

    data = Path(os.environ["HPC_DATA"])
    data.mkdir()
    start = "2024-01-01T00:00:00Z"
    record = {"started_utc": start, "host": "packaging-sample", "pid": 1}
    config = {"hosts": [], "backgroundTasks": [
        {"id": "sample", "name": "Sample", "file": "receipt.json", "expected": record,
         "script": "unused.py", "args": [], "total": 2},
    ]}
    receipt = dict(record, updated_utc=start, status="completed", done=2, total=2)
    (data / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (data / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    snapshot = json.loads(helper(resources, "collect.py"))
    assert snapshot == json.loads((data / "snapshot.json").read_text(encoding="utf-8")), snapshot
    assert snapshot["errors"] == [], snapshot
    job, = snapshot["jobs"]
    assert (job["id"], job["state"], job["progress"]) == ("bg-sample", "completed", 1), job

    requests = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "get_summary"}},
    ]
    messages = "".join(json.dumps(dict(request, jsonrpc="2.0")) + "\n" for request in requests)
    for mode in ("--demo", "--live"):
        replies = [json.loads(line) for line in helper(resources, "mcp_server.py", mode, stdin=messages).splitlines()]
        assert [reply["id"] for reply in replies] == [1, 2, 3], replies
        assert replies[0]["result"]["serverInfo"]["name"] == "clustereta", replies[0]
        assert {tool["name"] for tool in replies[1]["result"]["tools"]} >= {"get_summary", "list_jobs"}
        summary = replies[2]["result"]["structuredContent"]
        assert summary["collection_errors"] == 0, summary
        assert summary["jobs"].get("completed", 0) >= 1, summary


if __name__ == "__main__":
    app = Path(sys.argv[1]).resolve()
    architecture = sys.argv[2]
    runtime = Path(sys.argv[3]).resolve()
    assert platform.machine() == architecture
    assert Path(sys.base_prefix).resolve() == runtime, sys.base_prefix
    assert sys.version_info[:3] == (3, 12, 16), sys.version
    check_links_and_libraries(app)
    check_helpers(app / "Contents" / "Resources")
    print(f"{architecture} bundled Python {platform.python_version()}: setup, collector and MCP passed")
