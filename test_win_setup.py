import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import collect
import setup_host

try:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QDialog
except ImportError:
    QApplication = None
else:
    from win_setup import SetupDialog


class WindowsSSHTests(unittest.TestCase):
    def test_selected_identity_is_one_argument_and_only_path_is_saved(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            key = root / "研究 key"
            key.write_text("synthetic key contents", encoding="utf-8")
            config = root / "data" / "config.json"
            request = dict(action="save", target="student@cluster", identity=str(key))
            probe = subprocess.CompletedProcess([], 0, b"CLUSTERETA_CHECK=slurm\n", b"")
            with (patch.object(setup_host, "data_dir", return_value=config.parent),
                  patch.object(collect, "ssh_executable", return_value="ssh.exe"),
                  patch("subprocess.run", return_value=probe) as run):
                self.assertEqual(setup_host.handle(request), {"status": "ok", "scheduler": "slurm"})
            argv = run.call_args.args[0]
            self.assertEqual(argv[argv.index("-i") + 1:], [str(key), "student@cluster", "python3 -B -"])
            self.assertNotIn(str(key).encode(), run.call_args.kwargs["input"])
            raw = config.read_text(encoding="utf-8")
            self.assertNotIn("synthetic key contents", raw)
            self.assertEqual(json.loads(raw)["hosts"][0]["identity"], str(key))

    def test_invalid_identity_does_not_connect_or_save(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = root / "data"
            with patch.object(setup_host, "data_dir", return_value=data), patch.object(setup_host, "check_host") as check:
                for identity in ("relative", str(root), str(root / "missing"), "invalid\x00"):
                    with self.subTest(identity=identity):
                        self.assertEqual(setup_host.handle(dict(action="save", target="lab", identity=identity)),
                                         {"status": "identity"})
                check.assert_not_called()
                self.assertFalse(data.exists())

    def test_windows_background_ssh_uses_strict_verification_and_no_console(self):
        host = dict(target="lab", scheduler="slurm")
        probe = subprocess.CompletedProcess([], 0, b"CLUSTERETA_CHECK=slurm\n", b"")
        snapshot = subprocess.CompletedProcess([], 0, b"HPC_RESULT=[]\n", b"")
        with (patch.object(collect, "os", SimpleNamespace(name="nt")),
              patch.object(collect, "ssh_executable", return_value="system-ssh.exe"),
              patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True),
              patch("subprocess.run", side_effect=[probe, snapshot]) as run):
            self.assertEqual(setup_host.check_host(host), "slurm")
            self.assertEqual(collect.remote(host), [])
        for call in run.call_args_list:
            argv = call.args[0]
            self.assertIn("-oBatchMode=yes", argv)
            self.assertIn("-oStrictHostKeyChecking=yes", argv)
            self.assertIn("-oPermitLocalCommand=no", argv)
            self.assertIn("-oVerifyHostKeyDNS=no", argv)
            self.assertEqual(call.kwargs["creationflags"], 0x08000000)

    def test_windows_requires_native_client_and_reports_missing_client(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            system = root / "Windows"
            native = system / "System32" / "OpenSSH" / "ssh.exe"
            other = root / "other" / "ssh.exe"
            other.parent.mkdir()
            other.touch()
            windows = SimpleNamespace(name="nt", environ={"SystemRoot": str(system)},
                                      get_exec_path=lambda: [str(other.parent)])
            with patch.object(collect, "os", windows), patch.object(setup_host, "os", windows):
                self.assertEqual(setup_host.check_host(dict(target="lab", scheduler="slurm")), "missingSSH")
                native.parent.mkdir(parents=True)
                native.touch()
                self.assertEqual(collect.ssh_executable(), str(native))

    def test_fingerprint_command_asks_in_visible_console_and_only_runs_exit(self):
        identity = r"C:\Keys\研究 key"
        with (patch.object(collect, "ssh_executable", return_value="system-ssh.exe"),
              patch.object(subprocess, "CREATE_NEW_CONSOLE", 0x10, create=True),
              patch("subprocess.Popen") as popen):
            setup_host.launch_fingerprint_terminal("student@lab", identity)
            with self.assertRaises(ValueError):
                setup_host.launch_fingerprint_terminal("-oBadOption", identity)
        popen.assert_called_once()
        argv = popen.call_args.args[0]
        self.assertIsInstance(argv, list)
        self.assertEqual(argv[-4:], ["-i", identity, "student@lab", "exit"])
        for option in ("-oStrictHostKeyChecking=ask", "-oVerifyHostKeyDNS=no",
                       "-oUpdateHostKeys=no", "-oPermitLocalCommand=no", "-oBatchMode=no"):
            self.assertIn(option, argv)
        self.assertEqual(popen.call_args.kwargs, {"creationflags": 0x10, "shell": False})


@unittest.skipUnless(QApplication is not None, "PySide6 Essentials not installed")
class WindowsDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, {"QT_QPA_PLATFORM": os.environ.get("QT_QPA_PLATFORM", "offscreen")}):
            cls.app = QApplication.instance() or QApplication([])

    def test_demo_returns_rejected_and_never_calls_save(self):
        listing = {"status": "ok", "aliases": ["cluster"], "hosts": []}
        with patch.object(setup_host, "request", return_value=listing) as request:
            dialog = SetupDialog(None, True)
            self.assertIn("离线演示", dialog.demo.text())
            self.assertEqual(dialog.server.currentText(), "")
            self.assertEqual(dialog.server.itemText(0), "cluster")
            self.assertEqual(dialog.scheduler.currentData(), "auto")
            QTimer.singleShot(0, dialog.demo.click)
            self.assertEqual(dialog.exec(), QDialog.DialogCode.Rejected)
            self.assertTrue(dialog.demo_requested)
            request.assert_called_once_with({"action": "list"})

    def test_test_and_save_keeps_event_loop_free_and_accepts(self):
        release = threading.Event()
        main_thread = threading.get_ident()
        requests, worker_threads, active_dialog = [], [], []

        def request(payload):
            if payload["action"] == "list":
                return {"status": "ok", "aliases": [], "hosts": []}
            requests.append(payload)
            worker_threads.append(threading.get_ident())
            return {"status": "ok" if release.wait(2) else "busy"}

        with patch.object(setup_host, "request", side_effect=request):
            dialog = SetupDialog(None, False)
            dialog.server.setEditText("login.example.edu")
            dialog.username.setText("student")
            dialog.identity.setText(r"C:\Keys\研究 key")

            def click():
                dialog.save.click()
                dialog.reject()
                active_dialog.append(dialog.isVisible() and not dialog.save.isEnabled())
                QTimer.singleShot(0, release.set)

            timer = QTimer(dialog)
            timer.setSingleShot(True)
            timer.timeout.connect(dialog.reject)
            timer.start(4000)
            QTimer.singleShot(0, click)
            self.assertEqual(dialog.exec(), QDialog.DialogCode.Accepted)
            timer.stop()
        self.assertEqual(active_dialog, [True])
        self.assertNotEqual(worker_threads, [main_thread])
        self.assertFalse(dialog.demo_requested)
        self.assertEqual(requests, [dict(action="save", existing="", target="student@login.example.edu",
                                        identity=r"C:\Keys\研究 key", scheduler="auto", pattern="", file="", marker="")])

    def test_saved_connection_edits_progress_only(self):
        listing = {"status": "ok", "aliases": [], "hosts": [
            dict(name="Saved", target="student@lab", scheduler="pbs", pattern="train*", file="run.log", marker="Step")]}
        with patch.object(setup_host, "request", side_effect=[listing, {"status": "ok"}]) as request:
            dialog = SetupDialog(None, False)
            dialog.saved.setCurrentIndex(1)
            self.assertFalse(dialog.server.isEnabled())
            self.assertTrue(dialog.advanced_button.isChecked())
            self.assertEqual(dialog.rule_fields["file"].text(), "run.log")
            dialog.rule_fields["file"].setText("new.log")
            timer = QTimer(dialog)
            timer.setSingleShot(True)
            timer.timeout.connect(dialog.reject)
            timer.start(4000)
            QTimer.singleShot(0, dialog.save.click)
            self.assertEqual(dialog.exec(), QDialog.DialogCode.Accepted)
            timer.stop()
        self.assertEqual(request.call_args.args[0], dict(action="save", existing="Saved", pattern="train*",
                                                       file="new.log", marker="Step"))


if __name__ == "__main__":
    unittest.main()
