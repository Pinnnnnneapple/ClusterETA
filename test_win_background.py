"""Offline Windows tests for local background receipts and worker verification."""

import hashlib
import json
import os
import socket
import struct
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from unittest.mock import patch

import sources

if sys.platform == "win32":
    import psutil
    import pywintypes
    import win32api
    import win32con
    import win32file
    import win32security
    import winioctlcon

    import win_background


@unittest.skipUnless(sys.platform == "win32", "requires the Windows file and process APIs")
class WindowsBackgroundTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve(strict=True)

    @staticmethod
    def write_owned(path, body):
        security = pywintypes.SECURITY_ATTRIBUTES()
        owner = win_background._process_sid(win32api.GetCurrentProcess())
        security.SECURITY_DESCRIPTOR.SetSecurityDescriptorOwner(win32security.ConvertStringSidToSid(owner), False)
        handle = win32file.CreateFile(str(path), win32con.GENERIC_WRITE, 0, security,
                                      win32con.CREATE_ALWAYS, win32con.FILE_ATTRIBUTE_NORMAL, None)
        try:
            return win32file.WriteFile(handle, body)
        finally:
            handle.Close()

    def test_bounded_same_handle_receipts_and_missing_exit(self):
        path = self.root / "多词 receipt.json"
        self.assertEqual(self.write_owned(path, b"sample"), (0, 6))
        data, mtime = sources._owned_bytes(path, 6)
        self.assertEqual(data, b"sample")
        self.assertAlmostEqual(mtime, path.stat().st_mtime, delta=0.002)
        with self.assertRaises(ValueError):
            sources._owned_bytes(path, 5)
        with self.assertRaises(FileNotFoundError):
            sources._owned_bytes(self.root / "missing.exit", 30)
        with self.assertRaises(ValueError):
            sources._owned_bytes(self.root, 30)
        with patch.object(win_background, "_file_sid", return_value="S-1-5-18"), patch.object(
                win32file, "ReadFile", side_effect=AssertionError("unowned data was read")):
            with self.assertRaises(ValueError):
                sources._owned_bytes(path, 30)

    def test_alternate_streams_devices_and_unc_paths_are_rejected_before_open(self):
        with patch.object(win32file, "CreateFile", side_effect=AssertionError("nonlocal file was opened")):
            for path in (
                    self.root / "status.json:alternate", self.root / "NUL.txt",
                    PureWindowsPath(r"\\server\share\status.json"), PureWindowsPath(r"\\.\pipe\status")):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    win_background.owned_bytes(path, 16)

    def test_junction_ancestor_is_rejected_without_reading_target(self):
        target, link = self.root / "target", self.root / "junction"
        target.mkdir()
        link.mkdir()
        self.write_owned(target / "status.json", b"sample")
        native_target = ("\\??\\" + str(target)).encode("utf-16-le")
        display_target = str(target).encode("utf-16-le")
        names = native_target + b"\0\0" + display_target + b"\0\0"
        # IO_REPARSE_TAG_MOUNT_POINT and its substitute/print-name fields.
        record = struct.pack("<I6H", 0xA0000003, 8 + len(names), 0, 0, len(native_target),
                             len(native_target) + 2, len(display_target)) + names
        handle = win32file.CreateFile(
            str(link), win32con.GENERIC_WRITE, 0, None, win32con.OPEN_EXISTING,
            win32con.FILE_FLAG_BACKUP_SEMANTICS | win_background.FILE_FLAG_OPEN_REPARSE_POINT, None,
        )
        try:
            win32file.DeviceIoControl(handle, winioctlcon.FSCTL_SET_REPARSE_POINT, record, 0, None)
        finally:
            handle.Close()
        self.assertTrue(os.path.samefile(link / "status.json", target / "status.json"))
        with patch.object(win32file, "ReadFile", side_effect=AssertionError("junction target was read")):
            with self.assertRaises(ValueError):
                sources._owned_bytes(link / "status.json", 16)

    def test_process_native_owner_birth_and_unavailable_evidence(self):
        pid = os.getpid()
        birth, exe, argv = win_background.worker(pid)
        self.assertLessEqual(birth, time.time())
        self.assertTrue(Path(exe).is_absolute())
        self.assertTrue(argv)
        spec = {"script": "worker.py", "args": ["--unit", "a b"]}
        fake_argv = [exe, "-B", r"C:\sample\worker.py", "--unit", "a b"]
        with patch.object(win_background, "worker", return_value=(birth, r"C:\Python\python.exe", fake_argv)):
            self.assertIs(sources._background_live(pid, birth + 1, spec), True)
            self.assertIs(sources._background_live(pid, birth - 1, spec), False)
            self.assertIs(sources._background_live(pid, birth + 1, dict(spec, args=["--unit", "a"])), False)
        with patch.object(win_background, "_process_sid", side_effect=["worker", "collector"]):
            self.assertIsNone(sources._background_live(pid, time.time(), spec))
        with patch.object(psutil.Process, "cmdline", side_effect=psutil.AccessDenied(pid)):
            self.assertIsNone(sources._background_live(pid, time.time(), spec))
        with patch.object(win_background, "_require_active", side_effect=[None, ProcessLookupError()]):
            self.assertIs(sources._background_live(pid, time.time(), spec), False)

    def test_only_script_position_and_exact_arguments_match(self):
        python = r"C:\Python\python.exe"
        pwsh = r"C:\Program Files\PowerShell\7\pwsh.exe"
        native = r"C:\Program Files\Worker\worker.exe"
        script = r"stage\worker.py"
        args = ["--unit", "2026 12"]
        match = win_background.worker_arguments
        self.assertTrue(match(python, [python, "-u", r"C:\data\stage\worker.py", *args], script, args))
        self.assertTrue(match(pwsh, [pwsh, "-NoProfile", "-File", "worker.ps1", *args], "worker.ps1", args))
        self.assertTrue(match(native, [native, *args], "worker.exe", args))
        for argv in ([python, "-c", script, *args], [python, "-m", script, *args],
                     [python, "other.py", script, *args], [python, script, "--unit", "2026", "12"]):
            self.assertFalse(match(python, argv, script, args))
        self.assertFalse(match(pwsh, [pwsh, "-Command", "worker.ps1", *args], "worker.ps1", args))
        self.assertFalse(match(native, [native, *args], r"D:\worker.exe", args))

    def test_running_stalled_and_terminal_receipt(self):
        path, manifest, exit_file = (self.root / name for name in ("status.json", "manifest", "task.exit"))
        now = time.time()
        stamp = datetime.fromtimestamp(now - 100, timezone.utc).isoformat()
        updated = datetime.fromtimestamp(now - 90, timezone.utc).isoformat()
        body = dict(host=socket.gethostname(), pid=os.getpid(), started_utc=stamp, updated_utc=updated,
                    done=2, total=3, phase="verify", status="running")
        spec = dict(id="sample", name="Sample", file=str(path), exitFile=str(exit_file), manifest=str(manifest),
                    script="worker.py", args=[], total=3, expected={"started_utc": stamp})
        with patch.object(sources, "_background_live", return_value=True):
            self.write_owned(path, json.dumps(body).encode("utf-8"))
            self.assertEqual(sources.background_rows({"backgroundTasks": [spec]})[0]["state"], "running")
            stalled = dict(spec, stallSeconds=30)
            self.assertEqual(sources.background_rows({"backgroundTasks": [stalled]})[0]["state"], "stalled")
        content = b'["sample"]'
        self.write_owned(manifest, content)
        body.update(status="complete", phase="ready", done=3, manifest_sha256=hashlib.sha256(content).hexdigest())
        self.write_owned(path, json.dumps(body).encode("utf-8"))
        self.assertEqual(sources.background_rows({"backgroundTasks": [spec]})[0]["state"], "completed")
        self.write_owned(exit_file, b"1\n")
        self.assertEqual(sources.background_rows({"backgroundTasks": [spec]})[0]["state"], "failed")


if __name__ == "__main__":
    unittest.main()
