import contextlib
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import collect
import sources
from settings import ConfigError, load_config


def task(identifier="oct", **changes):
    spec = dict(id=identifier, name="sample-download", file="~/status.json",
                expected=dict(started_utc="2030-10-01T00:00:00Z", pid=321, host="sample-node",
                              month="203010", release_sha256="a" * 64),
                args=["--month", "203010"], script="sample_stage.py", total=936, unit="小时")
    spec.update(changes)
    return spec


def host(**changes):
    spec = dict(name="集群", target="offline-login", scheduler="slurm", backgroundTasks=[task()],
                projects=[dict(prefix="sample", project="Sample", purposes={
                    "sample-download": "示例数据采集"})])
    spec.update(changes)
    return spec


def reading(done, stamp, *, state="running", attempt="attempt-1", identifier="oct"):
    return dict(id="bg-" + identifier, name="source name", state=state, stamp=stamp, done=done,
                total=936, attempt=attempt, note="采集证据")


class BackgroundConfigTests(unittest.TestCase):
    def load(self, value):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
            return load_config(path), path.parent

    def test_local_and_remote_paths(self):
        config, directory = self.load(dict(hosts=[host()], backgroundTasks=[
            task("local", file="state/run.json", manifest="state/manifest.json",
                 exitFile="state/exit", project="项目", purpose="数据采集")]))
        remote, = config["hosts"][0]["backgroundTasks"]
        local, = config["backgroundTasks"]
        self.assertEqual(remote["file"], "~/status.json")
        self.assertEqual(remote["expected"]["pid"], 321)
        for key, name in (("file", "run.json"), ("manifest", "manifest.json"), ("exitFile", "exit")):
            self.assertEqual(local[key], str(directory / "state" / name))
        self.assertEqual(self.load(dict(hosts=[], backgroundTasks=[task()]))[0]["hosts"], [])
        with self.assertRaisesRegex(ConfigError, "hosts"):
            self.load(dict(backgroundTasks=[task()]))

    def test_invalid_background_fields_and_duplicate_ids(self):
        for field, value in (("file", "private/relative"), ("expected", dict(started_utc="private")),
                             ("args", [1]), ("total", False), ("stallSeconds", 0), ("unit", "")):
            with self.subTest(field=field), self.assertRaisesRegex(ConfigError, field) as raised:
                self.load(dict(hosts=[host(backgroundTasks=[task(**{field: value})])]))
            self.assertNotIn("private", str(raised.exception))
        with self.assertRaisesRegex(ConfigError, "id must be unique"):
            self.load(dict(hosts=[host()], backgroundTasks=[task()]))


    def test_retry_must_reference_earlier_task_on_same_host(self):
        original = task(retryUnit="run-1")
        retry = task("retry", retryOf="oct", retryUnit="run-1", file="~/retry.json")
        retry["expected"].update(started_utc="2030-10-01T01:00:00Z", pid=322)
        same_host = dict(hosts=[host(backgroundTasks=[original, retry])])
        self.assertEqual(self.load(same_host)[0]["hosts"][0]["backgroundTasks"][1]["retryOf"], "oct")
        for change, error in ((dict(retryOf="missing"), "same list"),
                              (dict(retryUnit="run-2"), "retryUnit"),
                              (dict(expected=original["expected"]), "earlier launch")):
            with self.subTest(change=change), self.assertRaisesRegex(ConfigError, error):
                self.load(dict(hosts=[host(backgroundTasks=[original, dict(retry, **change)])]))


def write_test_receipt(path, data):
    raw = json.dumps(data).encode("utf-8")
    if os.name == "nt":
        # Elevated CI accounts may otherwise assign the Administrators group
        # as file owner. Keep the real Windows receipt checks in this test.
        from test_win_background import WindowsBackgroundTests
        WindowsBackgroundTests.write_owned(path, raw)
    else:
        path.write_bytes(raw)


class LinkedBackgroundTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name).resolve(strict=True)
        self.started = datetime(2030, 10, 1, tzinfo=timezone.utc).timestamp()
        self.now = self.started + 180
        self.old = self.spec("old", self.started, 321, "a")
        self.new = self.spec("new", self.started + 60, 322, "b", retryOf="old")
        self.third = self.spec("third", self.started + 120, 323, "c", retryOf="new")
        self.write(self.old, self.started + 35, status="failed")
        self.exit(self.old, self.started + 40, 1)
        self.write(self.new, self.started + 70)
        self.db = {}

    @staticmethod
    def timestamp(stamp):
        return datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace("+00:00", "Z")

    def spec(self, identifier, start, pid, digest, **kwargs):
        return task(identifier, project="Sample", retryUnit="batch-01",
                    file=str(self.directory / f"{identifier}.json"),
                    exitFile=str(self.directory / f"{identifier}.exit"),
                    expected=dict(host="sample-node", pid=pid, started_utc=self.timestamp(start),
                                  package_sha256=digest * 64, input_sha256="f" * 64), **kwargs)

    def write(self, spec, stamp, status="running", done=4, **fields):
        receipt = dict(spec["expected"], updated_utc=self.timestamp(stamp), status=status,
                       phase="work", done=done, total=spec["total"])
        write_test_receipt(Path(spec["file"]), dict(receipt, **fields))

    @staticmethod
    def exit(spec, stamp, code):
        path = Path(spec["exitFile"])
        write_test_receipt(path, dict(spec["expected"], exit_code=code))
        os.utime(path, (stamp, stamp))

    def snapshot(self, *tasks, live=True, remote=False):
        with patch.object(collect.time, "time", return_value=self.now), \
                patch.object(sources.socket, "gethostname", return_value="sample-node"), \
                patch.object(sources, "_background_live", return_value=live):
            if remote:
                def fetch(spec):
                    return dict(scheduler=[], background=sources.background_rows(spec))
                jobs = collect.snapshot(dict(hosts=[host(backgroundTasks=tasks)]), self.db, fetch)["jobs"]
            else:
                jobs = collect.snapshot(dict(hosts=[], backgroundTasks=tasks), self.db)["jobs"]
        return jobs

    def test_running_failure_and_success_keep_raw_original_state(self):
        for remote in (False, True):
            with self.subTest(remote=remote):
                original, active = self.snapshot(self.old, self.new, remote=remote)
                self.assertEqual((original["state"], original["recoveringBy"]), ("failed", "bg-new"))
                self.assertEqual((active["state"], active["recoveringFrom"], active["retryOf"]),
                                 ("running", "bg-old", "bg-old"))
        original, stopped = self.snapshot(self.old, self.new, live=False)
        self.assertNotIn("recoveringBy", original)
        self.assertNotIn("retryOf", stopped)
        self.exit(self.new, self.started + 100, 7)
        original, failed = self.snapshot(self.old, self.new)
        self.assertNotIn("recoveringBy", original)
        self.assertEqual((failed["state"], failed["retryOf"], failed["retryFailureAt"], failed["stamp"]),
                         ("failed", "bg-old", self.started + 100, self.started + 70))
        Path(self.new["exitFile"]).unlink()
        self.write(self.new, self.started + 150, status="success", done=self.new["total"])
        original, partial = self.snapshot(self.old, self.new)
        self.assertNotIn("resolvedBy", original)
        self.assertNotIn("retryOf", partial)
        self.exit(self.new, self.started + 145, 0)
        self.assertNotIn("resolvedBy", self.snapshot(self.old, self.new)[0])
        self.exit(self.new, self.started + 155, 0)
        original, completed = self.snapshot(self.old, self.new)
        self.assertEqual((original["state"], original["resolvedBy"], completed["retryOf"]),
                         ("failed", "bg-new", "bg-old"))
        self.assertNotIn("recoveringBy", original)
        self.assertNotIn("retryCompletionVerified", completed)

    def test_background_chain_and_ambiguous_or_mismatched_evidence(self):
        self.exit(self.new, self.started + 100, 9)
        self.write(self.third, self.started + 130)
        first, second, third = self.snapshot(self.old, self.new, self.third)
        self.assertEqual((first["recoveringBy"], second["recoveringBy"], third["recoveringFrom"]),
                         ("bg-third", "bg-third", "bg-new"))
        fork = self.spec("fork", self.started + 145, 325, "c", retryOf="new")
        self.write(fork, self.started + 150)
        first, second, third, forked = self.snapshot(self.old, self.new, self.third, fork)
        for row in (first, second, third, forked):
            self.assertNotIn("recoveringBy", row)
            self.assertNotIn("recoveringFrom", row)
        for changes in (dict(project="Other"), dict(total=9), dict(unit="帧"), dict(stallSeconds=40),
                        dict(file=self.new["file"]), dict(retryUnit="different"),
                        dict(expected=dict(self.third["expected"], input_sha256="0" * 64))):
            with self.subTest(changes=changes):
                candidate = dict(self.third, **changes)
                if "file" not in changes:
                    self.write(candidate, self.started + 130)
                rows = self.snapshot(self.old, self.new, candidate)
                self.assertFalse(any("recoveringBy" in row for row in rows))
                self.assertNotIn("retryOf", rows[-1])

    def implicit_pair(self, *, unit=True):
        old = self.spec("implicit-old", self.started, 421, "a")
        new = self.spec("implicit-new", self.started + 60, 422, "b")
        for spec in (old, new):
            spec["purpose"] = "示例数据采集"
            if unit:
                # Identity is scoped by retryUnit, not package hashes.
                spec["expected"] = {k: spec["expected"][k] for k in ("host", "pid", "started_utc")}
            else:
                spec.pop("retryUnit")
                spec["expected"].pop("package_sha256")
        if unit:
            new["script"] = "replacement_stage.py"
        # The status was written retrospectively, but the exit predates launch.
        self.write(old, self.started + 61, status="failed")
        self.exit(old, self.started + 40, 1)
        self.write(new, self.started + 100, status="success", done=new["total"])
        self.exit(new, self.started + 105, 0)
        return old, new

    def test_inferred_completed_retry_both_sources_and_order(self):
        for unit in (True, False):
            for remote in (False, True):
                for reverse in (False, True):
                    with self.subTest(unit=unit, remote=remote, reverse=reverse):
                        old, new = self.implicit_pair(unit=unit)
                        specs = [old, new][::(-1 if reverse else 1)]
                        rows = {row["id"]: row for row in self.snapshot(*specs, remote=remote)}
                        self.assertEqual((rows["bg-implicit-old"]["state"],
                                          rows["bg-implicit-old"]["resolvedBy"],
                                          rows["bg-implicit-new"]["retryOf"]),
                                         ("failed", "bg-implicit-new", "bg-implicit-old"))

    def test_inference_requires_unambiguous_verified_completion(self):
        for scenario in ("missing", "invalid", "late", "new_missing", "new_invalid", "new_early",
                         "stale", "incomplete", "failed", "running", "ambiguous", "missing_scope", "conflict"):
            for remote in (False, True):
                with self.subTest(scenario=scenario, remote=remote):
                    old, new = self.implicit_pair()
                    specs = [old, new]
                    if scenario == "missing":
                        Path(old["exitFile"]).unlink()
                    elif scenario == "invalid":
                        write_test_receipt(Path(old["exitFile"]), {"exit_code": "bad"})
                    elif scenario == "late":
                        self.exit(old, self.started + 65, 1)
                    elif scenario == "new_missing":
                        Path(new["exitFile"]).unlink()
                    elif scenario == "new_invalid":
                        write_test_receipt(Path(new["exitFile"]), {"exit_code": "bad"})
                    elif scenario == "new_early":
                        self.exit(new, self.started + 95, 0)
                    elif scenario == "stale":
                        self.write(new, self.started + 100, status="success", done=new["total"], pid=999)
                    elif scenario == "incomplete":
                        self.write(new, self.started + 100, status="success", done=4)
                    elif scenario == "failed":
                        self.write(new, self.started + 100, status="failed")
                        self.exit(new, self.started + 105, 1)
                    elif scenario == "running":
                        self.write(new, self.started + 100)
                        Path(new["exitFile"]).unlink()
                    elif scenario == "ambiguous":
                        third = self.spec("implicit-third", self.started + 65, 423, "c")
                        third["purpose"] = new["purpose"]
                        third["script"] = new["script"]
                        third["expected"] = {k: third["expected"][k] for k in ("host", "pid", "started_utc")}
                        self.write(third, self.started + 110, status="success", done=third["total"])
                        self.exit(third, self.started + 115, 0)
                        specs.append(third)
                    elif scenario == "missing_scope":
                        old.pop("retryUnit")
                        new.pop("retryUnit")
                    else:
                        new["retryOf"] = "unrelated"
                    rows = self.snapshot(*specs, remote=remote)
                    self.assertFalse(any("resolvedBy" in row or "retryOf" in row for row in rows))

    def test_same_file_cannot_prove_both_status_and_exit(self):
        old, new = self.implicit_pair()
        self.write(old, self.started + 35, status="failed", exit_code=1)
        Path(old["exitFile"]).unlink()
        os.link(old["file"], old["exitFile"])
        os.utime(old["file"], (self.started + 40,) * 2)
        for remote in (False, True):
            rows = self.snapshot(old, new, remote=remote)
            self.assertNotIn("resolvedBy", rows[0])
            self.assertNotIn("retryOf", rows[1])

    def test_digest_inference_does_not_cross_work_boundaries(self):
        for change in (dict(project="other"), dict(script="other.py"), dict(args=["other"]),
                       dict(purpose="other"), dict(unit="other")):
            with self.subTest(change=change):
                old, new = self.implicit_pair(unit=False)
                rows = self.snapshot(old, dict(new, **change))
                self.assertNotIn("resolvedBy", rows[0])
        old, new = self.implicit_pair(unit=False)
        new["expected"]["input_sha256"] = "e" * 64
        self.write(new, self.started + 100, status="success", done=new["total"])
        self.exit(new, self.started + 105, 0)
        self.assertNotIn("resolvedBy", self.snapshot(old, new)[0])

    def test_recovery_expires_at_stall_boundary(self):
        self.new["stallSeconds"] = 100
        self.now = self.started + 170
        old, retry = self.snapshot(self.old, self.new)
        self.assertNotIn("recoveringBy", old)
        self.assertNotIn("recoveringFrom", retry)

    def test_recovery_disappears_at_flat_progress_and_stale_receipt(self):
        self.new["stallSeconds"] = 100
        for seconds in (80, 140, 195):
            self.now = self.started + seconds + 1
            self.write(self.new, self.started + seconds)
            original, retry = self.snapshot(self.old, self.new)
        self.assertEqual(retry["state"], "stalled")
        self.assertNotIn("recoveringBy", original)
        self.now += 120
        original, retry = self.snapshot(self.old, self.new)
        self.assertEqual(retry["state"], "stalled")
        self.assertNotIn("recoveringBy", original)


class BackgroundSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.host = host()
        self.db = {}

    def snapshot(self, observation, now, scheduler=()):
        with patch.object(collect.time, "time", return_value=now):
            return collect.snapshot(dict(hosts=[self.host]), self.db, lambda _: dict(
                scheduler=None if scheduler is None else list(scheduler), background=observation))

    def test_eta_state_and_retry_use_current_attempt(self):
        batch = dict(id="17", name="sample-download", state="queued")
        for done, stamp in ((450, 1000), (451, 1060), (452, 1120)):
            result = self.snapshot([reading(done, stamp)], stamp + 1, [batch.copy()])
        scheduler, row = result["jobs"]
        self.assertEqual(result["errors"], [])
        self.assertEqual(scheduler["id"], "17")
        self.assertNotIn("eta", scheduler)
        self.assertEqual((row["id"], row["host"], row["name"], row["state"]),
                         ("bg-oct", "集群", "sample-download", "running"))
        self.assertEqual((row["project"], row["purpose"]), ("Sample", "示例数据采集"))
        self.assertEqual(row["eta"], (936 - 452) * 60 - 1)
        self.assertEqual(row["progress"], 452 / 936)
        self.assertIn("452/936小时", row["note"])

        stalled, = self.snapshot([reading(452, 1120, state="stalled")], 2120)["jobs"]
        self.assertEqual(stalled["state"], "stalled")
        self.assertNotIn("eta", stalled)
        failed, = self.snapshot([reading(936, 2150, state="failed")], 2151)["jobs"]
        self.assertEqual((failed["state"], failed["progress"]), ("failed", 1))
        self.assertNotIn("eta", failed)
        for done, stamp in ((452, 2210), (453, 2270), (454, 2330)):
            retry, = self.snapshot([reading(done, stamp, attempt="attempt-2")], stamp + 1)["jobs"]
            if done < 454:
                self.assertNotIn("eta", retry)
        self.assertEqual(retry["eta"], (936 - 454) * 60 - 1)
        self.assertEqual(retry["attempt"], "attempt-2")

    def test_counter_rollback_requires_new_progress_above_previous_peak(self):
        for done, stamp in ((450, 1000), (451, 1060), (452, 1120)):
            self.snapshot([reading(done, stamp)], stamp + 1)
        for done, stamp in ((451, 1060), (445, 1180), (446, 1240), (452, 1300), (453, 1360)):
            row, = self.snapshot([reading(done, stamp)], 1361)["jobs"]
            self.assertNotIn("eta", row)
        row, = self.snapshot([reading(454, 1420)], 1421)["jobs"]
        self.assertEqual(row["eta"], (936 - 454) * 60 - 1)

    def test_stagnation_needs_fresh_unchanged_counters_and_incomplete_work(self):
        row, = self.snapshot([reading(452, 1000)], 1001)["jobs"]
        for now in (1401, 1901, 2001):
            row, = self.snapshot([reading(452, 1000)], now)["jobs"]
            self.assertEqual(row["state"], "running")
        self.snapshot([reading(452, 1500)], 1501)
        row, = self.snapshot([reading(452, 2000)], 2001)["jobs"]
        self.assertEqual(row["state"], "stalled")
        self.assertNotIn("eta", row)
        self.assertIn("进度未变", row["note"])
        resumed, = self.snapshot([reading(453, 2500)], 2501)["jobs"]
        self.assertEqual(resumed["state"], "running")
        for stamp in (2600, 3100, 3600):
            full, = self.snapshot([reading(936, stamp)], stamp + 1)["jobs"]
            self.assertEqual(full["state"], "running")
            self.assertNotIn("eta", full)

    def test_timeout_is_one_connection_problem(self):
        def unavailable(_):
            raise subprocess.TimeoutExpired("ssh", 30)
        cache = {}
        cfg = dict(hosts=[host()])
        collect.snapshot(cfg, cache, lambda _: dict(scheduler=[dict(id="42", name="x", state="running")],
                                                      background=[]))
        result = collect.snapshot(cfg, cache, unavailable)
        self.assertEqual(result["errors"], ["集群 · 连接超时"])
        self.assertFalse(any(r["state"] == "failed" for r in result["jobs"]))
        self.assertEqual(result["jobs"][0]["state"], "stale")

    def test_reader_errors_are_isolated_and_malformed_row_does_not_hide_other_tasks(self):
        self.host["backgroundTasks"].append(task("nov"))
        batch = dict(id="17", name="sample-download", state="queued")
        observations = [reading(452, 1000), dict(id="bg-nov", state=[]), reading(452, 1000)]
        result = self.snapshot(observations, 1001, [batch.copy()])
        self.assertEqual([row["state"] for row in result["jobs"]], ["queued", "unknown", "unknown"])
        result = self.snapshot(None, 1002, [batch.copy()])
        self.assertEqual([row["state"] for row in result["jobs"]], ["queued", "stale", "stale"])
        self.assertEqual(result["errors"], ["集群 · 后台任务读取失败"])
        result = self.snapshot([reading(452, 1002)], 1003, None)
        self.assertEqual([row["state"] for row in result["jobs"]], ["stale", "running", "unknown"])
        self.assertEqual(result["errors"], ["集群 · 采集失败"])

    def test_local_only_snapshot_can_be_saved(self):
        cfg = dict(hosts=[], backgroundTasks=[task(project="Sample", purpose="数据采集")])
        with tempfile.TemporaryDirectory() as tmp, patch.object(collect, "data_dir", return_value=Path(tmp)), \
                patch.object(collect, "background_rows", return_value=[reading(452, 1001)]) as local:
            path = Path(tmp)
            (path / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
            snapshot = collect.main()
            self.assertEqual(json.loads((path / "snapshot.json").read_text()), snapshot)
            local.assert_called_once()
        job, = snapshot["jobs"]
        self.assertEqual((job["host"], job["project"], job["purpose"]), ("本机", "Sample", "数据采集"))

    def test_recovery_replaces_eta_and_requires_current_evidence(self):
        started = datetime(2030, 10, 1, tzinfo=timezone.utc).timestamp()
        sample = self.host["backgroundTasks"][0]
        sample.update(manifest="~/sample/manifest.json", exitFile="~/sample/exit")
        verifier = task("verify", file="~/verifier/status.json", exitFile="~/verifier/exit",
                        manifest="~/sample/manifest.json")
        verifier["expected"].update(pid=322, started_utc="2030-10-01T00:10:00Z")
        self.host["backgroundTasks"].append(verifier)
        for done, offset in ((450, 120), (451, 180), (452, 240)):
            stamp = started + offset
            active, _ = self.snapshot([reading(done, stamp)], stamp + 1)["jobs"]
        self.assertIn("eta", active)

        def attempt(pid, launch):
            identity = [sample["expected"]["host"], pid, launch]
            return hashlib.sha256(json.dumps(identity).encode("ascii")).hexdigest()

        proof = "b" * 64
        replacement_launch = "2030-10-01T00:15:00Z"
        verifier_attempt = attempt(verifier["expected"]["pid"], verifier["expected"]["started_utc"])
        accepted_at = started + 1100
        recovered = dict(reading(936, started + 1000, state="resolved", attempt=attempt(323, replacement_launch)),
                         resolvedBy="bg-verify", note="已恢复并通过验收", exitFile="~/private/exit",
                         recovery=dict(pid=323, started_utc=replacement_launch, failure=started + 300,
                                       manifest=proof))
        accepted = dict(reading(936, accepted_at, state="completed", identifier="verify",
                                attempt=verifier_attempt), verified_recovery=proof, verified_exit=accepted_at + 1)
        original, verifier_row = self.snapshot([recovered, accepted], accepted_at + 1)["jobs"]
        self.assertEqual((original["state"], original["resolvedBy"], original["progress"]),
                         ("resolved", "bg-verify", 1))
        self.assertEqual((original["done"], original["total"]), (936, 936))
        self.assertEqual(verifier_row["state"], "completed")
        self.assertIn("已恢复并通过验收", original["note"])
        self.assertNotIn("eta", original)
        self.assertNotIn("~/private/exit", json.dumps(original))
        self.assertNotIn(proof, json.dumps([original, verifier_row]))
        self.assertNotIn("recovery", original)
        self.assertNotIn("verified_recovery", verifier_row)
        self.assertNotIn("verified_exit", verifier_row)

        other_spelling = verifier["expected"]["started_utc"].replace("Z", "+00:00")
        alias_pid = verifier["expected"]["pid"]
        parent = "d" * 64
        alias = dict(recovered, attempt=attempt(alias_pid, other_spelling),
                     recovery=dict(recovered["recovery"], pid=alias_pid, started_utc=other_spelling, parent=parent))
        missing_evidence = (
            ("missing original", [accepted], "unknown"),
            ("missing verifier", [recovered], "unknown"),
            ("duplicate verifier", [recovered, accepted, accepted], "unknown"),
            ("failed verifier", [recovered, dict(accepted, state="failed")], "unknown"),
            ("incomplete verifier", [recovered, dict(accepted, done=935)], "unknown"),
            ("early verifier", [recovered, dict(accepted, stamp=started + 999)], "unknown"),
            ("early verifier exit", [recovered, dict(accepted, verified_exit=accepted_at - 1)], "unknown"),
            ("late failure proof", [dict(recovered, recovery=dict(recovered["recovery"],
                                                                  failure=started + 901)), accepted], "unknown"),
            ("mismatched manifest", [recovered, dict(accepted, verified_recovery="c" * 64)], "unknown"),
            ("wrong verifier link", [dict(recovered, resolvedBy="bg-other"), accepted], "unknown"),
            ("wrong verifier attempt", [recovered, dict(accepted, attempt="c" * 64)], "unknown"),
            ("aliased verifier launch", [alias, dict(accepted, verified_parent=parent)], "unknown"),
            ("missing transport", None, "stale"),
        )
        for case, observation, state in missing_evidence:
            with self.subTest(case=case):
                self.snapshot([recovered, accepted], accepted_at + 1)
                missing, _ = self.snapshot(observation, accepted_at + 2)["jobs"]
                self.assertEqual(missing["state"], state)
                self.assertNotIn("resolvedBy", missing)
                self.assertNotIn("已恢复并通过验收", missing["note"])
                self.assertNotIn("eta", missing)


class BackgroundRemoteTests(unittest.TestCase):
    def test_ssh_runs_both_readers_once_and_isolates_failure(self):
        probe = Mock(return_value=[])
        background = Mock(return_value=[reading(452, 1000)])

        def command(argv, *, input, **kwargs):
            definitions, marker, body = input.decode("utf-8").partition("\ncfg=")
            namespace = {}
            exec(definitions, namespace)
            namespace.update(probe=probe, background_rows=background)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                exec(marker + body, namespace)
            return subprocess.CompletedProcess(argv, 0, stdout=output.getvalue().encode("utf-8"))

        for reader in (probe, background):
            with self.subTest(reader=reader):
                reader.side_effect = OSError
                with patch.object(collect, "ssh_executable", return_value="offline-ssh"), \
                        patch.object(collect.subprocess, "run", side_effect=command) as run:
                    result = collect.remote(host(plugins=[]))
                    run.assert_called_once()
                    self.assertEqual(run.call_args.args[0][-2:], ["offline-login", "python3 -B -"])
                self.assertEqual(result, dict(scheduler=None if reader is probe else [],
                                              background=None if reader is background else [reading(452, 1000)]))
                reader.side_effect = None
        self.assertEqual((probe.call_count, background.call_count), (2, 2))
