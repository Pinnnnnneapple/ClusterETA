import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import demo
import hpcmon
import probe
import sources


class PublicTests(unittest.TestCase):
    def invoke(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(hpcmon.run(args), 0)
        return output.getvalue()

    def test_demo_is_offline(self):
        with tempfile.TemporaryDirectory() as d:
            trap = Path(d)/"do-not-create"
            with patch.dict(os.environ, {"HPC_DATA":str(trap)}), \
                 patch("subprocess.Popen", side_effect=AssertionError), \
                 patch("socket.socket", side_effect=AssertionError):
                data = json.loads(self.invoke("demo","--json"))
                self.assertTrue(data["demo"])
                self.assertEqual(data["jobs"][0]["eta"], 3300)
                self.assertIn("resolved",self.invoke("demo"))
                self.assertFalse(trap.exists())

    def test_initial_setup_and_cached_status(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"HPC_DATA":d}), \
                patch("subprocess.Popen", side_effect=AssertionError):
            cmd = ("init","--name","Test","--target","lab-alias","--scheduler","slurm")
            self.invoke(*cmd)
            path = Path(d)/"config.json"
            original = path.read_bytes()
            with self.assertRaises(FileExistsError):
                self.invoke(*cmd)
            self.assertEqual(original,path.read_bytes())
            self.invoke("check")
            data = demo.demo_snapshot(1000)
            (Path(d)/"snapshot.json").write_text(json.dumps(data), encoding="utf-8")
            self.assertIn("stale", self.invoke("list"))
            job = json.loads(self.invoke("status","1042","--host","Aurora","--json"))
            self.assertEqual(len(job["jobs"]),1)

    def test_plugin_selection(self):
        import settings
        self.assertEqual(set(probe.SCHEDULERS), settings.SCHEDULERS)
        self.assertEqual(set(sources.PLUGINS), settings.PLUGINS)
        self.assertEqual(set(probe.SCHEDULERS), {"lsf","pbs","slurm"})
        self.assertEqual(set(sources.PLUGINS), {"wrf","campaigns","cycles","progress"})
        with patch.object(probe,"_lsf",return_value=[dict(id="1",state="running",cwd="/x",
                                                          _fresh_after=1)]), \
             patch.object(probe,"_wrf",side_effect=AssertionError), \
             patch.object(sources,"small",side_effect=AssertionError):
            cfg = dict(scheduler="lsf",plugins=[])
            self.assertEqual(sources.apply_plugins(probe.probe(cfg),cfg),
                             [dict(id="1",state="running",cwd="/x")])
            with self.assertRaises(ValueError):
                sources.apply_plugins([],dict(plugins=["arbitrary.module"]))

    def test_bad_data_directory_is_redacted(self):
        from settings import ConfigError, data_dir
        with patch.dict(os.environ, {"HPC_DATA":"~hidden-test-account/location"}), \
                patch.object(Path,"expanduser",side_effect=RuntimeError("hidden-test-account")):
            with self.assertRaises(ConfigError) as error:
                data_dir()
            self.assertNotIn("hidden-test-account", str(error.exception))

    def test_existing_cache(self):
        from collect import snapshot
        host = dict(name="Campus",target="alias",scheduler="lsf")
        key = json.dumps(["Campus","alias","lsf"])
        db = {key:dict(stamp=1000,rows=[dict(id="9",host="Campus",name="A",eta=400,state="running")])}
        result=snapshot(dict(hosts=[host]),db,fetch=lambda h: (_ for _ in ()).throw(OSError()))
        self.assertEqual(result["jobs"][0]["state"],"stale")
        self.assertIsNone(result["jobs"][0]["eta"])
