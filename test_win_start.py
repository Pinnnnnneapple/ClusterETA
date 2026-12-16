"""Offline checks for startup and returning from the in-app demo."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from PySide6.QtWidgets import QApplication, QDialog
    import windows_app as w
except ImportError:
    w = None


@unittest.skipIf(w is None, "PySide6 unavailable")
class StartupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.monitor = w.Monitor(self.app, self.directory, tray_enabled=False)
        self.addCleanup(self.monitor.auto.stop)
        self.addCleanup(self.monitor.clock.stop)
        self.addCleanup(self.monitor.details.hide)
        self.addCleanup(self.monitor.floating.hide)

    def test_configured_start_refreshes_once(self):
        (self.directory / 'config.json').write_text('{}')
        with patch.object(self.monitor, 'refresh') as refresh, patch.object(self.monitor, 'run_ui'):
            self.assertTrue(self.monitor.start())
            refresh.assert_called_once()

    def test_demo_cancel_and_accept(self):
        self.monitor.demo = True
        self.monitor.snapshot = w.demo_snapshot()
        original = self.monitor.snapshot
        with patch('win_setup.SetupDialog') as dialog, patch.object(self.monitor, 'refresh') as refresh:
            dialog.return_value.demo_requested = False
            dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            self.assertFalse(self.monitor.configure())
            self.assertTrue(self.monitor.demo)
            self.assertIs(self.monitor.snapshot, original)
            refresh.assert_not_called()
            dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            self.assertTrue(self.monitor.configure())
            self.assertFalse(self.monitor.demo)
            self.assertTrue(self.monitor.auto.isActive())
            refresh.assert_called_once()

    def test_explicit_demo_cannot_open_setup(self):
        self.monitor.directory = None
        self.monitor.demo = True
        self.assertFalse(self.monitor.configure())
