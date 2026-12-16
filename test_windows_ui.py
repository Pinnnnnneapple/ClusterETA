"""Offline tests for the optional Qt desktop client."""

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QEvent, QEventLoop, QPoint, QPointF, QTimer, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication
except (ImportError, OSError) as exc:
    raise unittest.SkipTest("PySide6 Essentials is not installed") from exc

from demo import demo_snapshot
from win_views import current_snapshot, remaining, stale_snapshot, state_of
from windows_app import Monitor, Preferences, Transitions, autostart_command, smoke_test


class WindowsUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setStyle("Fusion")
        cls.app.setQuitOnLastWindowClosed(False)

    def monitor(self, directory=None, demo=False):
        monitor = Monitor(self.app, directory, demo, tray_enabled=False)
        self.addCleanup(self.close_monitor, monitor)
        return monitor

    def close_monitor(self, monitor):
        monitor.clock.stop()
        monitor.auto.stop()
        if monitor.worker is not None:
            monitor.worker.wait(3000)
            self.app.processEvents()
        monitor.details.hide()
        monitor.floating.hide()
        monitor.details.deleteLater()
        monitor.floating.deleteLater()
        monitor.deleteLater()
        self.app.processEvents()

    def test_smoke_uses_real_setup_without_collector_or_login(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {"HOME": directory, "USERPROFILE": directory, "HPC_DATA": directory}), patch(
                "windows_app.collect.main", side_effect=AssertionError("collector called")) as collector, patch(
                "windows_app.login_enabled", side_effect=AssertionError("registry read")) as login:
            self.assertEqual(smoke_test(self.app, Path(directory)), 0)
            collector.assert_not_called()
            login.assert_not_called()

    def test_table_sorts_numeric_eta_preserves_selection_and_translates(self):
        monitor = self.monitor(demo=True)
        self.assertTrue(monitor.start())
        monitor.preferences.set("language", "zh")
        monitor.preferences.set("theme", "dark")
        monitor.apply_preferences()
        details = monitor.details
        self.assertEqual(details.title.text(), "集群作业")
        self.assertTrue(monitor.dark)
        for order, ids in ((Qt.SortOrder.AscendingOrder, ["1042", "820_3"]),
                           (Qt.SortOrder.DescendingOrder, ["820_3", "1042"])):
            details.table.sortByColumn(6, order)
            self.assertEqual([details.job_at(details.proxy.index(row, 0))["id"] for row in range(2)], ids)
        details.search.setText("1040")
        details.table.selectRow(0)
        monitor.render()
        self.assertIn("1040", details.identity.text())
        self.assertIn("重试自 1039", details.job_notes.text())
        details.search.setText("1039")
        details.table.selectRow(0)
        self.assertEqual(details.proxy.index(0, 0).data(), "已解决")
        self.assertEqual(details.proxy.index(0, 0).data(Qt.ItemDataRole.ForegroundRole).name(), "#a0b3c7")

    def test_float_buttons_and_drag(self):
        monitor = self.monitor(demo=True)
        self.assertTrue(monitor.start())
        floating = monitor.floating
        self.app.processEvents()
        self.assertTrue(floating.isVisible())
        floating.close_button.click()
        self.assertFalse(floating.isVisible())
        monitor.details.float_button.click()
        self.assertTrue(floating.isVisible())
        monitor.details.hide()
        floating.open_button.click()
        self.assertTrue(monitor.details.isVisible())
        floating.move(QPoint(40, 40))
        handle = floating.handle
        start = QPointF(handle.mapToGlobal(QPoint(10, 10)))
        delta = QPointF(35, 24)
        for kind, global_pos, button, buttons in (
            (QEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton),
            (QEvent.Type.MouseMove, start + delta, Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton),
            (QEvent.Type.MouseButtonRelease, start + delta, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton),
        ):
            QApplication.sendEvent(handle, QMouseEvent(kind, QPointF(10, 10), global_pos, button,
                                                      buttons, Qt.KeyboardModifier.NoModifier))
        self.assertEqual(floating.pos(), QPoint(75, 64))
        self.assertEqual(monitor.preferences.position, floating.pos())

    def test_cache_startup_is_silent_and_never_shows_cached_eta(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            (directory / "config.json").write_text("{}", encoding="utf-8")
            source = demo_snapshot()
            source.pop("demo")
            (directory / "snapshot.json").write_text(json.dumps(source), encoding="utf-8")
            monitor = self.monitor(directory)
            with patch.object(monitor, "refresh") as refresh:
                self.assertTrue(monitor.start())
                refresh.assert_called_once()
            self.assertEqual(monitor.auto.interval(), 600_000)
            self.assertEqual(monitor.transitions.last, {})
            self.assertFalse(any(job.get("eta") for job in monitor.snapshot["jobs"]))
            self.assertEqual(state_of(monitor.snapshot["jobs"][4]), "resolved")
            self.assertEqual(monitor.snapshot["jobs"][0]["progress"], 0.78)

    def test_refresh_runs_in_background_and_blocks_overlap(self):
        with tempfile.TemporaryDirectory() as root:
            monitor = self.monitor(Path(root))
            release = threading.Event()
            finished = QEventLoop()
            owner = threading.get_ident()
            callers = []

            def collect_once():
                callers.append(threading.get_ident())
                if not release.wait(3):
                    raise RuntimeError("test did not release the worker")
                return demo_snapshot()

            with patch("windows_app.collect.main", side_effect=collect_once) as collect:
                monitor.refresh()
                worker = monitor.worker
                worker.finished.connect(finished.quit)
                try:
                    monitor.refresh()
                    self.assertIs(monitor.worker, worker)
                    self.assertFalse(monitor.details.refresh_button.isEnabled())
                finally:
                    release.set()
                guard = QTimer()
                guard.setSingleShot(True)
                guard.timeout.connect(finished.quit)
                guard.start(4000)
                finished.exec()
                guard.stop()
                collect.assert_called_once_with()
            self.assertEqual(len(callers), 1)
            self.assertNotEqual(callers[0], owner)
            self.assertIsNone(monitor.worker)
            self.assertIsNotNone(monitor.snapshot)
            self.assertTrue(monitor.details.refresh_button.isEnabled())

    def test_background_recovery_shows_verifier_and_translates_note(self):
        monitor = self.monitor(demo=True)
        self.assertTrue(monitor.start())
        details = monitor.details
        job = dict(demo_snapshot(time.time())["jobs"][0], id="bg-original", state="resolved",
                   resolvedBy="bg-verifier", note="已恢复并通过验收")
        details.model.zh = False
        with patch.object(details, "job_at", return_value=job):
            details.show_job(details.table.currentIndex())
        self.assertIn("Recovered and verified", details.job_notes.text())
        self.assertIn("Verified by bg-verifier", details.job_notes.text())
        self.assertNotIn("retry", details.job_notes.text())
        stale = stale_snapshot({"jobs": [job]})["jobs"][0]
        self.assertEqual(state_of(stale), "stale")
        with patch.object(details, "job_at", return_value=stale):
            details.show_job(details.table.currentIndex())
        self.assertNotIn("retry", details.job_notes.text())
        self.assertNotIn("verified", details.job_notes.text().lower())

    def test_state_transitions_are_based_only_on_observed_jobs(self):
        row = {"host": "Orion", "id": "41", "submitted": 111, "name": "sample", "state": "running"}
        observer = Transitions()
        self.assertEqual(observer.observe([dict(row, state="stale")]), [])
        self.assertEqual(observer.observe([row]), [])
        self.assertEqual(observer.observe([dict(row, state="stale")]), [])
        failure = dict(row, state="failed")
        self.assertEqual(observer.observe([failure]), [(failure, "failed")])
        self.assertEqual(observer.observe([failure]), [])
        retry = dict(failure, resolvedBy="42")
        self.assertEqual(observer.observe([retry]), [(retry, "resolved")])
        self.assertEqual(observer.observe([dict(failure, submitted=112)]), [])
        self.assertEqual(observer.observe([]), [])
        self.assertEqual(observer.observe([failure]), [])

    def test_unusable_forecasts_are_hidden(self):
        now = time.time()
        snapshot = demo_snapshot(now)
        row = snapshot["jobs"][0]
        self.assertGreater(remaining(row, now, now), 0)
        self.assertIsNone(remaining(dict(row, state="stale"), now, now))
        self.assertIsNone(remaining(dict(row, eta=3), now, now + 3))
        self.assertIsNone(remaining(row, now, now + 3600))
        self.assertEqual(state_of(current_snapshot(snapshot, now + 3600)["jobs"][0]), "stale")
        self.assertEqual(state_of(stale_snapshot(snapshot)["jobs"][4]), "resolved")

    def test_preferences_and_quoted_login_command(self):
        with tempfile.TemporaryDirectory(prefix="cluster eta ") as root:
            directory = Path(root)
            preferences = Preferences(directory)
            preferences.set("theme", "dark")
            preferences.move(QPoint(55, 88))
            preferences.storage.sync()
            saved = Preferences(directory)
            self.assertEqual(saved.get("theme"), "dark")
            self.assertEqual(saved.position, QPoint(55, 88))
            executable, script = directory / "测试安装" / "ClusterETA.exe", directory / "测试" / "windows_app.py"
            self.assertEqual(autostart_command(executable, frozen=True), f'"{executable}" --background')
            self.assertEqual(autostart_command(executable, script, frozen=False),
                             f'"{executable}" "{script.resolve()}" --background')


if __name__ == "__main__":
    unittest.main()
