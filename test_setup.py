import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import setup_host as setup


class OnboardingTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.config = self.root / "data" / "config.json"
        env = patch.dict(os.environ, {"HPC_DATA":str(self.config.parent)})
        env.start()
        self.addCleanup(env.stop)
        ssh = patch("collect.ssh_executable", return_value="ssh")
        ssh.start()
        self.addCleanup(ssh.stop)
        self.req = dict(action="save",target="student@lab",scheduler="auto")
        self.ok = subprocess.CompletedProcess([],0,b"Modules loaded\nCLUSTERETA_CHECK=slurm\n",b"")

    def test_first_open_never_connects_or_writes(self):
        with patch.object(setup,"aliases",return_value=["demo"]), patch("subprocess.run") as run:
            result = setup.handle(dict(action="list"))
            self.assertEqual(result,dict(status="ok",hosts=[],aliases=["demo"]))
            run.assert_not_called()
            self.assertFalse(self.config.parent.exists())

    def test_aliases_are_inert(self):
        ssh = self.root / ".ssh"
        ssh.mkdir()
        (ssh/"config").write_text("Host * !skip lab*\nHost lab cluster\nMatch exec 'echo no'\nHost=second # note\n")
        with patch.object(Path,"home",return_value=self.root):
            self.assertEqual(setup.aliases(),["cluster","lab","second"])

    def test_bad_input_never_connects(self):
        with patch("subprocess.run") as run:
            for fields in [dict(target="-oName=value"),dict(target="a b"),dict(target="a@b@c"),
                           dict(pattern="*",file="../outside",marker="Step"),dict(scheduler="other")]:
                self.assertEqual(setup.handle(dict(self.req,**fields))["status"],"invalid")
            run.assert_not_called()
            self.assertFalse(self.config.exists())

    def test_ssh_only_sees_selected_scheduler(self):
        with patch("subprocess.run",return_value=self.ok) as run:
            self.assertEqual(setup.handle(dict(self.req,name="private-label"))["status"],"ok")
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[-2:],["student@lab","python3 -B -"])
            self.assertIn("-oStrictHostKeyChecking=yes",cmd)
            script = run.call_args.kwargs["input"]
            self.assertNotIn(b"private-label",script)
            compile(script,"remote","exec")
            self.assertEqual(json.loads(self.config.read_text())["hosts"][0]["scheduler"],"slurm")
            self.assertEqual(setup.handle(self.req)["status"],"exists")
            run.assert_called_once()

    def test_failed_check_no_write(self):
        for code, line, expected in [(255,"","ssh"),(0,"unsupported","unsupported"),
                                     (0,"ambiguous","ambiguous"),(0,"unknown","queue"),
                                     (0,"slurm\nCLUSTERETA_CHECK=pbs","queue")]:
            proc = subprocess.CompletedProcess([],code,("CLUSTERETA_CHECK="+line).encode(),b"private")
            with patch("subprocess.run",return_value=proc):
                self.assertEqual(setup.handle(self.req), dict(status=expected))
                self.assertFalse(self.config.exists())

    def test_existing_rules_retained(self):
        self.config.parent.mkdir()
        h = dict(name="Original",target="lab",scheduler="slurm",identity="keys/local",
                 projects=[dict(prefix="sim",project="Study")],extra=True)
        raw = dict(hosts=[h],other_key="keep")
        self.config.write_text(json.dumps(raw))
        with patch.object(setup,"check_host",return_value="slurm"):
            self.assertEqual(setup.handle(self.req)["status"],"ok")
            saved = json.loads(self.config.read_text())
            self.assertEqual(saved["hosts"][0],h)
            self.assertEqual(saved["other_key"],"keep")
            req = dict(self.req,existing="Original",file="run.log",pattern="train*",marker="Step")
            self.assertEqual(setup.handle(req)["status"],"ok")
            edited = json.loads(self.config.read_text())["hosts"][0]
            self.assertEqual(edited.pop("logRule")["file"],"run.log")
            self.assertEqual(edited,h)
            self.assertNotIn("identity",setup.handle({"action":"list"})["hosts"][0])

    def test_offline_rule_edit(self):
        self.config.parent.mkdir()
        host = dict(name="Lab", target="lab", scheduler="pbs")
        self.config.write_text(json.dumps(dict(hosts=[host])))
        with patch.object(setup,"check_host",return_value="ssh") as check:
            req = dict(action="save",existing="Lab")
            self.assertEqual(setup.handle(dict(req,file="run.log",pattern="*",marker="Step"))["status"],"ok")
            self.assertEqual(setup.handle(req)["status"],"ok")
            check.assert_not_called()
        self.assertEqual(json.loads(self.config.read_text())["hosts"],[host])

    def test_racing_change_is_preserved(self):
        self.config.parent.mkdir()
        self.config.write_text(json.dumps(dict(hosts=[dict(name="other",target="o",scheduler="pbs")])))
        def change(host):
            self.config.write_text("concurrent")
            return "slurm"
        with patch.object(setup,"check_host",side_effect=change):
            self.assertEqual(setup.handle(self.req)["status"],"busy")
            self.assertEqual(self.config.read_text(),"concurrent")
