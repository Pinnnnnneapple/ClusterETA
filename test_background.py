import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import sources


def instant(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


@unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "requires receipt ownership checks")
class BackgroundTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.file = root / "status.json"
        self.exit_file = root / "collector.exit"
        self.manifest = root / "manifest.json"
        self.now = datetime(2030, 10, 1, 12, tzinfo=timezone.utc).timestamp()
        self.started = self.now - 6000
        self.record = {
            "host": socket.gethostname(), "pid": 142, "started_utc": instant(self.started),
            "updated_utc": instant(self.now - 1), "status": "running", "phase": "verify",
            "month": "203010", "done": 452, "total": 936,
        }
        self.spec = {
            "id": "sample-oct", "name": "10 月采集", "file": str(self.file),
            "expected": {"started_utc": self.record["started_utc"], "month": "203010"},
            "script": "stage/sample_stage.py", "args": ["--month", "203010"], "total": 936, "unit": "小时",
        }

    def write_status(self, **updates):
        self.file.write_text(json.dumps(dict(self.record, **updates)), encoding="utf-8")
        os.utime(self.file, (self.now - 1, self.now - 1))

    def write_exit(self, text, mtime=None):
        self.exit_file.write_text(text, encoding="utf-8")
        stamp = self.now - 1 if mtime is None else mtime
        os.utime(self.exit_file, (stamp, stamp))

    def row(self, live=True):
        clock = patch.object(sources.time, "time", return_value=self.now)
        worker = patch.object(sources, "_background_live", return_value=live)
        with clock, worker:
            row, = sources.background_rows({"backgroundTasks": [self.spec]})
        return row

    def test_active_stalled_and_unverified_have_distinct_states(self):
        self.write_status()
        row = self.row()
        self.assertEqual((row["id"], row["state"], row["done"], row["total"], row["unit"]),
                         ("bg-sample-oct", "running", 452, 936, "小时"))
        self.assertEqual(row["stamp"], self.now - 1)
        self.write_status(updated_utc=instant(self.now - 901))
        self.assertEqual(self.row()["state"], "stalled")
        for verified in (False, None):
            self.assertEqual(self.row(verified)["state"], "unknown")

    def test_host_attempt_and_counts_must_match(self):
        for data in ({"host": "other-node"}, {"started_utc": instant(self.started - 1)},
                     {"month": 203010}, {"pid": True}, {"total": 937}, {"done": True},
                     {"updated_utc": instant(self.now + 60)}, {"done": float("nan")}):
            with self.subTest(data=data):
                self.write_status(**data)
                row = self.row()
                self.assertEqual(row["state"], "unknown")
                self.assertNotIn("done", row)
        self.write_status()
        original = self.row()["attempt"]
        self.write_status(pid=143)
        self.assertNotEqual(self.row()["attempt"], original)

    def test_bound_cross_host_receipt_is_usable_only_for_terminal_state(self):
        self.spec["expected"]["host"] = "worker-node"
        self.write_status(host="worker-node")
        self.assertEqual(self.row()["state"], "unknown")
        self.assertEqual(self.row()["done"], 452)
        self.write_status(host="worker-node", status="failed")
        self.assertEqual(self.row()["state"], "failed")

    def test_complete_requires_success_and_matching_manifest(self):
        self.spec["manifest"] = str(self.manifest)
        body = b'{"hours":[1,2]}'
        digest = hashlib.sha256(body).hexdigest()
        self.manifest.write_bytes(body)
        self.write_status(status="running", phase="ready", done=936, manifest_sha256=digest)
        self.assertEqual(self.row()["state"], "running")
        for phase, done, sha in (("verify", 936, digest), ("ready", 935, digest),
                                 ("ready", 936, "0" * 64)):
            self.write_status(status="complete", phase=phase, done=done, manifest_sha256=sha)
            self.assertEqual(self.row(False)["state"], "unknown")
        self.write_status(status="complete", phase="ready", done=936, manifest_sha256=digest)
        self.assertEqual(self.row(False)["state"], "completed")
        self.manifest.write_bytes(b"changed")
        self.assertEqual(self.row(False)["state"], "unknown")

    def test_full_counter_and_failure_remain_failed(self):
        self.spec["exitFile"] = str(self.exit_file)
        self.write_exit("1\n")
        self.write_status(status="failed", phase="failed", done=936,
                          error="TimeoutExpired: Command '['bjobs', '-w']' timed out after 7 seconds")
        row = self.row(False)
        self.assertEqual(row["state"], "failed")
        self.assertEqual((row["done"], row["total"]), (936, 936))
        self.assertIn("队列查询超时", row["note"])
        self.assertNotIn("bjobs", json.dumps(row))
        self.assertNotIn("eta", row)

    def test_current_exit_failure_overrides_success_and_old_exit_is_ignored(self):
        self.spec["exitFile"] = str(self.exit_file)
        self.write_status(status="complete", done=936)
        self.write_exit("1\n", self.started - 1)
        self.assertEqual(self.row(False)["state"], "completed")
        self.write_exit("1\n")
        self.assertEqual(self.row(False)["state"], "failed")
        identity = {key: self.record[key] for key in ("host", "pid", "started_utc")}
        self.write_exit(json.dumps(dict(identity, exit_code=1, pid=4)))
        self.assertEqual(self.row(False)["state"], "completed")
        self.write_exit(json.dumps(dict(identity, exit_code=1)))
        self.assertEqual(self.row(False)["state"], "failed")

    def test_unknown_denominator_can_run_but_requires_additional_success_evidence(self):
        self.spec.pop("total")
        self.record.pop("total")
        self.record.pop("done")
        self.write_status()
        row = self.row()
        self.assertEqual(row["state"], "running")
        self.assertNotIn("total", row)
        self.write_status(status="complete")
        self.assertEqual(self.row(False)["state"], "unknown")
        self.spec["exitFile"] = str(self.exit_file)
        self.write_exit("0\n")
        self.assertEqual(self.row(False)["state"], "completed")
        self.write_status()
        self.assertEqual(self.row(False)["state"], "unknown")

    def test_bad_receipts_are_isolated_and_do_not_echo_data(self):
        self.write_status()
        unsafe = self.file.with_name("unsafe")
        unsafe.symlink_to(self.file)
        huge = self.file.with_name("huge")
        huge.write_bytes(b"x" * (1024 * 1024 + 1))
        malformed = self.file.with_name("malformed")
        malformed.write_text("secret path or command", encoding="ascii")
        fifo = self.file.with_name("fifo")
        os.mkfifo(fifo)
        specs = [dict(self.spec, file=str(path), id=path.name) for path in (unsafe, huge, malformed, fifo)]
        clock = patch.object(sources.time, "time", return_value=self.now)
        worker = patch.object(sources, "_background_live", return_value=True)
        with clock, worker:
            rows = sources.background_rows({"backgroundTasks": specs + [self.spec]})
        self.assertEqual([row["state"] for row in rows], ["unknown"] * 4 + ["running"])
        self.assertNotIn("secret", json.dumps(rows))

    @unittest.skipUnless(sys.platform in ("linux", "darwin"), "requires a process identity reader")
    def test_real_worker_and_exact_arguments(self):
        worker = self.file.parent / "worker.py"
        worker.write_text('import sys\nprint("ready", flush=True)\nsys.stdin.readline()\n', encoding="utf-8")
        spec = dict(self.spec, script="worker.py")
        with subprocess.Popen([sys.executable, "-B", str(worker), "--month", "203010", "--resume"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            try:
                self.assertEqual(proc.stdout.readline(), b"ready\n")
                # Model a whole-second receipt written after the worker's first full
                # clock tick, without waiting for either the clock tick or second boundary.
                stamp = int(time.time()) + 1
                start = instant(stamp)
                self.record.update(pid=proc.pid, started_utc=start, updated_utc=start)
                spec["expected"] = dict(spec["expected"], started_utc=start)
                self.file.write_text(json.dumps(self.record), encoding="utf-8")
                os.utime(self.file, (stamp + 0.5, stamp + 0.5))
                row, = sources.background_rows({"backgroundTasks": [spec]})
                self.assertEqual(row["state"], "running")
                for mismatch in (["--month", "2030100"], ["--month", "--resume"]):
                    wrong, = sources.background_rows({"backgroundTasks": [dict(spec, args=mismatch)]})
                    self.assertEqual(wrong["state"], "unknown")
                self.assertIs(sources._background_live(proc.pid, stamp - 100, spec), False)
            finally:
                proc.stdin.close()
                proc.wait(timeout=5)

    def test_linux_worker_birth_in_the_receipt_tick_is_unverified(self):
        proc_root = self.file.parent / "proc"
        proc = proc_root / str(self.record["pid"])
        proc.mkdir(parents=True)
        (proc / "stat").write_bytes(b"142 (sample worker) S " + b"0 " * 18 + b"1200\n")
        (proc / "cmdline").write_bytes(b"\0".join((
            b"python3", b"stage/sample_stage.py", b"--month", b"203010", b"",
        )))
        stamp = self.now - 1
        self.spec["expected"]["started_utc"] = instant(stamp)
        self.write_status(started_utc=instant(stamp), updated_utc=instant(stamp))

        # At 100 ticks per second, tick 1200 starts at stamp and ends 0.01 s later.
        with patch.object(sources.sys, "platform", "linux"), patch.object(
                sources, "Path", side_effect=lambda value: proc_root if value == "/proc" else Path(value)), patch.object(
                sources.os, "sysconf", return_value=100), patch.object(
                sources.time, "CLOCK_BOOTTIME", 7, create=True), patch.object(
                sources.time, "clock_gettime", return_value=13, create=True), patch.object(
                sources.time, "time", return_value=self.now):
            for delay, state in ((0.005, "unknown"), (0.02, "running")):
                with self.subTest(delay=delay):
                    os.utime(self.file, (stamp + delay, stamp + delay))
                    row, = sources.background_rows({"backgroundTasks": [self.spec]})
                    self.assertEqual(row["state"], state)

    def test_wrapper_or_option_value_is_not_the_worker(self):
        for argv in ([b"screen", b"python3", b"stage/sample_stage.py", b"--month", b"203010"],
                     [b"python3", b"-c", b"stage/sample_stage.py", b"--month", b"203010"],
                     [b"python3", b"other.py", b"stage/sample_stage.py", b"--month", b"203010"]):
            self.assertFalse(sources._worker_arguments(argv, "stage/sample_stage.py", ["--month", "203010"]))


if __name__ == "__main__":
    unittest.main()
