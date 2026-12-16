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

import collect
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


@unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "requires receipt ownership checks")
class BackgroundRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.now = datetime(2030, 10, 1, 12, tzinfo=timezone.utc).timestamp()
        self.started = self.now - 800
        self.failed = self.now - 700
        self.verifier_started = self.now - 600
        self.replacement_started = self.now - 500
        self.replacement_done = self.now - 400
        self.verified = self.now - 300
        self.verifier_exit = self.now - 200
        self.month = "203010"
        self.total = 7
        self.release = hashlib.sha256(b"offline test release").hexdigest()
        self.manifest = self.root / "manifest.json"
        body = b'{"sample-count":7}'
        self.manifest.write_bytes(body)
        self.digest = hashlib.sha256(body).hexdigest()
        self.original = self.task("sample", 101, self.started)
        self.verifier = self.task("verify", 102, self.verifier_started)
        self.replacement = self.terminal(self.original["expected"], self.replacement_done,
                                         pid=103, started_utc=instant(self.replacement_started))
        self.verification = self.terminal(self.verifier["expected"], self.verified)
        self.write_status(self.original, self.replacement, self.replacement_done)
        self.write_status(self.verifier, self.verification, self.verified)
        self.write_exit(self.original, "1\n", self.failed)
        self.write_exit(self.verifier, "0\n", self.verifier_exit)

    def task(self, identifier, pid, start):
        expected = dict(host="sample-node", pid=pid, started_utc=instant(start),
                        month=self.month, release_sha256=self.release)
        return dict(id=identifier, name=identifier, file=str(self.root / f"{identifier}.json"),
                    exitFile=str(self.root / f"{identifier}.exit"), manifest=str(self.manifest),
                    expected=expected, total=self.total, unit="项", script="sample.py",
                    args=["--month", self.month])

    def terminal(self, identity, stamp, **updates):
        receipt = dict(identity, updated_utc=instant(stamp), status="complete", phase="ready",
                       done=self.total, total=self.total, manifest_sha256=self.digest)
        return dict(receipt, **updates)

    def write_status(self, task, receipt, stamp):
        path = Path(task["file"])
        path.write_text(json.dumps(receipt), encoding="utf-8")
        os.utime(path, (stamp, stamp))

    def write_exit(self, task, content, stamp):
        path = Path(task["exitFile"])
        path.write_text(content, encoding="utf-8")
        os.utime(path, (stamp, stamp))

    def rows(self, *tasks):
        with patch.object(sources.time, "time", return_value=self.now):
            return sources.background_rows({"backgroundTasks": list(tasks)})

    def assert_rejected(self, *tasks):
        row = next(row for row in self.rows(*tasks) if row["id"] == "bg-sample")
        self.assertNotEqual(row["state"], "resolved")
        self.assertNotIn("resolvedBy", row)
        self.assertNotIn("已恢复并通过验收", row["note"])

    def test_recovery_uses_same_host_verifier_in_either_config_order(self):
        for tasks in ((self.original, self.verifier), (self.verifier, self.original)):
            with self.subTest(order=[task["id"] for task in tasks]):
                rows = self.rows(*tasks)
                self.assertEqual([row["id"] for row in rows], ["bg-" + task["id"] for task in tasks])
                original, verifier = (next(row for row in rows if row["id"] == identifier)
                                      for identifier in ("bg-sample", "bg-verify"))
                self.assertEqual((original["state"], original["resolvedBy"]), ("resolved", "bg-verify"))
                self.assertEqual((original["done"], original["total"]), (self.total, self.total))
                self.assertEqual(verifier["state"], "completed")
                self.assertNotIn("eta", original)
                self.assertIn("已恢复并通过验收", original["note"])

    def test_recovery_publishes_no_private_evidence(self):
        tasks = [self.original, self.verifier]
        jobs = collect.background_snapshot(self.rows(*tasks), dict(name="offline", backgroundTasks=tasks),
                                           {}, self.now)
        original, verifier = jobs
        self.assertEqual((original["state"], original["resolvedBy"], original["progress"]),
                         ("resolved", "bg-verify", 1))
        self.assertEqual(verifier["state"], "completed")
        self.assertIn("已恢复并通过验收", original["note"])
        self.assertNotIn("eta", original)
        payload = json.dumps(jobs)
        for value in (str(self.root), self.release, self.digest, "verified_recovery"):
            self.assertNotIn(value, payload)
        self.assertNotIn("recovery", original)

    def test_replacement_requires_matching_work_and_complete_manifest(self):
        for changes in (
            {"month": "203011"}, {"release_sha256": "b" * 64}, {"host": "other-host"},
            {"done": 8, "total": 8}, {"done": 6}, {"status": "failed"}, {"status": "running"},
            {"phase": "verify"}, {"manifest_sha256": "x" * 64}, {"manifest_sha256": "0" * 64},
            {"started_utc": instant(self.started - 1)},
        ):
            with self.subTest(changes=changes):
                self.write_status(self.original, dict(self.replacement, **changes), self.replacement_done)
                self.assert_rejected(self.original, self.verifier)

    def test_verifier_requires_matching_work_independent_identity_and_complete_manifest(self):
        for changes in (
            {"month": "203011"}, {"release_sha256": "b" * 64}, {"host": "other-host"},
            {"pid": 303}, {"started_utc": instant(self.verifier_started + 1)},
            {"done": 8, "total": 8}, {"done": 6}, {"status": "failed"}, {"phase": "verify"},
            {"manifest_sha256": "x" * 64}, {"manifest_sha256": "0" * 64},
        ):
            with self.subTest(changes=changes):
                self.write_status(self.verifier, dict(self.verification, **changes), self.verified)
                self.assert_rejected(self.original, self.verifier)
        self.write_status(self.verifier, self.verification, self.verified)
        self.assert_rejected(self.original, dict(self.verifier, file=self.original["file"]))

    def test_successful_verifier_cannot_resolve_a_different_work_unit(self):
        for field, value in (("host", "other-host"), ("month", "203011"), ("release_sha256", "b" * 64)):
            with self.subTest(field=field):
                verifier = dict(self.verifier, expected=dict(self.verifier["expected"], **{field: value}))
                self.write_status(verifier, dict(self.verification, **{field: value}), self.verified)
                original, verified = self.rows(self.original, verifier)
                self.assertEqual(verified["state"], "completed")
                self.assertNotEqual(original["state"], "resolved")
                self.assertNotIn("resolvedBy", original)

        verifier = dict(self.verifier, total=8)
        self.write_status(verifier, dict(self.verification, done=8, total=8), self.verified)
        original, verified = self.rows(self.original, verifier)
        self.assertEqual(verified["state"], "completed")
        self.assertNotEqual(original["state"], "resolved")

    def test_matching_manifest_without_shared_work_identity_does_not_resolve(self):
        launch = {key: self.verifier["expected"][key] for key in ("host", "pid", "started_utc")}
        for case, expected, verification, replacement in (
            ("missing fields", launch, launch, self.replacement),
            ("disjoint configured fields", dict(launch, other_sha256=self.release),
             dict(self.verifier["expected"], other_sha256=self.release),
             dict(self.replacement, other_sha256=self.release)),
        ):
            with self.subTest(case=case):
                verifier = dict(self.verifier, expected=expected)
                self.write_status(verifier, self.terminal(verification, self.verified), self.verified)
                self.write_status(self.original, replacement, self.replacement_done)
                original, accepted = self.rows(self.original, verifier)
                self.assertEqual(accepted["state"], "completed")
                self.assertNotEqual(original["state"], "resolved")
                self.assertNotIn("resolvedBy", original)

    def test_resumed_replacement_shares_parent_but_requires_distinct_launch(self):
        launch = {key: self.verifier["expected"][key] for key in ("host", "pid", "started_utc")}
        verifier = dict(self.verifier, expected=launch)
        parent = hashlib.sha256(b"offline parent receipt").hexdigest()
        replacement = dict(self.replacement, pid=launch["pid"], resumed=True, parent_sha256=parent)
        same_time = launch["started_utc"].replace("+00:00", "Z")
        for case, receipt, verified_parent, valid in (
            ("independent launches", replacement, parent, True),
            ("same launch with alternative UTC spelling", dict(replacement, started_utc=same_time), parent, False),
            ("conflicting parent", replacement, "f" * 64, False),
            ("replacement was not resumed", dict(replacement, resumed=False), parent, False),
        ):
            with self.subTest(case=case):
                verified = self.terminal(launch, self.verified, parent_sha256=verified_parent)
                self.write_status(verifier, verified, self.verified)
                self.write_status(self.original, receipt, self.replacement_done)
                tasks = [self.original, verifier]
                rows = self.rows(*tasks)
                self.assertEqual(rows[1]["state"], "completed")
                if valid:
                    self.assertEqual((rows[0]["state"], rows[0]["resolvedBy"]), ("resolved", "bg-verify"))
                    jobs = collect.background_snapshot(rows, dict(name="offline", backgroundTasks=tasks),
                                                       {}, self.now)
                    self.assertEqual(jobs[0]["state"], "resolved")
                    self.assertNotIn(parent, json.dumps(jobs))
                else:
                    self.assertNotEqual(rows[0]["state"], "resolved")
                    self.assertNotIn("resolvedBy", rows[0])

    def test_wrong_event_order_does_not_resolve_original(self):
        for verifier_start, verified in (
            (self.started - 1, self.verified),
            (self.failed - 1, self.verified),
            (self.verifier_started, self.replacement_done - 1),
        ):
            with self.subTest(verifier_start=verifier_start, verified=verified):
                verifier = self.task("verify", 102, verifier_start)
                self.write_status(verifier, self.terminal(verifier["expected"], verified), verified)
                self.assert_rejected(self.original, verifier)

    def test_acceptance_can_finish_with_replacement_or_start_after_it(self):
        for verifier_start, verified in ((self.verifier_started, self.replacement_done),
                                         (self.replacement_done + 1, self.verified)):
            with self.subTest(verifier_start=verifier_start, verified=verified):
                verifier = self.task("verify", 102, verifier_start)
                self.write_status(verifier, self.terminal(verifier["expected"], verified), verified)
                original, accepted = self.rows(self.original, verifier)
                self.assertEqual((original["state"], accepted["state"]), ("resolved", "completed"))

    def test_recovery_requires_original_failure_and_verifier_success_exit(self):
        cases = (
            (self.original, None, self.failed), (self.original, "0\n", self.failed),
            (self.original, "1\n", self.started - 1),
            (self.original, "1\n", self.replacement_started + 1),
            (self.original, json.dumps(dict(self.original["expected"], pid=303, exit_code=1)), self.failed),
            (self.verifier, None, self.verifier_exit), (self.verifier, "1\n", self.verifier_exit),
            (self.verifier, "0\n", self.verifier_started - 1),
            (self.verifier, "0\n", self.verified - 1),
            (self.verifier, json.dumps(dict(self.verifier["expected"], pid=303, exit_code=0)),
             self.verifier_exit),
        )
        for task, content, stamp in cases:
            with self.subTest(task=task["id"], content=content, stamp=stamp):
                original_exit = Path(task["exitFile"]).read_text(encoding="utf-8")
                original_stamp = Path(task["exitFile"]).stat().st_mtime
                try:
                    if content is None:
                        Path(task["exitFile"]).unlink()
                    else:
                        self.write_exit(task, content, stamp)
                    self.assert_rejected(self.original, self.verifier)
                finally:
                    self.write_exit(task, original_exit, original_stamp)

    def test_recovery_accepts_exact_structured_exit_receipts(self):
        self.write_exit(self.original, json.dumps(dict(self.original["expected"], exit_code=2)), self.failed)
        self.write_exit(self.verifier, json.dumps(dict(self.verifier["expected"], exit_code=0)), self.verifier_exit)
        original, verifier = self.rows(self.original, self.verifier)
        self.assertEqual((original["state"], verifier["state"]), ("resolved", "completed"))

    def test_exact_original_failure_is_preserved(self):
        receipt = self.terminal(self.original["expected"], self.failed, status="failed", phase="failed")
        self.write_status(self.original, receipt, self.failed)
        original, verifier = self.rows(self.original, self.verifier)
        self.assertEqual((original["state"], verifier["state"]), ("failed", "completed"))
        self.assertNotIn("resolvedBy", original)

    def test_recovery_disappears_when_verifier_is_missing_or_ambiguous(self):
        original, _ = self.rows(self.original, self.verifier)
        self.assertEqual(original["state"], "resolved")
        self.assert_rejected(self.original)
        duplicate = self.task("verify-again", 104, self.verifier_started + 1)
        self.write_status(duplicate, self.terminal(duplicate["expected"], self.verified), self.verified)
        self.write_exit(duplicate, "0\n", self.verifier_exit)
        self.assert_rejected(self.original, self.verifier, duplicate)
        Path(self.verifier["file"]).unlink()
        self.assert_rejected(self.original, self.verifier)


if __name__ == "__main__":
    unittest.main()
