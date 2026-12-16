"""Offline checks for the shared settings and portable collector entry point."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collect
import settings


def example_host(**options):
    return dict(name="集群", target="user@login.example", scheduler="slurm", **options)


class SettingsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Path(directory.name) / "config.json"

    def write(self, config):
        self.config.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8-sig")

    def test_data_dir_uses_legacy_default_and_override(self):
        with patch.dict(os.environ):
            os.environ.pop("HPC_DATA", None)
            self.assertEqual(settings.data_dir(), Path.home() / "Projects" / "HPCMonitorData")
            os.environ["HPC_DATA"] = str(self.config.parent)
            self.assertEqual(settings.data_dir(), self.config.parent)

    def test_config_resolves_only_local_paths(self):
        wrf = {"22": "~/remote/wrf"}
        campaigns = [dict(name="实验", path="remote/checkpoint.json", size=2, generations=3, run=4)]
        cycles = {"22": dict(name="实验", group="试验", folder="/remote/results", stamps=["01", "02"])}
        projects = [dict(prefix="model", project="项目", purposes={"model_run": "模拟"})]
        self.write(dict(
            hosts=[example_host(identity="ssh/key", wrf=wrf, campaigns=campaigns, cycles=cycles,
                                projects=projects, plugins=[])],
            summaries=[dict(name="报告", file="reports/最新.json"),
                       dict(name="绝对路径", file=str(self.config.parent / "absolute.json"))],
        ))
        config = settings.load_config(self.config)
        host, = config["hosts"]
        self.assertEqual(host["identity"], str(self.config.parent / "ssh" / "key"))
        self.assertEqual((host["wrf"], host["campaigns"], host["cycles"]), (wrf, campaigns, cycles))
        self.assertEqual(host["projects"], projects)
        self.assertEqual(host["plugins"], [])
        self.assertEqual(config["summaries"][0]["file"],
                         str(self.config.parent / "reports" / "最新.json"))
        self.assertEqual(config["summaries"][1]["file"], str(self.config.parent / "absolute.json"))

    def test_validation_errors_identify_fields_without_exposing_private_values(self):
        bad_input = {
            "target": "-oProxyCommand=private-value",
            "scheduler": "private-value",
            "identity": {"private-value": 1},
            "plugins": ["private-value"],
            "projects": [{"prefix": "private-value"}],
            "workloads": ["private-value"],
            "retryUnits": {"private-value": []},
            "cycles": {"private-value": {"name": "a", "group": "g", "folder": "folder",
                                         "stamps": ["../private-value"]}},
            "campaigns": [{"name": "private-value", "path": "folder", "size": True}],
        }
        for key, value in bad_input.items():
            with self.subTest(key=key):
                self.write(dict(hosts=[dict(example_host(), **{key: value})]))
                with self.assertRaisesRegex(ValueError, key) as error:
                    settings.load_config(self.config)
                self.assertNotIn("private-value", str(error.exception))
        self.write(dict(hosts=[example_host(), example_host()]))
        with self.assertRaisesRegex(ValueError, "unique"):
            settings.load_config(self.config)


class CollectorTests(unittest.TestCase):
    def test_remote_passes_plugins_in_one_connection(self):
        with patch.object(collect, "ssh_executable", return_value="offline-ssh"), \
                patch.object(subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b"Banner\r\nHPC_RESULT=[]\r\n"
            rows = collect.remote(example_host(plugins=["progress"]))
            self.assertEqual(rows, [])
            run.assert_called_once()
            command, = run.call_args.args
            self.assertEqual(command[0], "offline-ssh")
            self.assertEqual(command[-2:], ["user@login.example", "python3 -B -"])
            script = run.call_args.kwargs["input"].decode("utf-8")
            compile(script, "<remote>", "exec")
            self.assertIn('"plugins": ["progress"]', script)
            self.assertIn("apply_plugins(probe(cfg), cfg)", script)

    def test_main_writes_snapshot_and_history_using_hpc_data(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HPC_DATA": directory}):
            data = Path(directory)
            cfg = {"hosts": [example_host()]}
            (data / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            with patch.object(collect, "snapshot") as snapshot:
                snapshot.return_value = dict(updated=1, jobs=[dict(name="作业")], errors=[])
                self.assertEqual(collect.main(), snapshot.return_value)
            self.assertEqual(snapshot.call_args.args[0], cfg)
            for name, expected in (("snapshot.json", snapshot.return_value), ("history-v1.json", {})):
                self.assertEqual(json.loads((data / name).read_text(encoding="utf-8")), expected)

    def test_collection_lock_blocks_another_process_and_can_be_reacquired(self):
        child = (
            "from pathlib import Path\n"
            "from collect import collection_lock\n"
            "import sys\n"
            "try:\n"
            "    with collection_lock(Path(sys.argv[1])):\n"
            "        pass\n"
            "except BlockingIOError:\n"
            "    sys.exit(23)\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lock"
            args = [sys.executable, "-B", "-c", child, str(path)]
            with collect.collection_lock(path):
                blocked = subprocess.run(args, cwd=collect.ROOT, capture_output=True, timeout=10)
            acquired = subprocess.run(args, cwd=collect.ROOT, capture_output=True, timeout=10)
        self.assertEqual(blocked.returncode, 23, blocked.stderr)
        self.assertEqual(acquired.returncode, 0, acquired.stderr)
