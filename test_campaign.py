import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import probe
import sources


class GenerationCampaignTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.checkpoint = self.root / "checkpoint.json"
        self.now = int(time.time())
        self.campaign = dict(name="Experiment", path=str(self.checkpoint), size=2, generations=3,
                             receiptLayout="generation-v1", runId="current-run")
        self.config = dict(scheduler="lsf", campaigns=[self.campaign], plugins=["campaigns", "wrf"])
        self.context = dict(run="current-run", manifest_sha="a" * 64, state_sha="c" * 64)

        old_materialized = self.materialize(1, 11)
        old, old_sha = self.intent(1, "wrf", 1, [1, 2], old_materialized)
        self.write(old.parents[1] / "wrf.accepted.json",
                   {str(index): self.score(old, old_sha, index=index, job=12, attempt=1,
                                           materialized=old_materialized)
                    for index in (1, 2)})
        materialized = self.materialize(2, 20)
        older, older_sha = self.intent(2, "wrf", 1, [1, 2], materialized)
        accepted = self.score(older, older_sha, index=1, job=30, attempt=1, materialized=materialized)
        self.current, self.current_sha = self.intent(2, "wrf", 2, [2], materialized)
        self.state = dict(self.context, generation=2, stage="wrf", attempt=2, indices=[2],
                          phase="running", job=31, name="unit_g2_wrf", accepted={"1": accepted},
                          materialized=materialized)
        self.write(self.checkpoint, self.state)
        self.work = self.current / "p02" / "wrf-attempt-example" / "wrf"
        self.work.mkdir(parents=True)
        (self.work / "namelist.input").write_text(
            "&time_control\nstart_year=2026, start_month=1, start_day=1, run_hours=2,\n/\n")
        self.log = self.work / "rsl.out.0000"
        self.timing(0, self.now - 1)

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(value, allow_nan=False, sort_keys=True).encode() + b"\n"
        path.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    def intent(self, generation, stage, attempt, indices, materialized=None, state_sha=None):
        directory = self.root / ("g%02d" % generation) / stage / ("attempt%02d" % attempt)
        context = dict(self.context, state_sha="b" * 64) if generation == 1 else self.context
        if state_sha is not None:
            context = dict(context, state_sha=state_sha)
        data = dict(context, generation=generation, stage=stage, attempt=attempt, indices=indices,
                    materialized=materialized or {})
        return directory, self.write(directory / (stage + ".intent.json"), data)

    def materialize(self, generation, job, state_sha=None):
        mat_dir, mat_sha = self.intent(generation, "materialize", 1, [1, 2], state_sha=state_sha)
        materialized = {}
        for index in (1, 2):
            path = mat_dir / ("p%02d" % index)
            qc = {"pass": True, "generation": generation, "particle": index, "wrfinput_sha256": "f" * 64}
            done = dict(job=job, particle=index, intent_sha=mat_sha, input_sha=qc["wrfinput_sha256"],
                        qc_sha=self.write(path / "qc.json", qc))
            materialized[str(index)] = dict(attempt=1, job=job, intent_sha=mat_sha,
                                            input_sha=done["input_sha"], qc_sha=done["qc_sha"],
                                            done_sha=self.write(path / "materialize.done.json", done))
        return materialized

    def score(self, directory, intent_sha, index, job, attempt, materialized):
        path = directory / ("p%02d" % index)
        score = dict(J=index, job=str(job), index=str(index))
        done = dict(job=job, particle=index, intent_sha=intent_sha, J=index,
                    score_sha=self.write(path / "score.json", score),
                    materialized=materialized[str(index)])
        return dict(job=job, attempt=attempt, intent_sha=intent_sha, J=index,
                    score_sha=done["score_sha"], done_sha=self.write(path / "wrf.done.json", done))

    def timing(self, minute, stamp):
        self.log.write_text("Timing for main: time 2026-01-01_00:%02d:00 on domain 01: 1\n" % minute)
        os.utime(self.log, (stamp, stamp))

    def jobs(self, extra=()):
        return [dict(id="31[2]", name="unit_g2_wrf[2]", state="running", attempt="run-2",
                     cwd=str(self.root), _fresh_after=self.now - 300),
                dict(id="31[1]", name="unit_g2_wrf[1]", state="running", cwd=str(self.root),
                     _fresh_after=self.now - 300),
                dict(id="30[2]", name="unit_g2_wrf[2]", state="completed"),
                *extra]

    def sample(self, jobs=None):
        with patch.dict(probe.SCHEDULERS,
                        {self.config["scheduler"]: lambda _: self.jobs() if jobs is None else jobs}):
            return sources.apply_plugins(probe.probe(self.config), self.config)

    def test_verified_progress_and_scheduler_binding(self):
        self.score(self.current, self.current_sha, index=2, job=31, attempt=2,
                   materialized=self.state["materialized"])
        worker, wrong_index, older, parent = self.sample()
        self.assertEqual((worker["parentId"], worker["unitIndex"], worker["role"]), ("@Experiment", 2, "worker"))
        self.assertEqual((worker["progressBasis"], worker["done"], worker["total"], worker["stamp"]),
                         ("wrf", 0, 7200, self.now - 1))
        for job in (wrong_index, older):
            self.assertNotIn("parentId", job)
        self.assertEqual((parent["state"], parent["generation"], parent["generations"],
                          parent["generationSize"], parent["generationDone"]), ("running", 2, 3, 2, 2))
        self.assertEqual((parent["accepted"], parent["done"], parent["total"]), (3, 4, 6))

    def test_verified_wrf_seconds_feed_prediction(self):
        import predict

        history = {}
        for minute, age in ((10, 121), (20, 61), (30, 1)):
            stamp = self.now - age
            self.timing(minute, stamp)
            worker = self.sample()[0]
            worker.update(host="cluster", elapsed=300 - age)
            predict.enrich([worker], history, stamp + 1)
        self.assertGreater(worker["eta"], 0)
        self.assertEqual(worker["progress"], 0.25)

    def test_tampered_live_score_stays_out_of_total(self):
        self.score(self.current, self.current_sha, index=2, job=31, attempt=2,
                   materialized=self.state["materialized"])
        self.write(self.current / "p02" / "score.json", dict(job="31", index="2", J=21))
        parent = self.sample()[-1]
        self.assertEqual((parent["accepted"], parent["done"]), (3, 3))
        self.assertIn("待核实", parent["note"])

    def test_incomplete_history_does_not_inflate_parent(self):
        (self.root / "g01" / "wrf.accepted.json").unlink()
        rows = self.sample()
        self.assertNotIn("done", rows[-1])
        self.assertEqual(rows[0]["parentId"], "@Experiment")

    def test_prior_ledger_requires_actual_hash_bound_score(self):
        earlier = self.root / "g01" / "wrf" / "attempt01" / "p01"
        self.write(earlier / "score.json", dict(J=333, job="12", index="1"))
        self.assertNotIn("accepted", self.sample()[-1])

    def test_prior_materialization_must_match_wrf_state(self):
        materialized = self.materialize(1, 11, state_sha="f" * 64)
        old, old_sha = self.intent(1, "wrf", 1, [1, 2], materialized)
        self.write(old.parents[1] / "wrf.accepted.json",
                   {str(index): self.score(old, old_sha, index=index, job=12, attempt=1,
                                           materialized=materialized)
                    for index in (1, 2)})
        self.assertNotIn("accepted", self.sample()[-1])

    def test_failed_state_overrides_manual_pause(self):
        self.campaign["paused"] = True
        self.state["phase"] = "failed"
        self.write(self.checkpoint, self.state)
        self.assertEqual(self.sample()[-1]["state"], "failed")

    def test_finished_requires_all_current_scores_to_be_accepted(self):
        self.state.update(phase="finished", stop_reason="configured_criterion")
        self.write(self.checkpoint, self.state)
        self.assertEqual(self.sample()[-1]["state"], "unknown")
        self.state["accepted"]["2"] = self.score(
            self.current, self.current_sha, index=2, job=31, attempt=2,
            materialized=self.state["materialized"])
        self.write(self.checkpoint, self.state)
        parent = self.sample()[-1]
        self.assertEqual((parent["state"], parent["accepted"], parent["total"]),
                         ("completed", 4, 6))
        self.assertIn("科研验收另行核实", parent["note"])

    def test_wrong_run_never_falls_back_to_legacy(self):
        self.campaign.update(run="legacy-label", runId="wrong-run")
        rows = self.sample()
        self.assertNotIn("done", rows[-1])
        self.assertNotIn("parentId", rows[0])

    def test_checkpoint_intent_mismatch_and_wrong_name(self):
        jobs = self.jobs()
        jobs[0]["name"] = "wrong_name"
        rows = self.sample(jobs)
        self.assertNotIn("parentId", rows[0])
        self.assertEqual(rows[-1]["state"], "unknown")
        self.state["state_sha"] = "0" * 64
        self.write(self.checkpoint, self.state)
        rows = self.sample()
        self.assertNotIn("parentId", rows[0])
        self.assertNotIn("done", rows[-1])

    def test_pbs_and_slurm_exact_scheduler_elements(self):
        for scheduler, job_id in (("pbs", "31[2].cluster"), ("slurm", "31_2")):
            with self.subTest(scheduler=scheduler):
                self.config["scheduler"] = scheduler
                job = self.jobs()[0]
                job["id"] = job_id
                worker, parent = self.sample([job])
                self.assertEqual(worker["parentId"], "@Experiment")
                self.assertEqual(worker["progressBasis"], "wrf")
                self.assertEqual(parent["state"], "running")

        for scheduler, valid, ambiguous in (("pbs", "31[2].cluster", "31[1].other"),
                                             ("pbs", "31[2].cluster@other", None),
                                             ("slurm", "31_2+1", None)):
            with self.subTest(scheduler=scheduler, job_id=valid, other=ambiguous):
                self.config["scheduler"] = scheduler
                job = dict(self.jobs()[0], id=valid)
                extra = [dict(self.jobs()[1], id=ambiguous)] if ambiguous else []
                worker = self.sample([job] + extra)[0]
                self.assertNotIn("parentId", worker)

    def test_two_campaigns_cannot_claim_the_same_receipt_directory(self):
        path = self.root / "another-checkpoint.json"
        self.write(path, self.state)
        self.config["campaigns"].append(dict(self.campaign, path=str(path), name="Duplicate"))
        rows = self.sample()
        self.assertNotIn("parentId", rows[0])
        for parent in rows[-2:]:
            self.assertNotIn("done", parent)

    def test_stale_symlinked_and_shared_work_are_rejected(self):
        self.timing(10, self.now - 301)
        stale = self.sample()[0]
        self.assertEqual(stale["progressBasis"], "wrf")
        self.assertNotIn("done", stale)
        self.timing(10, self.now - 1)
        other = dict(id="99[1]", name="another_job", state="running", cwd=str(self.work))
        self.assertNotIn("done", self.sample(self.jobs([other]))[0])
        self.log.rename(self.work / "other.log")
        self.log.symlink_to(self.work / "other.log")
        self.assertNotIn("done", self.sample()[0])

    def test_explicit_progress_json_takes_precedence_over_wrf(self):
        self.config["plugins"].insert(0, "progress")

        def progress(path):
            if path.name != "31[2].json":
                raise FileNotFoundError()
            return dict(id="31[2]", done=4, total=8, stamp=self.now - 1), self.now - 1

        jobs = self.jobs()
        jobs[0]["start_hint"] = str(self.now - 300)
        with patch.object(sources, "small", side_effect=progress):
            worker = self.sample(jobs)[0]
        self.assertEqual((worker["done"], worker["total"]), (4, 8))
        self.assertNotIn("progressBasis", worker)

    def test_wrf_worker_before_first_sample_skips_generic_history(self):
        import predict

        self.log.unlink()
        worker = self.sample()[0]
        worker.update(host="cluster", elapsed=30)
        self.assertEqual(worker["progressBasis"], "wrf")
        with patch.object(predict, "_estimate_from_history", return_value=900) as estimate:
            predict.enrich([worker], {}, self.now)
        estimate.assert_not_called()
        self.assertNotIn("eta", worker)

    def test_symlinked_metadata_and_snapshot_change_are_rejected(self):
        original = self.checkpoint.rename(self.root / "original.json")
        self.checkpoint.symlink_to(original)
        self.assertNotIn("done", self.sample()[-1])
        self.checkpoint.unlink()
        original.rename(self.checkpoint)
        read = sources._campaign_json

        def changed(path, budget, dirs=None):
            result = read(path, budget, dirs)
            if path == self.checkpoint:
                self.state["revision"] = self.state.get("revision", 0) + 1
                self.write(path, self.state)
            return result

        with patch.object(sources, "_campaign_json", side_effect=changed):
            rows = self.sample()
        self.assertNotIn("done", rows[-1])
        self.assertNotIn("parentId", rows[0])

    def test_combined_remote_probe_stays_python36_compatible(self):
        import ast

        root = Path(probe.__file__).parent
        script = "\n".join((root / name).read_text() for name in ("probe.py", "sources.py"))
        ast.parse(script, feature_version=(3, 6))
        scope = {}
        exec(compile(script, "<remote probe>", "exec"), scope)
        scope["SCHEDULERS"]["lsf"] = lambda _: self.jobs()
        rows = scope["apply_plugins"](scope["probe"](self.config), self.config)
        self.assertEqual(rows[0]["progressBasis"], "wrf")
        self.assertEqual(rows[-1]["accepted"], 3)


if __name__ == "__main__":
    unittest.main()
