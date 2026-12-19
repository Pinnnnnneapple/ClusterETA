import copy
import datetime
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collect
from settings import ConfigError, load_config


NOW = 1_800_000_000
OLD = dict(id="101", name="study_queue", submitted=NOW - 7200)
NEW = dict(id="202", name="study_queue_retry1", submitted=NOW - 150)
HOST = dict(name="lab", target="login", scheduler="slurm",
            projects=[dict(prefix="study", project="Study")],
            retryLinks=[dict(cwd="/work/example", unit="batch", failed=OLD, retry=NEW)])


class SummaryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = Path(folder.name) / "config.json"
        self.summary = self.config.with_name("summary.json")
        self.bindings = dict(cycles=dict(host="lab", project="Study", attempts=[OLD, NEW], total=120))
        self.failed = dict(OLD, state="failed", finished=NOW - 180, cwd="/work/example")
        self.live = dict(NEW, state="running", cwd="/work/example", done=71.0, total=120.0,
                         stamp=NOW - 30)

    def collect(self, rows=None, *, bindings=None, metrics=None, age=60, history=None):
        self.write_config(self.bindings if bindings is None else bindings)
        bjt = datetime.timezone(datetime.timedelta(hours=8))
        stamp = datetime.datetime.fromtimestamp(NOW - age, bjt).strftime("%Y-%m-%d %H:%M:%S BJT")
        if metrics is None:
            metrics = dict(cycles=dict(completed=43, total=120, running_verified=True))
        for data in metrics.values():
            data.setdefault("attempt", "lab/101" if age > 150 else "lab/202")
        self.summary.write_text(json.dumps(dict(checked_bjt=stamp, **metrics)), encoding="utf-8")

        def fetch(_host):
            if isinstance(rows, Exception):
                raise rows
            return copy.deepcopy([self.failed, self.live] if rows is None else rows)

        with patch.object(collect.time, "time", return_value=NOW):
            return collect.snapshot(load_config(self.config), {} if history is None else history, fetch)

    def write_config(self, bindings):
        config = dict(hosts=[HOST], summaries=[dict(name="Report", file=self.summary.name,
                                                   bindings=bindings)])
        self.config.write_text(json.dumps(config), encoding="utf-8")

    def ids(self, result):
        return [job["id"] for job in result["jobs"]]

    def test_hide_stale_retry_and_live_attempt_summaries_with_offsets(self):
        bindings = dict(cycles=self.bindings["cycles"],
                        tail=dict(self.bindings["cycles"], offset=-37),
                        all_runs=dict(self.bindings["cycles"], attempts=[NEW], offset=360))
        metrics = dict(cycles=dict(completed=43, total=120, running_verified=True),
                       tail=dict(completed=6, total=83, running_verified=True, state="unverified"),
                       all_runs=dict(completed=403, total=480, running_verified=True))
        result = self.collect(bindings=bindings, metrics=metrics)
        self.assertEqual(self.ids(result), ["101", "202"])
        self.assertEqual(result["jobs"][0]["recoveringBy"], "202")
        self.assertEqual(result["errors"], [])
        stale = self.collect(age=3600)
        self.assertEqual(self.ids(stale), ["101", "202"])

    def test_equal_counts_allow_an_older_fresh_sample(self):
        metrics = dict(cycles=dict(completed=71, total=120, running_verified=True))
        self.assertEqual(self.ids(self.collect(metrics=metrics, age=10)), ["101", "202"])

    def test_foreign_or_unverified_summary_attempt(self):
        for attempt in ("", "other/202", "lab/999", "lab/202 "):
            metric = dict(completed=43, total=120, running_verified=True, attempt=attempt)
            self.assertIn("@cycles", self.ids(self.collect(metrics=dict(cycles=metric))))
        metric = dict(completed=43, total=120, running_verified=True, attempt="lab/202")
        self.assertIn("@cycles", self.ids(self.collect(metrics=dict(cycles=metric), age=3600)))
        metric["attempt"] = "lab/101"
        self.assertIn("@cycles", self.ids(self.collect([self.live], metrics=dict(cycles=metric))))

    def test_keep_unconfigured_terminal_and_conflicting_summary_rows(self):
        for status in ("accepted", "completed", "failed", "paused", "stalled", "unknown"):
            with self.subTest(status=status):
                metric = dict(completed=43, total=120, running_verified=True, state=status)
                self.assertIn("@cycles", self.ids(self.collect(metrics=dict(cycles=metric))))
        for completed, total in ((72, 120), (43, 121), (120, 120)):
            with self.subTest(completed=completed, total=total):
                metric = dict(completed=completed, total=total, running_verified=True)
                self.assertIn("@cycles", self.ids(self.collect(metrics=dict(cycles=metric))))
        self.assertIn("@cycles", self.ids(self.collect(bindings={})))
        self.assertIn("@cycles", self.ids(self.collect(age=-1)))
        self.assertIn("@cycles", self.ids(self.collect(age=10)))

    def test_keep_summary_when_live_evidence_is_missing_or_conflicts(self):
        for updates in (dict(state="stalled"), dict(state="failed", finished=NOW - 20),
                        dict(name="study_other"), dict(submitted=NOW - 140),
                        dict(stamp=NOW - 1801), dict(stamp=NOW + 1),
                        dict(stamp=NEW["submitted"] - 1), dict(done=71.5),
                        dict(total=121), dict(cycleReadInvalid=True)):
            with self.subTest(updates=updates):
                self.assertIn("@cycles", self.ids(self.collect([self.failed, dict(self.live, **updates)])))
        self.assertIn("@cycles", self.ids(self.collect([self.failed, self.live, self.live])))
        unrelated = dict(self.failed, cwd="/work/unrelated")
        self.assertIn("@cycles", self.ids(self.collect([unrelated, self.live])))
        conflict = dict(cycles=dict(self.bindings["cycles"], project="Other"))
        self.assertIn("@cycles", self.ids(self.collect(bindings=conflict)))

    def test_outage_restores_summary_even_with_a_cached_live_row(self):
        cache = {}
        self.assertEqual(self.ids(self.collect(history=cache)), ["101", "202"])
        result = self.collect(RuntimeError("SSH"), history=cache)
        self.assertIn("@cycles", self.ids(result))
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(result["jobs"][1]["state"], "stale")

    def test_historical_eta_does_not_mask_conflicting_live_samples(self):
        cache = {}
        job = dict(self.live, workload="study", resources="cpus=1", elapsed=100)
        completed = [dict(job, id=str(i), state="completed", elapsed=200) for i in range(3)]
        self.assertNotIn("@cycles", self.ids(self.collect(completed + [job], history=cache)))

        result = self.collect(completed + [dict(job, done=72)], history=cache)
        live = next(row for row in result["jobs"] if row["id"] == NEW["id"])
        self.assertEqual(live["etaSource"], "history")
        self.assertIn("@cycles", self.ids(result))

    def test_config_rejects_unverifiable_bindings(self):
        base = self.bindings["cycles"]
        for changes in (dict(host="foreign"), dict(project=""), dict(total=True), dict(offset=-120),
                        dict(offset=0.5), dict(attempts=[]), dict(attempts=[NEW, NEW]),
                        dict(attempts=[dict(NEW, id="@group")]), dict(attempts=[dict(NEW, submitted=True)])):
            with self.subTest(changes=changes):
                self.write_config(dict(cycles=dict(base, **changes)))
                with self.assertRaisesRegex(ConfigError, r"summaries\[0\]\.bindings"):
                    load_config(self.config)
