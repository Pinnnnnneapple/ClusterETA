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
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
except (ImportError, OSError) as exc:
    raise unittest.SkipTest("PySide6 Essentials is not installed") from exc

from demo import demo_snapshot
from win_views import current_snapshot, remaining, stale_snapshot, state_of
from windows_app import Monitor, Preferences, Transitions, autostart_command, smoke_test


def grouped_snapshot(now):
    row = {"host": "Orion", "project": "Wind study", "name": "batch", "state": "running"}
    parent = dict(row, id="@group:study", name="Sensitivity batch", role="group", purpose="作业组", progress=16 / 36,
                  done=16, total=36, accepted=15, generation=2, generations=3, generationSize=12, generationDone=4)
    worker = dict(row, parentId=parent["id"], role="worker")
    jobs = [dict(worker, id="102", name="unlisted worker", unitIndex=3, progressBasis="wrf", progress=.37, eta=720),
            dict(worker, id="103", unitIndex=4, progress=.98, eta=240),
            dict(worker, id="104", state="queued", unitIndex=5), dict(worker, id="105", state="failed", unitIndex=1),
            dict(worker, id="106", state="stalled", unitIndex=2),
            dict(row, id="101", role="controller", parentId=parent["id"], progress=.9, eta=180),
            dict(worker, host="Other", id="102", state="queued"), parent]
    return {"updated": now, "jobs": jobs, "errors": []}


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

    def assert_float_title(self, label, prefix, full_title):
        self.assertTrue(label.text().startswith(prefix), label.text())
        self.assertEqual(label.toolTip(), f"<qt>{full_title}</qt>")
        self.assertLessEqual(label.fontMetrics().horizontalAdvance(label.text()), 278)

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

    def test_group_keyboard_expansion_refresh_and_hidden_worker_search(self):
        monitor = self.monitor()
        now = time.time()
        snapshot = grouped_snapshot(now)
        details = monitor.details
        details.show()

        def render():
            details.render(snapshot, False, False, False, "", False, now)

        def index(host, identifier):
            return details.proxy.mapFromSource(details.model.index_for((host, identifier)))

        render()
        parent = index("Orion", "@group:study")
        self.assertEqual(details.proxy.rowCount(), 2)
        self.assertEqual(details.proxy.rowCount(parent), 6)
        self.assertFalse(details.table.isExpanded(parent))
        self.assertFalse(index("Other", "102").parent().isValid())
        self.assertIn("⚠ 2", parent.data())
        self.assertEqual(parent.siblingAtColumn(2).data(), "Sensitivity batch")
        details.table.setCurrentIndex(parent)
        QTest.keyClick(details.table, Qt.Key.Key_Right)
        self.assertTrue(details.table.isExpanded(parent))
        details.table.setCurrentIndex(index("Orion", "103"))
        render()
        parent = index("Orion", "@group:study")
        self.assertTrue(details.table.isExpanded(parent))
        self.assertIn("/  103  /", details.identity.text())
        details.table.setCurrentIndex(parent)
        QTest.keyClick(details.table, Qt.Key.Key_Left)
        self.assertFalse(details.table.isExpanded(parent))

        details.search.setText("unlisted worker")
        parent = index("Orion", "@group:study")
        child = index("Orion", "102")
        self.assertEqual(details.proxy.rowCount(), 1)
        self.assertEqual(details.proxy.rowCount(parent), 1)
        self.assertEqual(child.parent(), parent)
        self.assertTrue(details.table.isExpanded(parent))
        details.table.setCurrentIndex(child)
        self.assertIn("Unit #3", details.job_metrics.text())
        details.search.clear()
        self.assertFalse(details.table.isExpanded(index("Orion", "@group:study")))
        self.assertIn("@group:study", details.identity.text())
        details.search.setText("Job group")
        self.assertEqual(details.proxy.rowCount(index("Orion", "@group:study")), 6)

    def test_group_summary_counts_progress_and_alerts_fit_float(self):
        monitor = self.monitor()
        now = time.time()
        snapshot = grouped_snapshot(now)
        floating, details = monitor.floating, monitor.details
        floating.show()
        floating.render(snapshot, False, False, "", now + 61)
        self.app.processEvents()
        card, title, _, bar, summary = floating.rows[0]
        self.assertTrue(card.isVisible())
        self.assert_float_title(title, "Sensitivity batch", "Sensitivity batch · Wind study")
        self.assertEqual(bar.value(), 444)
        for phrase in ("Gen 2/3 · This gen 4/12", "Computed 16/36 (44.4%) · Accepted 15/36",
                       "2 running · 1 queued · 1 failed", "1 need attention", "Controller Running",
                       "Unit #3 · WRF 37% · ETA 10 min", "1 more unit running"):
            self.assertIn(phrase, summary.text())
        self.assertEqual(floating.width(), 335)
        self.assertGreaterEqual(summary.height(), summary.heightForWidth(summary.width()))

        details.render(snapshot, True, False, False, "", True, now + 61)
        self.assertIn("已计算 16/36 (44.4%) · 已验收 15/36", details.job_metrics.text())
        self.assertIn("单元 #4 · 进度未知", details.job_metrics.text())
        self.assertNotIn("98%", details.job_metrics.text())
        controller = details.proxy.mapFromSource(details.model.index_for(("Orion", "101")))
        self.assertIn("控制器", controller.siblingAtColumn(2).data())
        self.assertEqual(controller.siblingAtColumn(5).data(), "—")
        self.assertEqual(controller.siblingAtColumn(6).data(), "—")

        snapshot["jobs"][-1]["state"] = "completed"
        floating.render(snapshot, False, False, "", now + 61)
        self.assert_float_title(title, "Sensitivity batch", "Sensitivity batch · Wind study")
        self.assertIn("1 failed", summary.text())
        stale = current_snapshot(snapshot, now + 3600)
        floating.render(stale, True, False, "", now + 3600)
        self.assertIn("已计算 16/36", summary.text())
        self.assertIn("控制器 状态过期", summary.text())
        self.assertNotIn("单元 #3", summary.text())
        self.assertNotIn("剩余", summary.text())

    def test_array_titles_include_base_id_and_campaign_notes_translate(self):
        monitor = self.monitor()
        details, floating = monitor.details, monitor.floating
        now = time.time()
        parent = grouped_snapshot(now)["jobs"][-1]
        snapshot = {"updated": now, "errors": [], "jobs": [
            dict(parent, id="@array:88.server", name="forecast", project="forecast", note="结束记录待核实"),
            dict(parent, id="@array:89.server", name="forecast", project="forecast",
                 note="部分实时计分记录待核实 · 科研验收另行核实"),
        ]}
        floating.render(snapshot, False, False, "", now)
        for row, prefix in zip(floating.rows, ("#88.server", "#89.server")):
            self.assert_float_title(row[1], prefix, f"{prefix} forecast")
        details.render(snapshot, False, False, False, "", False, now)
        details.search.setText("#88.server forecast")
        self.assertEqual(details.inspector_title.text(), "#88.server forecast")
        self.assertEqual(details.job_notes.text(), "Completion record needs verification")
        details.search.setText("#89.server forecast")
        self.assertEqual(details.job_notes.text(),
                         "Some live score records need verification · Scientific acceptance tracked separately")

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
