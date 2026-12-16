"""Offline checks for generic log progress and scheduler detection."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import collect
import probe
import settings


RULE = {"pattern": "train*", "file": "run.log", "marker": "Step"}


class LogRuleTests(unittest.TestCase):
    def test_config_loads_rule_and_requires_explicit_scheduler(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            host = dict(name="Lab", target="lab-login", scheduler="lsf", logRule=RULE)
            path.write_text(json.dumps({"hosts": [host]}), encoding="utf-8")
            self.assertEqual(settings.load_config(path)["hosts"][0]["logRule"], RULE)
            host["scheduler"] = "auto"
            path.write_text(json.dumps({"hosts": [host]}), encoding="utf-8")
            with self.assertRaisesRegex(settings.ConfigError, "scheduler"):
                settings.load_config(path)
            host.update(scheduler="lsf", logRule=None)
            path.write_text(json.dumps({"hosts": [host]}), encoding="utf-8")
            with self.assertRaisesRegex(settings.ConfigError, r"hosts\[0\]\.logRule"):
                settings.load_config(path)

    def test_validation_rejects_paths_brackets_regex_and_wrong_types(self):
        settings.validate_log_rule(dict(RULE, pattern="train-??", marker="Training.Step"))
        for rule in (None, [], dict(RULE, other="private"), dict(RULE, pattern="train[0-9]"),
                     dict(RULE, pattern="a/b"), dict(RULE, pattern="x" * 129),
                     dict(RULE, file="../secret.log"), dict(RULE, file="/secret"),
                     dict(RULE, file=r"a\b"), dict(RULE, file=".."),
                     dict(RULE, file="x" * 256), dict(RULE, marker="Step.*"),
                     dict(RULE, marker="进度"), dict(RULE, marker="Step\n")):
            with self.subTest(rule=rule), self.assertRaisesRegex(settings.ConfigError, "logRule"):
                settings.validate_log_rule(rule)

    def test_collector_sends_rule_with_existing_probe(self):
        with patch.object(collect, "ssh_executable", return_value="offline-ssh"), \
                patch.object(collect.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b"HPC_RESULT=[]\n"
            self.assertEqual(collect.remote(dict(target="lab-login", scheduler="lsf", logRule=RULE)), [])
            script = run.call_args.kwargs["input"].decode("utf-8")
        self.assertIn('"logRule": ' + json.dumps(RULE), script)


class LogProgressTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cwd = Path(temporary.name).resolve()
        self.log = self.cwd / RULE["file"]
        self.now = int(time.time())
        self.job = dict(id="1", name="train-cpu", state="running", cwd=str(self.cwd),
                        _fresh_after=self.now - 1)
        self.config = dict(scheduler="lsf", logRule=RULE, plugins=[])

    def write_log(self, text, stamp=None):
        self.log.write_text(text, encoding="utf-8")
        stamp = self.now if stamp is None else stamp
        os.utime(str(self.log), (stamp, stamp))

    def observe(self, *jobs):
        with patch.object(probe, "_lsf", return_value=[dict(row) for row in jobs or (self.job,)]):
            rows = probe.probe(self.config)
        self.assertNotIn("_fresh_after", rows[0])
        return rows[0]

    def test_latest_valid_match_without_wrf_plugin(self):
        self.write_log("Step 5 / 100\n[timestamp] Step:23/100\n"
                       "Step 101/100\nStep 0/0\nSubStep 44/100\nStep 45/100.5\n")
        self.assertNotIn("done", self.observe())
        self.write_log("Step 5 / 100\n[timestamp] Step:23/100\n")
        observed = self.observe()
        self.assertEqual((observed["done"], observed["total"], observed["stamp"]),
                         (23, 100, self.now))
        self.assertNotIn("done", self.observe(dict(self.job, name="Train-cpu")))

    def test_require_complete_counter(self):
        for line in ("Step 1/1,000\n", "Step 1/1", "Step 1/1 000\n", "Step 1/1.5\n"):
            self.write_log(line)
            self.assertNotIn("done", self.observe())
        self.write_log("Step 1/100\r\n")
        self.assertEqual(self.observe()["total"], 100)

    def test_old_counter_in_append_log_is_not_progress(self):
        self.write_log("Step 90/100\n\n")
        self.assertNotIn("done", self.observe())
        self.write_log("Step 90/100\nstarting a new run\n")
        self.assertNotIn("done", self.observe())
        self.write_log("Step 90/100\nstarting a new run\nStep 1/100\n")
        self.assertEqual(self.observe()["done"], 1)

    def test_marker_is_literal_and_tail_is_bounded(self):
        self.config["logRule"] = dict(RULE, marker="Training.Step")
        self.write_log("Training.Step 1/100\n" + "x" * 256 + "\n"
                       "TrainingXStep 10/100\nTraining.Step 23/100\n")
        with patch.object(probe, "LOG_TAIL", 64):
            self.assertEqual(self.observe()["done"], 23)
            self.write_log("Training.Step 12/100\n" + "x" * 256 + "\n")
            self.assertNotIn("done", self.observe())

    def test_job_glob_matches_prefix_suffix_and_single_character(self):
        self.config["logRule"] = dict(RULE, pattern="train-??-*-*0.log")
        self.write_log("Step 3 / 10\n")
        for name, matches in (("train-ab-fast-0.log", True), ("train-a-fast-0.log", False),
                              ("train-ab-fast-1.log", False), ("xtrain-ab-fast-0.log", False)):
            with self.subTest(name=name):
                self.assertEqual("done" in self.observe(dict(self.job, name=name)), matches)

    def test_only_running_started_jobs_with_unique_working_directory(self):
        self.write_log("Step 23 / 100\n")
        for job in (dict(self.job, _fresh_after=self.now + 1), dict(self.job, _fresh_after=None),
                    dict(self.job, state="paused"), dict(self.job, state="queued")):
            self.assertNotIn("done", self.observe(job))
        paused = dict(self.job, id="2", name="other", state="paused", cwd=str(self.cwd) + "/.")
        self.assertNotIn("done", self.observe(self.job, paused))
        self.assertEqual(self.observe(self.job, dict(paused, state="completed"))["done"], 23)
        self.write_log("Step 23 / 100\n", self.now + 60)
        self.assertNotIn("done", self.observe())

    def test_unowned_symlink_hard_link_and_fifo_are_ignored(self):
        self.write_log("Step 23 / 100\n")
        with patch.object(probe.os, "getuid", return_value=self.log.stat().st_uid + 1):
            self.assertNotIn("done", self.observe())
        alternate = self.cwd / "alternate.log"
        self.log.rename(alternate)
        self.log.symlink_to(alternate)
        self.assertNotIn("done", self.observe())
        self.log.unlink()
        os.link(str(alternate), str(self.log))
        self.assertNotIn("done", self.observe())
        self.log.unlink()
        os.mkfifo(str(self.log))
        self.assertNotIn("done", self.observe())

    def test_wrf_wins_and_log_fills_missing_wrf_in_actual_cwd(self):
        self.write_log("Step 23 / 100\n")
        override = str(self.cwd / "other")
        self.config.update(plugins=["wrf"], wrf={"1": override})
        with patch.object(probe, "_wrf", return_value=dict(done=3, total=4, stamp=self.now)) as wrf:
            self.assertEqual(self.observe()["done"], 3)
        wrf.assert_called_once_with(override, self.now - 1)
        with patch.object(probe, "_wrf", return_value={}):
            self.assertEqual(self.observe()["done"], 23)


class SchedulerDetectionTests(unittest.TestCase):
    def test_unique_client_is_verified_with_adapter(self):
        for scheduler, client, adapter in (("lsf", "bjobs", "_lsf"), ("pbs", "qstat", "_pbs"),
                                           ("slurm", "squeue", "_slurm")):
            with self.subTest(scheduler=scheduler), \
                    patch.object(probe.shutil, "which", side_effect={client: "/bin/" + client}.get), \
                    patch.object(probe, adapter, return_value=[]) as query:
                config = {"scheduler": "auto"}
                self.assertEqual(probe.probe(config), [])
                self.assertEqual(config["detected"], scheduler)
                query.assert_called_once()

    def test_unique_companion_disambiguates_compatibility_clients(self):
        for command, scheduler, adapter in (("lsid", "lsf", "_lsf"), ("pbsnodes", "pbs", "_pbs"),
                                            ("scontrol", "slurm", "_slurm")):
            clients = {name: "/bin/" + name for name in ("bjobs", "qstat", "squeue", command)}
            with self.subTest(command=command), patch.object(probe.shutil, "which", side_effect=clients.get), \
                    patch.object(probe, adapter, return_value=[]) as query:
                config = {"scheduler": "auto"}
                probe.probe(config)
                self.assertEqual(config["detected"], scheduler)
                query.assert_called_once()

    def test_no_and_ambiguous_clients_rejected_before_query(self):
        cases = (((), "unsupported"), (("bjobs", "qstat"), "ambiguous"),
                 (("bjobs", "qstat", "lsid", "pbsnodes"), "ambiguous"),
                 (("bjobs", "qstat", "scontrol"), "ambiguous"))
        for commands, error in cases:
            clients = {name: "/bin/" + name for name in commands}
            with self.subTest(commands=commands), patch.object(probe.shutil, "which", side_effect=clients.get), \
                    patch.object(probe, "_query") as query:
                with self.assertRaisesRegex(probe.ProbeError, "^" + error + "$"):
                    probe.probe({"scheduler": "auto"})
                query.assert_not_called()

    def test_probe_propagates_query_error_and_explicit_skips_detection(self):
        config = {"scheduler": "slurm"}
        with patch.object(probe.shutil, "which") as which, \
                patch.object(probe, "_slurm", side_effect=probe.ProbeError("unreachable")):
            with self.assertRaisesRegex(probe.ProbeError, "unreachable"):
                probe.probe(config)
            which.assert_not_called()
        self.assertNotIn("detected", config)
        with patch.object(probe.shutil, "which") as which, patch.object(probe, "_slurm", return_value=[]):
            probe.probe(config)
            self.assertEqual(config["detected"], "slurm")
            which.assert_not_called()


if __name__ == "__main__":
    unittest.main()
