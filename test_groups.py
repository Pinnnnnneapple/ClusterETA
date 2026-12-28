import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collect
from predict import FRESH_SECONDS
from settings import ConfigError, load_config


def host(scheduler="slurm", **fields):
    return dict(name="lab", target="ssh-alias", scheduler=scheduler, **fields)


def job(identifier, name="run-worker", state="running", **fields):
    return dict(id=identifier, name=name, state=state, **fields)


class GroupsTest(unittest.TestCase):
    def setUp(self):
        self.db = {}

    def poll(self, spec, rows, now=10_000):
        with patch("collect.time.time", return_value=now):
            snapshot = collect.snapshot(dict(hosts=[spec]), self.db, lambda _: rows)
        self.assertEqual(snapshot["errors"], [])
        return {row["id"]: row for row in snapshot["jobs"]}

    def test_observed_terminal_members_do_not_imply_acceptance(self):
        spec = host(groups=[dict(name="Trial", jobIds=["1", "2"], controllerIds=["3"])])
        for result in ("completed", "failed"):
            rows = self.poll(spec, [job("1", state="completed"), job("2", state=result),
                                    job("3", state="completed")])
            self.assertEqual(rows["@group:Trial"]["state"], "ended")
            self.assertNotIn("notifyTerminalVerified", rows["@group:Trial"])
            self.assertEqual(rows["2"]["state"], result)
        self.assertEqual(self.poll(spec, [job("3", state="failed")])["@group:Trial"]["state"], "unknown")
        rows = self.poll(host(), [job("22_1", state="failed"), job("22_2", state="completed")])
        self.assertEqual(rows["@array:22"]["state"], "ended")

    def test_array_children_keep_their_exact_ids_and_states(self):
        for scheduler, base, workers, aggregate in (
            ("slurm", "123", ["123_0", "123_12"], "123_[1-9:2]"),
            ("lsf", "123@alpha", ["123[1]@alpha", "123[12]@alpha"], "123[2-9]@alpha"),
            ("pbs", "123.server@alpha", ["123[1].server@alpha", "123[12].server@alpha"], "123[].server@alpha"),
        ):
            with self.subTest(scheduler=scheduler):
                parent_id = "@array:" + base
                entries = self.poll(host(scheduler), [job(workers[0], state="failed"),
                                                       job(workers[1]), job(aggregate, state="queued")])
                self.assertEqual(set(entries), {*workers, aggregate, parent_id})
                self.assertEqual(entries[parent_id]["role"], "group")
                self.assertNotIn("total", entries[parent_id])
                self.assertNotIn("done", entries[parent_id])
                self.assertNotIn("eta", entries[parent_id])
                self.assertEqual(entries[workers[0]]["state"], "failed")
                self.assertEqual(entries[workers[0]]["unitIndex"], 0 if scheduler == "slurm" else 1)
                self.assertEqual(entries[workers[1]]["unitIndex"], 12)
                self.assertEqual(entries[workers[1]]["parentId"], parent_id)
                self.assertNotIn("parentId", entries[aggregate])
                entries = self.poll(host(scheduler), [job(workers[1])])
                self.assertEqual(list(entries), [workers[1]])

    def test_array_group_is_host_scoped_and_survives_ssh_outage_as_stale(self):
        beta = dict(host(), name="other", target="other")
        config = dict(hosts=[host(), beta])

        def live(_):
            return [job("123_1"), job("123_2", state="failed")]

        self.assertEqual(len(collect.snapshot(config, self.db, live)["jobs"]), 6)

        def outage(spec):
            if spec["name"] == "lab":
                raise RuntimeError("SSH")
            return live(spec)

        result = collect.snapshot(config, self.db, outage)
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual({row["state"] for row in result["jobs"] if row["host"] == "lab"}, {"stale"})
        for row in result["jobs"]:
            if not row["id"].startswith("@"):
                self.assertEqual(row["parentId"], "@array:123")
            if row["host"] == "lab":
                self.assertIsNone(row["eta"])
        self.assertEqual(collect.snapshot(config, self.db, lambda _: [])["jobs"], [])

    def test_controller_failure_and_remote_campaign_evidence(self):
        spec = host(campaigns=[dict(name="study")], groups=[
            dict(name="Batch", campaign="study", members=["run-worker"], controllers=["batch-controller"]),
        ])
        for now in (10_000, 12_000, 14_000):
            rows = self.poll(spec, [
                job("@study", "study", done=16, total=50, progress=0.5, accepted=15, generation=2,
                    generations=5, generationSize=10, generationDone=6, stamp=9600, eta=28),
                job("123_4", parentId="@study", role="worker", unitIndex=4),
                job("200", "batch-controller-202612", "failed", done=1, total=4, eta=80, stamp=9900),
                job("201", "batch-controller2"),
            ], now)
            self.assertEqual(len(rows), 4)
            self.assertEqual(rows["200"]["state"], "failed")
            self.assertEqual(rows["200"]["parentId"], "@study")
            self.assertEqual(rows["200"]["role"], "controller")
            self.assertFalse({"done", "total", "progress", "eta"} & rows["200"].keys())
            self.assertNotIn("parentId", rows["201"])
            self.assertEqual(rows["123_4"]["unitIndex"], 4)
            self.assertEqual(rows["@study"]["role"], "group")
            self.assertEqual(rows["@study"]["state"], "running")
            self.assertEqual(rows["@study"]["progress"], .32)
            self.assertEqual([rows["@study"][key] for key in
                              ("accepted", "generation", "generations", "generationSize", "generationDone")],
                             [15, 2, 5, 10, 6])
            self.assertNotIn("eta", rows["@study"])

    def test_ambiguity_does_not_invent_links(self):
        spec = host(groups=[dict(name="one", members=["run"], controllerIds=["22"]),
                            dict(name="two", jobIds=["23"], members=["task"])],
                    projects=[dict(project="project-a", prefix="alpha"),
                              dict(project="project-b", prefix="beta")])
        rows = self.poll(spec, [job("22"), job("23"), job("23"), job("123_1", "alpha-worker"),
                                job("123_2", "beta-worker"), job("124_01", "same"),
                                job("124_1", "same"), job("24", "runner")])
        self.assertFalse(any("parentId" in row or row.get("role") == "group" for row in rows.values()))

    def test_explicit_selectors_do_not_join_different_projects(self):
        spec = host(groups=[dict(name="one", members=["alpha", "beta"])],
                    projects=[dict(project="a", prefix="alpha"), dict(project="b", prefix="beta")])
        rows = self.poll(spec, [job("22", "alpha-worker"), job("23", "beta-worker")])
        self.assertEqual(set(rows), {"22", "23"})
        self.assertTrue(all("parentId" not in row for row in rows.values()))

    def test_lsf_array_prefix_and_cluster_suffix(self):
        spec = host("lsf", groups=[dict(name="one", members=["run-worker"])])
        rows = self.poll(spec, [job("123[1]@cluster", "run-worker[1]"),
                                job("123[1]@other", "other"), job("123[2]@other", "other")])
        self.assertEqual(rows["123[1]@cluster"]["parentId"], "@group:one")
        self.assertEqual(rows["123[1]@other"]["parentId"], "@array:123@other")

    def test_wrf_child_uses_observed_rates_and_resets_after_staleness(self):
        spec = host(groups=[dict(name="one", jobIds=["20"])])

        def observe(now, done, attempt="active", stamp=None):
            return self.poll(spec, [job("20", progressBasis="wrf", done=done, total=1000,
                                        stamp=now if stamp is None else stamp, attempt=attempt)], now)["20"]

        for i in range(3):
            row = observe(10_000 + i * 100, 100 + i * 50)
        self.assertEqual(row["parentId"], "@group:one")
        self.assertEqual(row["eta"], 1600)
        self.assertNotIn("eta", observe(10_300, 300, attempt="restarted"))
        self.assertNotIn("eta", observe(10_400 + FRESH_SECONDS, 300, attempt="restarted", stamp=10_300))
        self.assertNotIn("eta", observe(10_500 + FRESH_SECONDS, 400, attempt="restarted"))
        self.assertNotIn("eta", observe(10_600 + FRESH_SECONDS, 500, attempt="restarted"))
        self.assertIn("eta", observe(10_700 + FRESH_SECONDS, 600, attempt="restarted"))

    def test_wrf_child_needs_three_readings_within_the_freshness_window(self):
        spec = host(groups=[dict(name="one", jobIds=["20"])])
        for now, done in ((10_000, 100), (11_700, 200), (13_400, 300)):
            rows = self.poll(spec, [job("20", progressBasis="wrf", done=done, total=1000,
                                        stamp=now, attempt="active")], now)
            self.assertNotIn("eta", rows["20"])
        rows = self.poll(spec, [job("20", progressBasis="wrf", done=310, total=1000,
                                    stamp=13_500, attempt="active")], 13_500)
        self.assertIn("eta", rows["20"])

    def test_config_keeps_legacy_and_validates_receipt_layout_and_groups(self):
        campaign = dict(name="study", path="remote.json", size=10, generations=20, run=5)
        spec = host(campaigns=[campaign], groups=[dict(name="batch", campaign="study", controllerIds=["2"])])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"

            def read(fields):
                path.write_text(json.dumps(dict(hosts=[dict(spec, **fields)])), encoding="utf-8")
                return load_config(path)["hosts"][0]

            self.assertEqual(read({}), spec)
            receipts = {k: v for k, v in campaign.items() if k != "run"}
            receipts.update(receiptLayout="generation-v1", runId="0001")
            self.assertEqual(read(dict(campaigns=[receipts]))["campaigns"][0]["runId"], "0001")
            for fields in (dict(groups=[dict(name="bad", members="run")]),
                           dict(groups=[dict(name="bad", campaign="missing")]),
                           dict(groups=[dict(name="bad", controllers=["A", "a"])]),
                           dict(campaigns=[dict(receipts, receiptLayout="unknown")]),
                           dict(campaigns=[dict(receipts, runId=1)]),
                           dict(campaigns=[dict(receipts, size=100, generations=100)])):
                with self.subTest(fields=fields), self.assertRaises(ConfigError):
                    read(fields)
