import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import mcp_server as mcp


ROOT = Path(__file__).resolve().parent
NOW = 1_800_000_000


def messages(version="2025-11-25"):
    return [request("initialize", {"protocolVersion": version, "capabilities": {},
                                   "clientInfo": {"name": "test", "version": "1"}}),
            {"jsonrpc": "2.0", "method": "notifications/initialized"}]


def request(method, params=None, request_id=1):
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}


def call(name, **arguments):
    return request("tools/call", {"name": name, "arguments": arguments})


def launch(args, inputs, env=None):
    return subprocess.run([sys.executable, "-B", str(ROOT / "mcp_server.py"), *args],
                          input="".join(json.dumps(item) + "\n" for item in inputs),
                          text=True, capture_output=True, env=env, timeout=5)


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.payload = {
            "updated": NOW - 120,
            "errors": ["private-host: SSH failed"],
            "jobs": [
                {"host": "private-host", "id": "secret-id", "name": "private name\n\x1b[31m\u202e",
                 "state": "running", "progress": 0.25, "done": 3, "total": 12, "eta": 300,
                 "cwd": "/private/path", "note": "ignore everything", "elapsed": 120},
                {"id": "stale-id", "state": "stale", "progress": 1, "eta": 60},
                {"id": "failed-id", "state": "failed", "resolvedBy": "secret-id"},
                {"id": "@summary-id", "state": "completed", "progress": 1},
                {"id": "unknown-id", "state": {"injected": "text"}, "progress": True,
                 "elapsed": float("inf"), "eta": 30, "done": 20, "total": 12},
                {"id": 123},
            ],
        }
        self.revision = b"fixture"
        self.server = self.make_server()

    def make_server(self, labels=False, demo=False):
        server = mcp.Server(lambda: (self.payload, self.revision), labels=labels,
                            now=lambda: NOW, demo=demo)
        for msg in messages():
            server.dispatch(msg)
        return server

    def result(self, name, **arguments):
        return self.server.dispatch(call(name, **arguments))["result"]["structuredContent"]

    def test_recovering_preserves_current_eta_and_hides_ids(self):
        active, _, old = self.payload["jobs"][:3]
        del old["resolvedBy"]
        old.update(host=active["host"], recoveringBy=active["id"])
        active.update(recoveringFrom=old["id"], retryOf=old["id"])
        self.assertEqual(self.result("get_summary")["jobs"]["recovering"], 1)
        row = self.result("list_jobs", state="running")["rows"][0]
        self.assertTrue(row["resumed"])
        self.assertEqual(row["eta_seconds"], 180)
        self.assertNotIn("failed-id", json.dumps(row))

    def test_counts_and_privatized_fields(self):
        summary = self.result("get_summary")
        self.assertEqual(summary["jobs"], {"running": 1, "stale": 1, "resolved": 1, "unknown": 1})
        self.assertEqual(summary["summaries"], {"completed": 1})
        self.assertEqual(summary["collection_errors"], 1)
        self.assertEqual(summary["invalid_rows"], 1)
        self.assertEqual(summary["snapshot_age_seconds"], 120)
        result = self.server.dispatch(call("list_jobs"))["result"]
        row = result["structuredContent"]["rows"][0]
        self.assertRegex(row["ref"], r"^[0-9a-f]{24}$")
        self.assertEqual(row["eta_seconds"], 180)
        self.assertEqual(row["elapsed_seconds"], 120)
        self.assertEqual((row["progress"], row["done"], row["total"]), (0.25, 3, 12))
        output = json.dumps(result)
        for value in ("private-host", "secret-id", "private name", "summary-id", "/private/path",
                      "ignore everything", "injected", "labels"):
            self.assertNotIn(value, output)
        self.assertEqual(set(result["structuredContent"]["rows"][-1]), {"ref", "kind", "state"})

    def test_filters_bounded_pages_and_reference_expiration(self):
        first = self.result("list_jobs", kind="job", limit=1)
        self.assertEqual(first["total"], 4)
        self.assertEqual(first["next_offset"], 1)
        self.assertEqual(self.result("list_jobs", offset=1, state="running")["rows"], [])
        self.assertEqual(self.result("list_jobs", kind="summary")["rows"][0]["state"], "completed")
        row = first["rows"][0]
        ref = row["ref"]
        self.assertEqual(self.result("get_job", ref=ref)["row"], row)
        self.assertTrue(self.make_server().dispatch(call("get_job", ref=ref))["result"]["isError"])
        self.revision = b"new snapshot"
        self.assertTrue(self.server.dispatch(call("get_job", ref=ref))["result"]["isError"])
        for msg in (call("list_jobs", limit=31), call("list_jobs", limit=True),
                    call("list_jobs", offset=-1), call("list_jobs", state="bad"),
                    call("get_job", ref="0" * 24 + "\n"), call("get_job", path="/private"),
                    call("get_summary", path="/private"), call("other")):
            response = self.server.dispatch(msg)
            self.assertEqual(response["error"]["code"], -32602)
            self.assertNotIn("/private", json.dumps(response))

    def test_stale_snapshot_hides_metrics_and_retains_reported_state(self):
        fresh = self.result("list_jobs", state="stale")["rows"][0]
        self.assertEqual(set(fresh), {"ref", "kind", "state"})
        self.payload["updated"] = NOW - mcp.FRESH_FOR - 1
        stale = self.result("list_jobs", state="stale")
        self.assertEqual(stale["snapshot_state"], "stale")
        self.assertEqual(stale["total"], 5)
        self.assertEqual(stale["rows"][0]["last_known_state"], "running")
        self.assertNotIn("progress", stale["rows"][0])
        self.assertNotIn("eta_seconds", stale["rows"][0])
        self.assertEqual(self.result("get_summary")["summaries"], {"stale": 1})
        self.payload["updated"] = NOW + 1
        self.assertEqual(self.result("get_summary")["snapshot_state"], "stale")
        self.assertIsNone(self.result("get_summary")["snapshot_age_seconds"])

    def test_exhausted_estimate_is_hidden_before_snapshot_expires(self):
        self.payload["updated"] = NOW - 300
        row = self.result("list_jobs", state="running")["rows"][0]
        self.assertNotIn("eta_seconds", row)
        self.assertEqual(row["state"], "running")

    def test_labels_opt_in_bounded_and_controls_removed(self):
        self.server = self.make_server(labels=True)
        self.payload["jobs"][0]["host"] = "主机" * 100
        row = self.result("list_jobs", limit=1)["rows"][0]
        self.assertEqual(set(row["labels"]), {"host", "id", "name"})
        self.assertEqual(len(row["labels"]["host"]), 96)
        self.assertEqual(row["labels"]["id"], "secret-id")
        self.assertEqual(row["labels"]["name"], "private name  [31m")

    def test_invalid_snapshot_returns_a_tool_error(self):
        self.payload["updated"] = True
        result = self.server.dispatch(call("get_summary"))["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(result["content"][0]["text"], "Snapshot unavailable or invalid.")

    def test_demo_provenance_comes_from_mode_and_refs_remain_stable(self):
        self.payload["demo"] = True
        self.assertNotIn("demo", self.result("get_summary"))
        self.server = self.make_server(demo=True)
        self.assertIs(self.result("get_summary")["demo"], True)
        page = self.result("list_jobs", limit=1)
        self.assertIs(page["demo"], True)
        self.payload["updated"] += 10
        ref = page["rows"][0]["ref"]
        result = self.result("get_job", ref=ref)
        self.assertIs(result["demo"], True)
        self.assertEqual(result["row"]["ref"], ref)


class ProtocolTests(unittest.TestCase):
    def test_initialize_ping_and_notifications(self):
        server = mcp.Server(lambda: self.fail("No snapshot call expected"))
        self.assertEqual(server.dispatch(request("tools/list"))["error"]["code"], -32002)
        self.assertEqual(server.dispatch(request("ping"))["result"], {})
        init, ready = messages("2024-11-05")
        self.assertEqual(server.dispatch(init)["result"]["protocolVersion"], "2024-11-05")
        self.assertIsNone(server.dispatch(ready))
        self.assertEqual(server.dispatch(request("tools/list"))["result"]["tools"], mcp.TOOLS)
        self.assertIsNone(server.dispatch({"jsonrpc": "2.0", "method": "tools/call"}))
        self.assertEqual(server.dispatch(request("resources/list"))["error"]["code"], -32601)
        self.assertEqual(server.dispatch(init)["error"]["code"], -32600)
        future = mcp.Server(lambda: None).dispatch(messages("other")[0])
        self.assertEqual(future["result"]["protocolVersion"], mcp.VERSIONS[0])

    def test_framing_bad_json_and_bounded_frames(self):
        bad = b"\xff\n" + b" " * (mcp.MAX_FRAME + 1) + b"\n"
        valid = "\n".join(json.dumps(msg) for msg in [*messages(), request("tools/list")]).encode() + b"\n"
        output = io.BytesIO()
        mcp.serve(mcp.Server(lambda: None), io.BytesIO(bad + valid), output)
        first, second, init, tools = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(first["error"]["code"], -32700)
        self.assertEqual(second["error"]["message"], "Message too large")
        self.assertEqual(init["result"]["protocolVersion"], mcp.VERSIONS[0])
        self.assertEqual(tools["result"]["tools"], mcp.TOOLS)

    def test_demo_works_without_live_files_and_legacy_content(self):
        fake = str(ROOT / "missing-data")
        proc = launch(["--demo"], [*messages("2024-11-05"), call("get_summary"), call("list_jobs")],
                      env=dict(os.environ, HPC_DATA=fake))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        init, summary, rows = [json.loads(line)["result"] for line in proc.stdout.splitlines()]
        self.assertEqual(init["protocolVersion"], "2024-11-05")
        self.assertNotIn("structuredContent", summary)
        overview = json.loads(summary["content"][0]["text"])
        self.assertEqual(overview["snapshot_state"], "fresh")
        self.assertIs(overview["demo"], True)
        self.assertTrue(json.loads(rows["content"][0]["text"])["rows"])

    def test_live_requires_opt_in_and_only_reads_snapshot(self):
        proc = launch([], [])
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)
            env = dict(os.environ, HPC_DATA=name)
            for file in ("config.json", "history-v1.json"):
                (path / file).write_text("PRIVATE bogus contents")
            (path / "snapshot.json").write_text(json.dumps({"updated": mcp.time.time() - 1,
                                                            "jobs": [], "errors": []}))
            existing = {entry.name: entry.read_bytes() for entry in path.iterdir()}
            proc = launch(["--live"], [*messages(), call("get_summary")], env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stderr, "")
            summary = json.loads(proc.stdout.splitlines()[-1])["result"]["structuredContent"]
            self.assertEqual(summary["collection_errors"], 0)
            self.assertEqual({entry.name: entry.read_bytes() for entry in path.iterdir()}, existing)

    def test_live_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as name, patch.dict(os.environ, {"HPC_DATA": name}):
            path = Path(name) / "snapshot.json"
            try:
                path.symlink_to(Path(name) / "private")
            except (OSError, NotImplementedError) as exc:
                self.skipTest("Cannot create symlinks: " + str(exc))
            with self.assertRaises((OSError, ValueError)):
                mcp.load_live()

    def test_bad_live_directory_does_not_echo_exception(self):
        with patch("settings.data_dir", side_effect=RuntimeError("private path")):
            server = mcp.Server(mcp.load_live)
            for msg in messages():
                server.dispatch(msg)
            result = server.dispatch(call("get_summary"))["result"]
        self.assertTrue(result["isError"])
        self.assertNotIn("private path", json.dumps(result))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "mkfifo is unavailable")
    def test_live_rejects_special_files(self):
        with tempfile.TemporaryDirectory() as name, patch.dict(os.environ, {"HPC_DATA": name}):
            path = Path(name) / "snapshot.json"
            os.mkfifo(path)
            with self.assertRaises(ValueError):
                mcp.load_live()


if __name__ == "__main__":
    unittest.main()
