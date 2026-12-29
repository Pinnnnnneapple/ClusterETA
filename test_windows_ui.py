"""Offline tests for the optional Qt desktop client."""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QEvent, QEventLoop, QPoint, QPointF, QRect, QSize, QTimer, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
except (ImportError, OSError) as exc:
    raise unittest.SkipTest("PySide6 Essentials is not installed") from exc

from demo import demo_snapshot
import alerts
from win_views import current_snapshot, estimate_details, remaining, stale_snapshot, state_of
from windows_app import BARK_TARGET, Monitor, Preferences, PreferencesDialog, autostart_command, smoke_test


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
        if monitor.bark_worker is not None:
            monitor.bark_worker.wait(3000)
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

    def test_window_fit_clamps_saved_positions_and_work_area_changes(self):
        monitor = self.monitor(demo=True)
        screen = self.app.primaryScreen()
        monitor.preferences.move(QPoint(100_000, -100_000))
        self.assertTrue(monitor.start())
        self.app.processEvents()
        self.assertTrue(screen.availableGeometry().contains(monitor.floating.frameGeometry()))

        work_area = QRect(15, 15, 600, 420)
        with patch.object(monitor, "work_area", return_value=(work_area, True)):
            monitor.details.move(QPoint(750, 300))
            monitor.floating.move(QPoint(750, 300))
            monitor.schedule_window_fit()
            self.app.processEvents()
            self.assertTrue(work_area.contains(monitor.floating.frameGeometry()))
            self.assertTrue(work_area.contains(monitor.details.frameGeometry()))
        self.assertEqual(monitor.bounded_position(QPoint(-5, 600), QSize(335, 200), QRect(-600, 15, 600, 420)),
                         QPoint(-335, 235))
        narrow = QRect(15, 15, 250, 500)
        with patch.object(monitor, "work_area", return_value=(narrow, True)):
            monitor.fit_windows()
            self.assertEqual(monitor.floating.width(), narrow.width())
            self.assertTrue(narrow.contains(monitor.floating.frameGeometry()))
            self.assertLessEqual(monitor.floating.rows[0][1].fontMetrics().horizontalAdvance(
                monitor.floating.rows[0][1].text()), narrow.width() - 57)
        monitor.fit_windows()
        self.assertEqual(monitor.floating.width(), 335)

    def test_failed_child_right_click_and_restore_across_snapshots(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            monitor = self.monitor(directory)
            monitor.preferences.set("language", "en")
            now = time.time()
            snapshot = grouped_snapshot(now)
            failed = snapshot["jobs"][3]
            failed.update(submitted=now - 900, finished=now - 60, start_hint=str(now - 600))
            monitor.snapshot = snapshot
            monitor.open_details()
            monitor.render()
            self.app.processEvents()
            details = monitor.details

            def index(identifier):
                return details.proxy.mapFromSource(details.model.index_for(("Orion", identifier)))

            def open_actions(identifier):
                details.table.expand(index("@group:study"))
                position = details.table.visualRect(index(identifier).siblingAtColumn(2)).center()
                details.table.customContextMenuRequested.emit(position)
                return details.job_menu.actions()

            self.assertEqual(details.metrics[2][1].text(), "2")
            actions = open_actions("105")
            self.assertEqual([action.text() for action in actions], ["Mark as handled", "Remove from list"])
            actions[0].trigger()
            details.job_menu.hide()
            self.assertEqual(index("105").data(), "Handled")
            self.assertEqual(index("105").data(Qt.ItemDataRole.ForegroundRole).name(), "#526478")
            self.assertEqual(details.metrics[2][1].text(), "1")
            self.assertIn("⚠ 1", index("@group:study").data())
            self.assertIn("1 need attention", monitor.floating.summary.text())
            self.assertEqual(failed["state"], "failed")
            self.assertNotIn("locallyHandled", failed)
            monitor.snapshot = None
            monitor.render()
            self.assertTrue(details.history_button.isVisible())
            monitor.snapshot = snapshot
            monitor.preferences.set("language", "zh")
            monitor.render()
            actions = open_actions("105")
            self.assertEqual([action.text() for action in actions], ["撤销标记", "从列表移除"])
            actions[1].trigger()
            details.job_menu.hide()
            self.assertFalse(index("105").isValid())

            restarted = self.monitor(directory)
            restarted.snapshot = stale_snapshot(snapshot)
            restarted.render()
            self.assertFalse(restarted.details.model.index_for(("Orion", "105")).isValid())
            restarted.details.populate_history()
            restore, = restarted.details.history_menu.actions()
            self.assertIn("已移除", restore.text())
            restore.trigger()
            self.assertTrue(restarted.details.model.index_for(("Orion", "105")).isValid())
            self.assertEqual(Preferences(directory).failure_history, {})

    def test_failed_disposition_matches_exact_attempt_and_keeps_recovery(self):
        monitor = self.monitor()
        now = time.time()
        failed = {"host": "Orion", "id": "41_1", "name": "sample", "state": "failed", "submitted": now - 60,
                  "start_hint": "1", "finished": now - 20, "attempt": "attempt-1"}
        monitor.snapshot = {"updated": now, "jobs": [failed], "errors": []}
        key = monitor.with_failure_history(monitor.snapshot)["jobs"][0]["_failureKey"]
        monitor.change_failure(key, "removed")
        peers = [dict(failed, id="41_2"), dict(failed, host="Aurora"), dict(failed, name="new-name"),
                 dict(failed, submitted=now - 50), dict(failed, attempt="attempt-2"),
                 dict(failed, start_hint="2"), dict(failed, finished=now - 10),
                 dict(failed, resolvedBy="42"), dict(failed, state="running")]
        for row in peers:
            with self.subTest(row=row):
                snapshot = dict(monitor.snapshot, jobs=[row])
                self.assertEqual(len(monitor.with_failure_history(snapshot)["jobs"]), 1)
                self.assertNotIn("locallyHandled", monitor.with_failure_history(snapshot, for_alerts=True)["jobs"][0])
        alerted = monitor.with_failure_history(monitor.snapshot, for_alerts=True)["jobs"][0]
        self.assertEqual(alerted["state"], "failed")
        self.assertIs(alerted["locallyHandled"], True)
        self.assertIsNot(alerted, failed)
        stale = dict(monitor.snapshot, jobs=[dict(failed, state="stale", _staleFailure=True)])
        self.assertEqual(monitor.with_failure_history(stale)["jobs"], [])
        stale_running = stale_snapshot(dict(monitor.snapshot, jobs=[dict(failed, state="running")]))
        self.assertEqual(monitor.with_failure_history(stale_running)["jobs"], stale_running["jobs"])
        ambiguous = dict(monitor.snapshot, jobs=[failed, dict(failed)])
        self.assertEqual(len(monitor.with_failure_history(ambiguous)["jobs"]), 2)

    def test_failed_summary_uses_attempt_generation_and_verified_stamp(self):
        monitor = self.monitor()
        now = time.time()
        snapshot = grouped_snapshot(now)
        summary = snapshot["jobs"][-1]
        summary.update(id="@study", state="failed", attempt="run-1", stamp=now - 20)
        child = snapshot["jobs"][0]
        child["parentId"] = summary["id"]
        monitor.snapshot = snapshot
        key = monitor.with_failure_history(snapshot)["jobs"][-1]["_failureKey"]
        monitor.change_failure(key, "removed")
        visible = monitor.with_failure_history(snapshot)["jobs"]
        self.assertIn(child, visible)
        self.assertNotIn(summary, visible)
        for changes in ({"attempt": "run-2"}, {"stamp": now - 10}, {"generation": 3}):
            with self.subTest(changes=changes):
                changed = dict(summary, **changes)
                rows = monitor.with_failure_history(dict(snapshot, jobs=[changed]))["jobs"]
                self.assertNotEqual(rows[0]["_failureKey"], key)
        for changes in ({"id": "@array:105"}, {"id": "@group:study"}, {"stamp": None}, {"attempt": ""}):
            with self.subTest(changes=changes):
                changed = dict(summary, **changes)
                rows = monitor.with_failure_history(dict(snapshot, jobs=[changed]))["jobs"]
                self.assertNotIn("_failureKey", rows[0])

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
        card, title, status, bar, summary = floating.rows[0]
        self.assertTrue(card.isVisible())
        self.assert_float_title(title, "Sensitivity batch", "Sensitivity batch · Wind study")
        self.assertEqual(status.text(), "Running ×3 · Orion")
        self.assertEqual(bar.value(), 444)
        for phrase in ("Gen 2/3 · This gen 4/12", "Computed 16/36 (44.4%) · Accepted 15/36",
                       "1 controller · 2 workers", "1 queued · 1 failed", "1 need attention", "Controller Running",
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

    def test_float_counts_unindexed_and_other_running_members(self):
        monitor = self.monitor()
        now = time.time()
        snapshot = grouped_snapshot(now)
        original = snapshot["jobs"][0]
        snapshot["jobs"][-1].update(eta=1800, etaSource="history")
        snapshot["jobs"].extend((dict(original, id="107", unitIndex=None),
                                 dict(original, id="108", role=None, unitIndex=None),
                                 dict(original, id="@summary", role=None, unitIndex=None)))
        monitor.floating.render(snapshot, True, False, "", now)
        _, _, status, _, summary = monitor.floating.rows[0]
        self.assertEqual(status.text(), "运行 ×5 · Orion")
        self.assertIn("9 项作业", monitor.floating.summary.text())
        self.assertIn("1 主控 · 3 计算 · 1 其他", summary.text())
        self.assertIn("另有 1 个单元运行中", summary.text())
        self.assertIn("整组剩余 30 分钟 · 历史记录", summary.text())
        self.assertIn("单元 #3", summary.text())

    def test_float_title_elides_long_mixed_script_text(self):
        monitor = self.monitor()
        now = time.time()
        snapshot = grouped_snapshot(now)
        parent = snapshot["jobs"][-1]
        parent["name"] = "Sensitivity 敏感性 🌦 " * 20
        monitor.floating.render(snapshot, False, False, "", now)
        self.assert_float_title(monitor.floating.rows[0][1], "Sensitivity", f"{parent['name'].strip()} · Wind study")

    def test_historical_states_have_labels_without_estimates_and_can_be_searched(self):
        details = self.monitor().details
        now = time.time()
        states = ("archived", "ended", "review", "pending")
        jobs = [dict(host="Orion", id=state, name=state, state=state, eta=600,
                     note="未核实运行，保留原记录" if state == "archived" else "") for state in states]
        snapshot = {"updated": now, "jobs": jobs, "errors": []}
        for zh, labels in ((False, ("Archived", "Ended", "Pending review", "Pending")),
                           (True, ("已归档", "已结束", "待验收", "待启动"))):
            with self.subTest(zh=zh):
                details.render(stale_snapshot(snapshot), zh, False, False, "", False, now)

                def index(state):
                    return details.proxy.mapFromSource(details.model.index_for(("Orion", state)))

                self.assertFalse(index("archived").isValid())
                for state, label in zip(states[1:], labels[1:]):
                    row = index(state)
                    self.assertEqual(row.data(), label)
                    self.assertEqual(row.siblingAtColumn(6).data(), "—")
                    self.assertFalse(estimate_details(jobs[states.index(state)], 600, 0, zh))
                self.assertEqual(details.metrics[2][1].text(), "0")
                details.search.setText("archived")
                self.assertEqual(index("archived").data(), labels[0])
                details.search.clear()
                details.archive_filter.setCurrentIndex(1)
                self.assertEqual(details.proxy.rowCount(), 1)
                self.assertEqual(index("archived").data(), labels[0])
                note = "未核实运行，保留原记录" if zh else "Run unverified. Original record retained"
                self.assertEqual(details.job_notes.text(), note)
                details.archive_filter.setCurrentIndex(0)
                self.assertFalse(index("archived").isValid())

    def test_float_orders_confirmed_issues_active_work_and_review(self):
        floating = self.monitor().floating
        now = time.time()
        states = ("archived", "paused", "pending", "completed", "resolved", "handled", "ended",
                  "unknown", "stale", "review", "queued", "running")
        jobs = [dict(host="Orion", id=state, name=state, project=state, state=state) for state in states]
        jobs[7]["id"], jobs[8]["id"] = "@unknown", "@stale"
        group = dict(host="Orion", id="@group:ended", name="Issue group", role="group", state="ended")
        stalled = dict(host="Orion", id="42", name="stalled", role="worker", state="stalled", parentId=group["id"])
        orphan = dict(stalled, id="43", name="orphan", project="orphan", parentId="@group:missing", state="failed")
        snapshot = {"updated": now, "jobs": [*jobs, group, stalled, orphan], "errors": []}
        floating.render(snapshot, False, False, "", now)
        self.assertEqual([row[1].text().split(" · ")[0] for row in floating.rows], ["orphan", "Issue group", "running"])
        self.assertEqual(floating.summary.property("fullText"), "5 jobs · 2 need attention")
        floating.render(dict(snapshot, jobs=jobs), False, False, "", now)
        self.assertEqual([row[1].text().split(" · ")[0] for row in floating.rows], ["running", "queued", "review"])
        floating.render(dict(snapshot, jobs=jobs[:-3]), False, False, "", now)
        self.assertTrue(all(row[0].isHidden() for row in floating.rows))

    def test_native_notifications_prefer_local_body(self):
        monitor = self.monitor()
        monitor.tray = Mock()
        notice = {"title": "ClusterETA · Job", "body": "public", "localBody": "local", "level": "warning"}
        monitor.notify([notice])
        self.assertEqual(monitor.tray.showMessage.call_args.args[1], "local")
        monitor.notify([notice, dict(notice, localBody="")])
        self.assertEqual(monitor.tray.showMessage.call_args.args[1], "Job · local\nJob · public")
        monitor.tray = None

    def test_incident_order_details_and_connection_errors(self):
        monitor = self.monitor()
        now = time.time()
        running = dict(host="Orion", id="42", name="run", project="Active", state="running")
        failed = dict(running, id="43", project="Failed", state="failed")
        incident = dict(host="Orion", id="@incident:abc", name="MP2 · #292605 · EXIT · 5 项指标",
                        purpose="MP2 · #292605 · EXIT · 5 项指标", project="MP2", state="failed",
                        note="5 项指标 · 2 缺失 · 3 异常")
        snapshot = {"updated": now, "jobs": [incident, running, failed], "errors": []}
        monitor.floating.render(snapshot, True, False, "", now)
        self.assertEqual([row[1].property("fullText").split(" · ")[0] for row in monitor.floating.rows],
                         ["Failed", "Active", "MP2"])
        self.assertEqual(monitor.floating.summary.property("fullText"), "2 项作业 · 2 项需关注")
        monitor.details.render(snapshot, True, False, False, "", False, now)
        self.assertEqual(monitor.details.metrics[2][1].text(), "2")
        monitor.details.show_record(incident)
        self.assertIn("MP2", monitor.details.inspector_title.text())
        self.assertIn("#292605", monitor.details.inspector_title.text())
        self.assertIn("2 缺失", monitor.details.job_notes.text())
        stale = stale_snapshot(snapshot)
        monitor.details.render(stale, True, False, False, "", False, now)
        self.assertEqual(monitor.details.metrics[2][1].text(), "2")
        monitor.floating.render(dict(stale, errors=["Orion · 连接超时"]), True, False, "", now)
        self.assertIn("连接异常", monitor.floating.summary.property("fullText"))
        monitor.details.render(dict(stale, errors=["Orion · SSH 连接失败"]), True, False, False, "", False, now)
        self.assertIn("连接异常", monitor.details.banner.text())
        self.assertIn("状态过期", monitor.details.model.data(monitor.details.model.index(0, 0)))

    def test_estimate_sources_countdown_range_and_unknown_reasons(self):
        monitor = self.monitor()
        now = time.time()
        snapshot = grouped_snapshot(now)
        job = snapshot["jobs"][0]
        job.update(etaSource="combined", eta_spread=[40, 1200], note="范围 0–20 分钟")
        monitor.details.render(snapshot, False, False, False, "", False, now + 60)
        monitor.details.search.setText("unlisted worker")
        child = monitor.details.proxy.mapFromSource(monitor.details.model.index_for(("Orion", "102")))
        monitor.details.table.setCurrentIndex(child)
        self.assertIn("ETA 11 min", monitor.details.job_metrics.text())
        self.assertIn("Live progress and past runs · Range 0–19 min", monitor.details.job_metrics.text())
        self.assertNotIn("Range", monitor.details.job_notes.text())
        self.assertEqual(estimate_details(dict(job, etaSource="live"), 660, 60, True), "实时进度 · 范围 0–19 分钟")
        self.assertEqual(estimate_details(dict(job, etaSource="history", eta_spread=[20, 10]), 660, 60, False), "Past runs")
        self.assertEqual(estimate_details(dict(job, etaSource=["live"], eta_spread=[True, 10]), 660, 0, False), "")
        insufficient = dict(job, eta=None, etaReason="insufficient_samples")
        self.assertIn("3 recent progress records spanning 30 min", estimate_details(insufficient, None, 0, False))
        group = dict(snapshot["jobs"][-1], etaReason="insufficient_samples")
        self.assertIn("可比的整组历史记录不足", estimate_details(group, None, 0, True))
        self.assertIn("has no separate compute progress", estimate_details(dict(job, role="controller"), None, 0, False))
        stale = stale_snapshot(snapshot)["jobs"][0]
        self.assertEqual(estimate_details(stale, None, 0, False), "ETA unknown · The job status is out of date")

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
            self.assertEqual(monitor.observed_alerts, {})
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

    def test_background_retry_presentation_tracks_current_state(self):
        monitor = self.monitor()
        now = time.time() - 10
        old = {"host": "Orion", "id": "bg-first", "name": "sample", "state": "failed",
               "submitted": now - 900, "recoveringBy": "bg-retry", "note": "Previous exit status 1"}
        retry = dict(old, id="bg-retry", state="running", submitted=now - 600, recoveringBy=None,
                     recoveringFrom=old["id"], retryOf=old["id"], eta=660, etaSource="live", progress=.5, note="")
        monitor.snapshot = {"updated": now, "jobs": [old, retry], "errors": []}
        details, floating = monitor.details, monitor.floating
        for language, status, remaining_text, live, total, history in (
                ("zh", "已恢复运行", "10 分钟", "实时进度", "1 项作业 · 0 项需关注", "查看失败记录"),
                ("en", "Running after retry", "10 min", "Live progress", "1 jobs · 0 need attention", "View failed attempt")):
            with self.subTest(language=language):
                monitor.preferences.set("language", language)
                monitor.preferences.set("theme", "dark" if language == "zh" else "light")
                monitor.apply_preferences()
                details.table.selectRow(0)
                self.assertEqual(details.proxy.rowCount(), 1)
                index = details.proxy.index(0, 0)
                self.assertEqual(index.data(), status)
                color = "#f3cc59" if language == "zh" else "#816500"
                self.assertEqual(index.data(Qt.ItemDataRole.ForegroundRole).name(), color)
                self.assertEqual(index.siblingAtColumn(4).data(), "bg-retry")
                self.assertEqual(index.siblingAtColumn(5).data(), "50%")
                self.assertEqual(index.siblingAtColumn(6).data(), remaining_text)
                self.assertIn(live, details.job_metrics.text())
                self.assertEqual([count.text() for _, count in details.metrics], ["1", "0", "0"])
                self.assertEqual(floating.summary.property("fullText"), total)
                float_status = floating.rows[0][2]
                self.assertEqual(float_status.property("fullText"), f"Orion · {status} · {remaining_text} · 50%")
                self.assertIn(color, float_status.styleSheet())
                details.populate_history()
                action, = details.history_menu.actions()
                self.assertIn(history + " Orion / bg-first", action.text())
                action.trigger()
                monitor.render()
                self.assertIn("bg-first", details.identity.text())
                self.assertIn("Previous exit status 1", details.job_notes.text())

        raw = monitor.with_failure_history(monitor.snapshot, for_alerts=True)["jobs"]
        self.assertEqual(raw, [old, retry])
        for retry_state in ("stale", "unknown", "failed", "queued"):
            with self.subTest(retry_state=retry_state):
                monitor.snapshot["jobs"] = [old, dict(retry, state=retry_state)]
                monitor.render()
                self.assertEqual(details.proxy.rowCount(), 2)
                self.assertEqual(details.proxy.index(0, 0).data(), "Failed")
                self.assertEqual(details.retry_history, {})
                self.assertNotIn("Running after retry", floating.rows[0][2].property("fullText"))

        for reason in ("stale_progress", "invalid_progress"):
            with self.subTest(reason=reason):
                monitor.snapshot["jobs"] = [old, dict(retry, eta=None, etaReason=reason)]
                monitor.render()
                self.assertEqual(details.proxy.rowCount(), 2)
                self.assertEqual(details.retry_history, {})

        monitor.snapshot["jobs"] = [old, retry]
        with patch("windows_app.time.time", return_value=now + 3600):
            monitor.render()
        self.assertEqual(details.proxy.rowCount(), 2)
        self.assertEqual(details.proxy.index(0, 0).data(), "Stale")
        self.assertEqual(details.retry_history, {})

        monitor.snapshot["jobs"] = [dict(old, recoveringBy=None, resolvedBy=retry["id"]),
                                    dict(retry, state="completed", recoveringFrom=None)]
        monitor.render()
        details.search.setText("bg-first")
        for row in range(details.proxy.rowCount()):
            index = details.proxy.index(row, 0)
            if index.siblingAtColumn(4).data() == "bg-first":
                details.table.setCurrentIndex(index)
                self.assertEqual(index.data(), "Resolved")
                break
        self.assertIn("Resolved by retry bg-retry", details.job_notes.text())

    def test_group_retry_chain_keeps_sibling_failures_and_live_retry(self):
        monitor = self.monitor()
        monitor.preferences.set("language", "en")
        monitor.apply_preferences()
        now = time.time() - 10
        snapshot = grouped_snapshot(now)
        retry, first = snapshot["jobs"][0], snapshot["jobs"][3]
        first["recoveringBy"] = retry["id"]
        second = dict(first, id="107", retryOf=first["id"])
        sibling = dict(first, id="108", unitIndex=6, recoveringBy=None)
        retry.update(recoveringFrom=second["id"], retryOf=second["id"], unitIndex=first["unitIndex"])
        snapshot["jobs"].extend((second, sibling))
        monitor.snapshot = snapshot
        monitor.render()

        details, floating = monitor.details, monitor.floating
        self.assertEqual(set(details.retry_history), {("Orion", first["id"]), ("Orion", second["id"])})
        child = details.proxy.mapFromSource(details.model.index_for(("Orion", retry["id"])))
        self.assertTrue(details.table.isExpanded(child.parent()))
        self.assertTrue(details.model.index_for(("Orion", sibling["id"])).isValid())
        self.assertTrue(details.model.index_for(("Other", retry["id"])).isValid())
        self.assertEqual([count.text() for _, count in details.metrics], ["3", "2", "2"])
        self.assertEqual(floating.summary.property("fullText"), "7 jobs · 2 need attention")
        summary = floating.rows[0][4]
        self.assertIn("1 queued · 1 failed", summary.text())
        self.assertIn("Unit #1 · Running after retry · WRF 37% · ETA 11 min", summary.toolTip())

        first["retryOf"] = second["id"]
        monitor.render()
        self.assertEqual(details.retry_history, {})
        self.assertEqual([count.text() for _, count in details.metrics], ["3", "2", "4"])

    def test_shared_alert_observation_routes_native_and_bark_independently(self):
        monitor = self.monitor()
        monitor.preferences.set("language", "en")
        now = time.time() - 10
        base = {"host": "Orion", "id": "41", "submitted": now - 600, "name": "sample", "state": "running",
                "notifyProject": "Wind study"}
        tray = Mock()
        requests = []
        owner = threading.get_ident()
        real_handle = alerts.handle

        def handle(request):
            if request["op"] == "send":
                requests.append((request, threading.get_ident()))
                return {"ok": True}
            return real_handle(request)

        with patch.object(monitor, "tray", tray), patch("windows_app.BarkCredential.read", return_value="mock"), patch(
                "windows_app.alerts.handle", side_effect=handle):
            monitor.observe_alerts({"updated": now, "jobs": [base]})
            monitor.observe_alerts({"updated": now + 1, "jobs": [dict(base, state="failed")]})
            tray.showMessage.assert_called_once()
            self.assertEqual(tray.showMessage.call_args.args[:2], ("ClusterETA · Wind study", "Failed"))
            self.assertIsNone(monitor.bark_worker)
            monitor.preferences.set("bark", True)
            monitor.preferences.set("notifications", False)
            recovered = dict(base, state="resolved", resolvedBy="42")
            monitor.observe_alerts({"updated": now + 2, "jobs": [recovered]})
            worker = monitor.bark_worker
            self.assertIsNotNone(worker)
            self.assertTrue(worker.wait(3000))
            self.app.processEvents()
            self.assertIsNone(monitor.bark_worker)
            tray.showMessage.assert_called_once()
            self.assertEqual(len(requests), 1)
            self.assertNotEqual(requests[0][1], owner)
            self.assertEqual(requests[0][0]["notices"][0]["body"], "Recovery verified")

    def test_demo_and_expired_snapshots_are_never_observed(self):
        monitor = self.monitor()
        snapshot = demo_snapshot()
        with patch("windows_app.alerts.handle") as handle:
            monitor.observe_alerts(snapshot)
            monitor.observe_alerts(dict(snapshot, demo=False, updated=time.time() - 3600))
            monitor.demo = True
            monitor.observe_alerts(dict(snapshot, demo=False))
            self.assertFalse(monitor.start_bark("test"))
            handle.assert_not_called()

    def test_bark_settings_use_masked_entry_credential_storage_and_explicit_test(self):
        url = "https://example.invalid/MockDeviceKey"
        win32cred = Mock(CRED_TYPE_GENERIC=1, CRED_PERSIST_LOCAL_MACHINE=2)
        missing = OSError("missing")
        missing.winerror = 1168
        win32cred.CredRead.side_effect = [missing, {"CredentialBlob": url.encode("utf-16-le")}]
        real_handle = alerts.handle
        with tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, {"win32cred": win32cred}), patch(
                "windows_app.login_enabled", return_value=False), patch("windows_app.alerts.handle") as handle:
            monitor = self.monitor(Path(folder))
            handle.side_effect = lambda request: {"ok": True} if request["op"] == "test" else real_handle(request)
            dialog = PreferencesDialog(None, False, monitor.preferences, allow_login=True, monitor=monitor)
            self.addCleanup(dialog.deleteLater)
            self.assertFalse(dialog.bark.isChecked())
            self.assertFalse(dialog.bark_test.isEnabled())
            dialog.bark_url.setText("http://example.invalid/MockDeviceKey")
            dialog.bark_save.click()
            win32cred.CredWrite.assert_not_called()
            dialog.bark_url.setText(url)
            self.assertNotIn("MockDeviceKey", dialog.bark_url.displayText())
            monitor.bark_queue.append([{"title": "A queued alert"}])
            dialog.bark_save.click()
            self.assertFalse(monitor.bark_queue)
            self.assertEqual(dialog.bark_url.text(), "")
            credential, flags = win32cred.CredWrite.call_args.args
            self.assertEqual((credential["TargetName"], credential["CredentialBlob"], flags),
                             (BARK_TARGET, url, 0))
            self.assertTrue(dialog.bark_test.isEnabled())
            self.assertFalse(dialog.bark.isChecked())
            dialog.bark_test.click()
            self.assertFalse(dialog.bark_url.isEnabled())
            self.assertFalse(dialog.bark_remove.isEnabled())
            self.assertTrue(monitor.bark_worker.wait(3000))
            self.app.processEvents()
            self.assertIn("accepted the test", dialog.bark_feedback.text())
            self.assertEqual(handle.call_args.args[0]["url"], url)
            dialog.bark.setChecked(True)
            dialog.event_controls["queued"].setChecked(True)
            dialog.event_controls["completed"].setChecked(False)
            for key, value in dialog.values().items():
                monitor.preferences.set(key, value)
            monitor.preferences.storage.sync()
            self.assertIn("queued", monitor.preferences.alert_events())
            self.assertNotIn("completed", monitor.preferences.alert_events())
            self.assertNotIn("MockDeviceKey", (Path(folder) / "windows-ui.ini").read_text(encoding="utf-8"))
            dialog.bark_remove.click()
            win32cred.CredDelete.assert_called_once_with(BARK_TARGET, win32cred.CRED_TYPE_GENERIC, 0)
            self.assertFalse(monitor.preferences.get("bark"))
            self.assertFalse(dialog.bark_test.isEnabled())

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
