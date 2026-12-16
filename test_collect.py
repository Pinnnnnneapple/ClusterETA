import json
import os
from pathlib import Path
import tempfile
import unittest
import time
from unittest.mock import patch
import collect
import progress
import sources


class TestIntegration(unittest.TestCase):
    def test_outage_and_recovery(self):
        conf = dict(hosts=[dict(name=k, target=k, scheduler="lsf") for k in ("a", "b")])
        db = {}
        def live(h):
            return [dict(id="1", name="job", state="running")]
        def failed(h):
            if h["name"] == "a":
                raise RuntimeError("SSH")
            return live(h)
        self.assertEqual(len(collect.snapshot(conf, db, live)["jobs"]), 2)
        r = collect.snapshot(conf, db, failed)
        self.assertEqual([x["state"] for x in r["jobs"]], ["stale", "running"])
        self.assertIsNone(r["jobs"][0]["eta"])
        self.assertEqual(len(r["errors"]), 1)
        self.assertEqual(collect.snapshot(conf, db, lambda h: [])["jobs"], [])

    def test_remote(self):
        with self.assertRaises(ValueError):
            collect.remote({"target":"-oProxyCommand=bad"})
        with patch("subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b"Loading modules...\nHPC_RESULT=[]\n"
            self.assertEqual(collect.remote(dict(target="example",scheduler="pbs")), [])
            compile(run.call_args.kwargs["input"], "<remote>", "exec")

    def test_reporting(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"HOME":d}):
            progress.report(2, 5, "demo", "123[1]")
            job = dict(id="123[1]",state="running",start_hint=str(time.time()-20))
            self.assertEqual(sources.supplement([job], {})[0]["done"],2)
            j = dict(id="123[1]",state="running",start_hint=str(time.time()+50))
            self.assertNotIn("done",sources.supplement([j], {})[0])
            with self.assertRaises(ValueError):
                progress.report(11, 10, identifier="1")
            cp = Path(d)/"checkpoint.json"
            cp.write_text(json.dumps(dict(generation=3, scores=[1,2])))
            cfg=dict(campaigns=[dict(name="test",size=10,generations=5,run="a",path=str(cp))])
            self.assertEqual(sources.supplement([],cfg)[0]["done"],22)

    def test_cycle_gaps_and_range(self):
        keys = [str(i) for i in range(10)]
        spec = dict(name="job",group="g",stamps=keys,folder="/example")
        row = dict(id="42",name="job",state="running",start_hint="1")
        with patch("os.listdir",return_value=keys), patch("sources.small",side_effect=FileNotFoundError):
            sources.cycles([row],dict(cycles={"42":spec}))
        self.assertNotIn("done",row)
        row.update(receipts=[0,600,1200,1800], done=4,total=10,eta_spread=[3000,3300])
        collect.receipt_forecast(row,2000)
        self.assertEqual(row["eta"],3400)
        self.assertNotIn("eta_spread",row)
        row.update(receipts=[0,600,1200,1800])
        collect.receipt_forecast(row,4000)
        self.assertEqual(row["state"],"stalled")
        self.assertNotIn("eta",row)

    def test_local_project_label(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"report.json"
            path.write_text(json.dumps(dict(checked_bjt="2026-01-01 11:30:20 BJT",
                                            case=dict(completed=5,total=5,state="verified"))))
            config = dict(hosts=[dict(name="lab",target="login",scheduler="pbs")],
                          summaries=[dict(name="Study",file=str(path))])
            result = collect.snapshot(config,{},lambda _:[])
            self.assertEqual(result["errors"],[])
            self.assertEqual(result["jobs"][0]["project"],"Study")
