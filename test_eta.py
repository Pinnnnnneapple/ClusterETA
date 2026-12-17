import ast
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collect
import sources
import test_campaign


def batch(identifier, name="trial-worker", **fields):
    return dict({"id": identifier, "state": "running", "name": name}, **fields)


def scheduler(**config):
    return dict({"name": "offline", "target": "offline", "scheduler": "lsf"}, **config)


def snapshot(host, rows, now, db=None):
    with patch.object(collect.time, "time", return_value=now):
        return collect.snapshot({"hosts": [host]}, {} if db is None else db, lambda _: rows)


def job_map(result):
    return {row["id"]: row for row in result["jobs"]}


class ForecastTests(unittest.TestCase):
    def test_live_precedes_history_and_outage_clears_forecast(self):
        host = scheduler(workloads={"trial-worker": "trial"})
        db = {}
        finished = [batch(str(i), elapsed=duration, state="completed", resources="slots=4")
                    for i, duration in enumerate((900, 1000, 1300), 1)]
        original, = [row for row in snapshot(host, finished + [
            batch("live", elapsed=100, resources="slots=4")
        ], 1000, db)["jobs"] if row["id"] == "live"]
        self.assertEqual((original["etaSource"], original["eta_spread"]), ("history", [800, 1200]))
        for now, done in ((1050, 2), (1110, 4), (1170, 8)):
            row, = snapshot(host, [batch("live", resources="slots=4", elapsed=now - 900,
                                         done=done, total=20, stamp=now)], now, db)["jobs"]
        self.assertEqual((row["etaSource"], row["eta"], row["eta_spread"]), ("live", 240, [180, 360]))
        self.assertNotIn("etaReason", row)

        def outage(_):
            raise RuntimeError("SSH")

        stale, = collect.snapshot({"hosts": [host]}, db, outage)["jobs"]
        self.assertEqual((stale["state"], stale["etaReason"], stale["eta"]), ("stale", "stale", None))
        self.assertFalse({"etaSource", "eta_spread", "eta_samples"} & stale.keys())

    def test_missing_progress_reasons_and_notify_labels(self):
        host = scheduler(
            groups=[dict(name="Static Group", controllers=["admin"])],
            projects=[dict(project="Explicit", prefix="trial", purposes={"trial-worker": "Run test"})],
        )
        rows = job_map(snapshot(host, [
            batch("plain", "private-train", cwd="/run/private/folder/sensitive", eta=42,
                  etaSource="live", notifyProject="spoof", notifyPurpose="spoof"),
            batch("queued", state="queued"),
            batch("invalid", done=5, total=4, stamp=200),
            batch("stale", done=1, total=2, stamp=1),
            batch("wrf", done=1, total=2, stamp=2000, progressBasis="wrf"),
            batch("control", "admin-test", done=1, total=2, stamp=200, notifyTerminalVerified=True),
        ], 2000))
        self.assertEqual(rows["plain"]["etaReason"], "missing_progress")
        self.assertEqual(rows["queued"]["etaReason"], "queued")
        self.assertEqual(rows["invalid"]["etaReason"], "invalid_progress")
        self.assertEqual(rows["stale"]["etaReason"], "stale_progress")
        self.assertEqual(rows["wrf"]["etaReason"], "insufficient_samples")
        self.assertEqual(rows["control"]["etaReason"], "controller")
        self.assertNotIn("notifyTerminalVerified", rows["control"])
        self.assertEqual(rows["@group:Static Group"]["notifyProject"], "Static Group")
        self.assertEqual(rows["queued"]["notifyProject"], "Explicit")
        self.assertEqual(rows["queued"]["notifyPurpose"], "Run test")
        self.assertFalse({"notifyProject", "notifyPurpose", "eta", "etaSource"} & rows["plain"].keys())

    def test_remote_reader_script_uses_python_36_syntax(self):
        with patch.object(collect.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b"HPC_RESULT=[]\n"
            with patch.object(collect, "ssh_executable", return_value="ssh"):
                collect.remote(scheduler(cycles={}))
        ast.parse(run.call_args.kwargs["input"], feature_version=(3, 6))

    def test_background_task_name_is_not_a_notification_label(self):
        host = scheduler(backgroundTasks=[
            dict(id="one", name="private-script", expected={}),
            dict(id="two", name="private-script-2", expected={}, project="Explicit", purpose="Fetch data"),
        ])
        private, labeled = collect.background_snapshot([], host, {}, 1000)
        self.assertFalse({"notifyProject", "notifyPurpose"} & private.keys())
        self.assertEqual((labeled["notifyProject"], labeled["notifyPurpose"]), ("Explicit", "Fetch data"))


@unittest.skipUnless(os.name != "nt" and hasattr(os, "O_NOFOLLOW"), "Unix receipt metadata")
class ReceiptForecastTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def cycle_job(self, with_previous=True):
        spec = dict(folder=str(self.root), group="Group", name="Current", stamps=list("abcdefghijklmn"))
        rules = {"current": spec}
        if with_previous:
            rules["previous"] = dict(spec, name="Previous")
        return scheduler(cycles=rules), spec

    def write_cycle(self, key, stamp, directory=None, group="Group"):
        path = (directory or self.root) / key / "COMPLETE.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(stamp=key, status="PASS", group=group)), encoding="utf-8")
        os.utime(path, (stamp, stamp))

    def test_cycle_restart_excludes_breaks_and_adopts_live_receipts(self):
        host, config = self.cycle_job()
        for key, stamp in zip(config["stamps"], (100, 200, 310, 430, 3500, 3590, 3700, 3800)):
            self.write_cycle(key, stamp)
        now = 4050

        def sample():
            current = batch("current", "Current", start_hint="4000", resources="slots=16")
            ending = batch("previous", "Previous", start_hint="3000", finished=3820,
                           resources="slots=16", state="failed")
            return sources.cycles([current, ending], host)

        with patch.object(sources.time, "time", return_value=now):
            row = job_map(snapshot(host, sample(), now))["current"]
        self.assertEqual((row["etaSource"], row["eta_samples"], row["done"]), ("history", 6, 8))
        self.assertEqual(row["eta_spread"], [490, 670])
        self.assertNotIn("cycleEvidence", row)

        for key, stamp in zip("ijkl", (4100, 4200, 4320, 4460)):
            self.write_cycle(key, stamp)
        with patch.object(sources.time, "time", return_value=4490):
            row = job_map(snapshot(host, sample(), 4490))["current"]
        self.assertEqual((row["etaSource"], row["eta_samples"], row["eta"]), ("live", 3, 210))

    def test_cycles_do_not_use_incompatible_noncanonical_or_ambiguous_receipts(self):
        host, config = self.cycle_job()
        for key, stamp in zip(config["stamps"], (100, 200, 300, 400, 500)):
            self.write_cycle(key, stamp)
        # A separate retry directory is outside the canonical cycle chain.
        self.write_cycle("f", 550, self.root / "attempt")

        def poll(with_peers=True):
            active = batch("current", "Current", start_hint="600", resources="slots=16")
            old = batch("previous", "Previous", start_hint="50", finished=510,
                        resources="slots=4", state="completed")
            rows = [active] + ([old] if with_peers else [])
            with patch.object(sources.time, "time", return_value=650):
                return job_map(snapshot(host, sources.cycles(rows, host), 650))["current"]

        row = poll()
        self.assertEqual((row["done"], row["etaReason"]), (5, "insufficient_samples"))
        self.assertNotIn("eta", row)
        self.write_cycle("f", 400)
        row = poll(with_peers=False)
        self.assertEqual((row["done"], row["etaReason"]), (6, "invalid_progress"))
        self.assertNotIn("eta", row)
        self.write_cycle("f", 550, group="Other")
        row = poll(with_peers=False)
        self.assertEqual(row["etaReason"], "invalid_progress")
        self.assertNotIn("done", row)

    def test_cycle_resource_boundaries_survive_scheduler_retirement(self):
        host, config = self.cycle_job()
        for key, stamp in zip(config["stamps"], (100, 200, 300, 400, 500)):
            self.write_cycle(key, stamp)
        for prior, expected in (("slots=4", None), ("slots=16", "history")):
            with self.subTest(prior=prior):
                db = {}
                for old_visible in (True, False):
                    active = batch("current", "Current", start_hint="600", resources="slots=16")
                    old = batch("previous", "Previous", start_hint="50", finished=510,
                                resources=prior, state="completed")
                    rows = [active, old] if old_visible else [active]
                    with patch.object(sources.time, "time", return_value=650):
                        result = snapshot(host, sources.cycles(rows, host), 650, db)
                    row = job_map(result)["current"]
                    self.assertEqual(row.get("etaSource"), expected)
                    if expected is None:
                        self.assertEqual(row["etaReason"], "insufficient_samples")
                    db = json.loads(json.dumps(db, allow_nan=False))

    def test_campaign_estimates_only_validated_complete_generations(self):
        fixture = test_campaign.GenerationCampaignTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        now = fixture.now
        ledgers = [fixture.root / "g01" / "wrf.accepted.json"]
        for generation in (2, 3, 4):
            materialized = fixture.materialize(generation, 100 + generation)
            intent, sha = fixture.intent(generation, "wrf", 3, [1, 2], materialized)
            ledger = intent.parents[1] / "wrf.accepted.json"
            fixture.write(ledger, {str(index): fixture.score(
                intent, sha, index, 200 + generation, 3, materialized
            ) for index in (1, 2)})
            ledgers.append(ledger)
        for ledger, age in zip(ledgers, (415, 325, 220, 100)):
            os.utime(ledger, (now - age, now - age))

        materialized = fixture.materialize(5, 105)
        intent, intent_sha = fixture.intent(5, "wrf", 1, [1, 2], materialized)
        state = dict(fixture.context, generation=5, stage="wrf", attempt=1, indices=[1, 2],
                     phase="running", job=205, name="g5-wrf", accepted={}, materialized=materialized)
        fixture.write(fixture.checkpoint, state)
        fixture.campaign["generations"] = 6
        host = scheduler(campaigns=[fixture.campaign])

        def poll(stamp=now, state="running"):
            rows = fixture.sample([batch("205[1]", "g5-wrf[1]", state=state)])
            return job_map(snapshot(host, rows, stamp))["@Experiment"]

        row = poll()
        self.assertEqual((row["etaSource"], row["eta"], row["eta_spread"]), ("combined", 118, [90, 140]))
        self.assertEqual((row["done"], row["total"], row["notifyProject"]), (8, 12, "Experiment"))
        self.assertNotIn("generationReceipts", row)
        self.assertEqual(poll(state="queued")["etaReason"], "queued")
        self.assertEqual(poll(now + 60)["etaReason"], "beyond_history")

        accepted = {str(index): fixture.score(intent, intent_sha, index, 205, 1, materialized)
                    for index in (1, 2)}
        fixture.write(fixture.checkpoint, dict(state, phase="finished", stop_reason="done", accepted=accepted))
        completed = poll()
        self.assertEqual((completed["state"], completed["notifyTerminalVerified"]), ("completed", True))
        self.assertNotIn("eta", completed)
        fixture.write(fixture.checkpoint, state)

        fixture.write(ledgers[2], {})
        broken = poll()
        self.assertNotIn("eta", broken)
        self.assertNotIn("done", broken)
