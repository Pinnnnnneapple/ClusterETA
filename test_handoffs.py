"""Offline scheduler and shared collector tests, including Windows."""
import unittest
from unittest.mock import patch

import probe
import sources
from test_eta import batch, scheduler, snapshot, job_map


class CycleHandoffTests(unittest.TestCase):
    def setUp(self):
        spec = dict(folder="/work/cycles", group="forecast", stamps=["a", "b"])
        self.host = scheduler(cycles={"41": dict(spec, name="run"), "42": dict(spec, name="resume")},
                              projects=[dict(prefix="r", project="example")])
        self.rows = [batch("41", "run", state="failed", submitted=100, cwd="/work",
                           start_hint="110", finished=210),
                     batch("42", "resume", submitted=100, cwd="/work", start_hint="220")]
        self.output = "41|-|-\n42|-|ended(41)\n"

    def read(self, times=(250,)):
        with patch.object(probe, "_query", return_value=self.output), \
                patch.object(sources, "_cycle_times", return_value=times), \
                patch.object(sources.time, "time", return_value=400):
            probe._cycle_dependencies(self.rows, self.host)
            rows = sources.cycles(self.rows, self.host)
            result = snapshot(self.host, rows, 400)
        self.assertFalse(result["errors"])
        self.assertNotIn("_cycleParent", str(result))
        return job_map(result)

    def test_dependency_and_receipt(self):
        rows = self.read()
        self.assertEqual(rows["41"]["recoveringBy"], "42")
        self.assertEqual(rows["42"]["recoveringFrom"], "41")

    def test_compound_dependency(self):
        self.output = self.output.replace("ended(41)", "ended(41)||ended(43)")
        self.assertNotIn("recoveringBy", self.read()["41"])

    def test_wrong_stream(self):
        self.host["cycles"]["41"]["folder"] = "/other"
        self.assertNotIn("recoveringBy", self.read()["41"])

    def test_overlapping_precision(self):
        self.rows[0].update(finished=239, _finish_lower=180)
        self.assertNotIn("recoveringBy", self.read()["41"])

    def test_old_receipt(self):
        self.assertNotIn("recoveringBy", self.read((180,))["41"])

    def test_terminal_cycle(self):
        self.rows[1].update(state="completed", finished=390)
        self.assertEqual(self.read((250, 310))["41"]["resolvedBy"], "42")

    def test_noop_wrapper(self):
        self.rows[1].update(state="completed", finished=390)
        self.assertNotIn("resolvedBy", self.read()["41"])

    def test_unavailable_query(self):
        with patch.object(probe, "_query", side_effect=probe.ProbeError("unsupported")):
            probe._cycle_dependencies(self.rows, self.host)
        self.assertNotIn("_cycleParent", self.rows[1])

    def explicit_link(self):
        failed, retry = ({k: r[k] for k in ("id", "name", "submitted")} for r in self.rows)
        failed["finishedExact"] = retry["startedExact"] = 220
        self.rows[0].update(finished=239, _finish_lower=180)
        self.rows[1].update(_start_upper=239)
        self.host["retryLinks"] = [dict(unit="part", dependency="41", cwd="/work",
                                        failed=failed, retry=retry)]

    def test_exact_handoff(self):
        self.explicit_link()
        self.assertEqual(self.read()["41"]["recoveringBy"], "42")

    def test_contradicted_attestation(self):
        self.explicit_link()
        self.output = self.output.replace("ended(41)", "ended(39)")
        self.assertNotIn("recoveringBy", self.read()["41"])

    def test_reporter_progress_within_exact_start_minute(self):
        self.explicit_link()
        for state, count, field in (("running", 1.5, "recoveringBy"), ("completed", 2, "resolvedBy")):
            with self.subTest(state=state):
                rows = [dict(r) for r in self.rows]
                rows[1].update(state=state, finished=390)
                data = dict(id="42", done=count, total=2, stamp=221)
                with patch.object(sources, "small", return_value=(data, 221)):
                    sources._progress(rows, {})
                self.assertIs(type(rows[1]["done"]), float)
                self.assertEqual(job_map(snapshot(self.host, rows, 400))["41"][field], "42")

    def test_boolean_is_not_progress(self):
        with patch.object(sources, "small", return_value=(dict(id="42", done=True, total=2, stamp=250), 250)):
            sources._progress(self.rows, {})
        self.assertNotIn("done", self.rows[1])

    def test_competing_writer_cannot_approve_noop_backup(self):
        self.explicit_link()
        self.host["cycles"]["43"] = dict(self.host["cycles"]["42"], name="rival")
        self.rows[1].update(state="completed", finished=390)
        self.rows.append(batch("43", "rival", submitted=120, start_hint="230", cwd="/work"))
        self.assertNotIn("resolvedBy", self.read((250, 310))["41"])

    def test_unrelated_compound_condition(self):
        self.host["cycles"].update({k: dict(self.host["cycles"]["41"], group="other")
                                    for k in ("44", "45")})
        self.rows.extend([batch("44", "run", state="failed"), batch("45", "run")])
        self.output += "44|-|-\n45|-|ended(44)||ended(43)\n"
        self.assertEqual(self.read()["41"]["recoveringBy"], "42")

    def test_after_earliest_possible_finish(self):
        self.rows[1].update(state="completed", finished=359, _finish_lower=300)
        self.assertNotIn("resolvedBy", self.read((250, 310))["41"])
