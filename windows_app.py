"""ClusterETA's Windows desktop entry point. Run with --demo to work offline."""

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from collections import Counter, deque
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QDir, QEvent, QLocale, QLockFile, QObject, QPoint, QSettings, QSize, QThread, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGridLayout, QGroupBox, QHBoxLayout, QLineEdit,
    QMenu, QMessageBox, QPushButton, QSpinBox, QSystemTrayIcon, QVBoxLayout,
)

import alerts
import collect
import settings
from demo import demo_snapshot
from win_views import (
    APP_NAME, Details, FloatWindow, apply_theme, current_snapshot,
    job_key, label, make_icon, number, parse_snapshot, stale_snapshot, tr,
)


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
DEFAULT_PREFS = {"language": "system", "theme": "system", "refresh": 10, "float": True, "notifications": True,
                 "bark": False, "alert_events": ",".join(event for event in alerts.EVENTS if event in alerts.DEFAULT_EVENTS)}
BARK_TARGET = "ClusterETA/Bark"
ERROR_NOT_FOUND = 1168
FAILURE_STATUSES = {"handled", "removed"}


def failure_keys(jobs):
    counts = Counter(map(job_key, jobs))
    keys = {}
    for job in jobs:
        host, identifier = identity = job_key(job)
        failed = job["state"] == "failed" or (job["state"] == "stale" and job.get("_staleFailure") is True)
        if counts[identity] != 1 or not host or not identifier or not job["name"] or job.get("resolvedBy") or not failed:
            continue
        submitted, finished = (number(job.get(field)) for field in ("submitted", "finished"))
        attempt, start = (job.get(field) if isinstance(job.get(field), str) else ""
                          for field in ("attempt", "start_hint"))
        if not (submitted or finished or attempt or start):
            continue
        # Include terminal evidence when present so a requeued job may fail again under the same ID.
        signature = (host, identifier, job["name"], submitted, attempt, start, finished)
        if identifier.startswith("@"):
            stamp = number(job.get("stamp"))
            if identifier.startswith(("@array:", "@group:")) or not attempt.strip() or stamp is None or stamp <= 0:
                continue
            generation = job.get("generation")
            signature += (generation if type(generation) is int else None, stamp)
        keys[identity] = hashlib.sha256(json.dumps(signature).encode("ascii")).hexdigest()
    return keys


class BarkCredential:
    @staticmethod
    def read():
        import win32cred

        try:
            entry = win32cred.CredRead(BARK_TARGET, win32cred.CRED_TYPE_GENERIC, 0)
        except Exception as exc:
            if getattr(exc, "winerror", None) == ERROR_NOT_FOUND:
                return None
            raise
        return entry["CredentialBlob"].decode("utf-16-le")

    @staticmethod
    def save(url):
        import win32cred

        win32cred.CredWrite({"TargetName": BARK_TARGET, "Type": win32cred.CRED_TYPE_GENERIC,
                            "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
                            "CredentialBlob": url, "UserName": APP_NAME}, 0)

    @staticmethod
    def remove():
        import win32cred

        try:
            win32cred.CredDelete(BARK_TARGET, win32cred.CRED_TYPE_GENERIC, 0)
        except Exception as exc:
            if getattr(exc, "winerror", None) != ERROR_NOT_FOUND:
                raise


def autostart_command(executable=None, script=None, frozen=None):
    executable = Path(executable or sys.executable).absolute()
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    if frozen:
        return f'"{executable}" --background'
    pythonw = executable.with_name("pythonw.exe")
    if pythonw.is_file():
        executable = pythonw
    script = Path(script or __file__).resolve()
    return f'"{executable}" "{script}" --background'


def login_enabled():
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, APP_NAME)
    except FileNotFoundError:
        return False
    return isinstance(value, str) and value.casefold() == autostart_command().casefold()


def set_login(enabled):
    import winreg

    if enabled:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, autostart_command())
    else:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as key:
                value, _ = winreg.QueryValueEx(key, APP_NAME)
                if isinstance(value, str) and value.casefold() == autostart_command().casefold():
                    winreg.DeleteValue(key, APP_NAME)
        except FileNotFoundError:
            pass


def instance_lock():
    home = QDir.homePath().casefold() if os.name == "nt" else QDir.homePath()
    user = hashlib.sha256(home.encode("utf-8")).hexdigest()[:16]
    lock = QLockFile(str(Path(QDir.tempPath()) / f"clustereta-{user}.lock"))
    lock.setStaleLockTime(0)
    return lock


class Preferences:
    def __init__(self, directory=None):
        self.storage = QSettings(str(directory / "windows-ui.ini"), QSettings.Format.IniFormat) if directory else None
        self.values = DEFAULT_PREFS.copy()
        self.position = None
        self.failure_history = {}
        if self.storage is not None:
            for key, default in self.values.items():
                try:
                    self.values[key] = self.storage.value(key, default, type=type(default))
                except (ValueError, TypeError):
                    continue
            position = self.storage.value("position")
            if isinstance(position, QPoint):
                self.position = position
            try:
                history = json.loads(self.storage.value("failure_history", "{}", type=str))
            except (ValueError, TypeError, RecursionError):
                history = {}
            if isinstance(history, dict):
                self.failure_history = {key: row for key, row in history.items()
                                        if len(key) == 64 and isinstance(row, dict)
                                        and isinstance(row.get("status"), str) and row["status"] in FAILURE_STATUSES
                                        and all(isinstance(row.get(field), str)
                                                for field in ("host", "id", "name", "time"))}
        self.values["refresh"] = min(60, max(1, self.values["refresh"]))

    def get(self, key):
        return self.values[key]

    def set(self, key, value):
        if key not in DEFAULT_PREFS:
            raise KeyError(key)
        self.values[key] = value
        if self.storage is not None:
            self.storage.setValue(key, value)

    def move(self, position):
        self.position = position
        if self.storage is not None:
            self.storage.setValue("position", position)

    def alert_events(self):
        selected = self.get("alert_events").split(",")
        return [event for event in alerts.EVENTS if event in selected]

    def record_failure(self, key, status, job=None):
        history = self.failure_history.copy()
        history.pop(key, None)
        if status != "restore":
            history[key] = {field: job[field] for field in ("host", "id", "name")}
            history[key].update(status=status, time=datetime.now().astimezone().isoformat(timespec="seconds"))
        if self.storage is not None:
            self.storage.setValue("failure_history", json.dumps(history))
            self.storage.sync()
            if self.storage.status() != QSettings.Status.NoError:
                self.storage.setValue("failure_history", json.dumps(self.failure_history))
                return False
        self.failure_history = history
        return True


class PreferencesDialog(QDialog):
    def __init__(self, parent, zh, preferences, allow_login, monitor=None):
        super().__init__(parent)
        self.zh = zh
        self.preferences = preferences
        self.monitor = monitor
        self.bark_available = monitor is not None and allow_login
        self.bark_busy = False
        self.bark_saved = False
        self.setWindowTitle(tr(zh, "偏好设置", "Preferences"))
        self.setMinimumWidth(350)
        self.controls = {}
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        for key, title, options in (
            ("language", ("语言", "Language"), (("system", ("跟随系统", "System")),
                                                ("zh", ("中文", "中文")), ("en", ("English", "English")))),
            ("theme", ("外观", "Appearance"), (("system", ("跟随系统", "System")),
                                                 ("light", ("浅色", "Light")), ("dark", ("深色", "Dark")))),
        ):
            control = QComboBox()
            for value, wording in options:
                control.addItem(tr(zh, *wording), value)
            control.setCurrentIndex(max(0, control.findData(preferences.get(key))))
            form.addRow(tr(zh, *title), control)
            self.controls[key] = control
        refresh = QSpinBox()
        refresh.setRange(1, 60)
        refresh.setSuffix(tr(zh, " 分钟", " min"))
        refresh.setValue(preferences.get("refresh"))
        form.addRow(tr(zh, "自动刷新", "Auto-refresh"), refresh)
        self.controls["refresh"] = refresh
        for key, wording in (("float", ("显示浮窗", "Show floating window")),
                             ("notifications", ("显示 Windows 作业通知", "Show Windows job notifications"))):
            check = QCheckBox(tr(zh, *wording))
            check.setChecked(preferences.get(key))
            form.addRow(check)
            self.controls[key] = check
        self.login = None
        self.original_login = False
        if allow_login:
            try:
                self.original_login = login_enabled()
            except OSError:
                form.addRow(label(tr(zh, "无法读取登录启动设置", "Could not read the login setting")))
            else:
                self.login = QCheckBox(tr(zh, "登录 Windows 时启动", "Start when I sign in to Windows"))
                self.login.setChecked(self.original_login)
                form.addRow(self.login)
        layout.addWidget(self.alert_controls())
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText(tr(zh, "保存", "Save"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr(zh, "取消", "Cancel"))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def alert_controls(self):
        zh = self.zh
        group = QGroupBox(tr(zh, "作业通知", "Job alerts"))
        layout = QVBoxLayout(group)
        layout.addWidget(label(tr(zh, "两种通知渠道的事件", "Events for both channels")))
        grid = QGridLayout()
        self.event_controls = {}
        selected = self.preferences.alert_events()
        labels = dict(alerts.LABELS, failed=("失败或中断", "Failed or interrupted"))
        for index, event in enumerate(alerts.EVENTS):
            check = QCheckBox(tr(zh, *labels[event]))
            check.setChecked(event in selected)
            grid.addWidget(check, index // 2, index % 2)
            self.event_controls[event] = check
        layout.addLayout(grid)
        self.bark = QCheckBox(tr(zh, "用 Bark 发送到 iPhone", "Send to iPhone with Bark"))
        layout.addWidget(self.bark)
        description = label(tr(zh, "Bark 会收到作业通知正文。推送网址保存在 Windows 凭据管理器。",
                               "Bark receives the job alert text. Windows Credential Manager stores the push URL."), quiet=True)
        description.setWordWrap(True)
        layout.addWidget(description)
        self.bark_url = QLineEdit()
        self.bark_url.setEchoMode(QLineEdit.EchoMode.Password)
        self.bark_url.setInputMethodHints(Qt.InputMethodHint.ImhSensitiveData | Qt.InputMethodHint.ImhNoPredictiveText)
        self.bark_url.setAccessibleName(tr(zh, "Bark 推送网址", "Bark push URL"))
        self.bark_url.textChanged.connect(self.update_bark_controls)
        layout.addWidget(self.bark_url)
        row = QHBoxLayout()
        for name, wording, action in (("save", ("保存网址", "Save URL"), self.save_bark),
                                      ("remove", ("删除网址", "Remove URL"), self.remove_bark),
                                      ("test", ("测试 Bark", "Test Bark"), self.test_bark)):
            button = QPushButton(tr(zh, *wording))
            button.setAutoDefault(False)
            button.clicked.connect(action)
            setattr(self, "bark_" + name, button)
            row.addWidget(button)
        layout.addLayout(row)
        self.bark_feedback = label(quiet=True)
        self.bark_feedback.setWordWrap(True)
        self.bark_feedback.hide()
        layout.addWidget(self.bark_feedback)
        if self.bark_available:
            self.monitor.bark_test_finished.connect(self.show_bark_test_result)
            self.monitor.bark_activity_changed.connect(self.update_bark_controls)
            try:
                self.bark_saved = BarkCredential.read() is not None
            except Exception:
                self.bark_saved = None
                self.credential_error()
        self.bark.setChecked(self.bark_saved is not False and self.preferences.get("bark"))
        self.update_bark_controls()
        return group

    def update_bark_controls(self):
        enabled = self.bark_available and not self.bark_busy and self.monitor.bark_worker is None
        editing = bool(self.bark_url.text().strip())
        self.bark.setEnabled(enabled and bool(self.bark_saved))
        self.bark_url.setEnabled(enabled)
        self.bark_url.setPlaceholderText(tr(self.zh, "已保存 · 粘贴可替换", "Saved · Paste to replace") if self.bark_saved
                                         else tr(self.zh, "粘贴 Bark 推送网址", "Paste Bark push URL"))
        self.bark_save.setEnabled(enabled and editing)
        self.bark_remove.setEnabled(enabled and bool(self.bark_saved))
        self.bark_test.setEnabled(enabled and bool(self.bark_saved) and not editing)

    def bark_message(self, zh, en):
        self.bark_feedback.setText(tr(self.zh, zh, en))
        self.bark_feedback.show()

    def credential_error(self):
        self.bark_message("无法访问 Windows 凭据管理器。", "Could not access Windows Credential Manager.")

    def save_bark(self):
        if not self.bark_save.isEnabled():
            return
        url = self.bark_url.text().strip()
        if not alerts.handle({"op": "validate", "url": url})["ok"]:
            self.bark_message("请粘贴 Bark 中完整的 HTTPS 推送网址。", "Paste the full HTTPS push URL from Bark.")
            return
        try:
            BarkCredential.save(url)
        except Exception:
            self.credential_error()
            return
        self.monitor.bark_queue.clear()
        self.bark_saved = True
        self.bark_url.clear()
        self.bark_message("Bark 网址已保存。", "Bark URL saved.")

    def remove_bark(self):
        if not self.bark_remove.isEnabled():
            return
        try:
            BarkCredential.remove()
        except Exception:
            self.credential_error()
            return
        self.bark_saved = False
        self.bark.setChecked(False)
        self.monitor.bark_queue.clear()
        self.preferences.set("bark", False)
        self.bark_url.clear()
        self.update_bark_controls()
        self.bark_message("Bark 网址已删除。", "Bark URL removed.")

    def test_bark(self):
        if not self.bark_test.isEnabled():
            return
        self.bark_busy = self.monitor.start_bark("test")
        self.update_bark_controls()
        if self.bark_busy:
            self.bark_message("正在发送测试…", "Sending test…")
        else:
            self.bark_message("Bark 正在发送，请稍后重试。", "Bark is busy. Try again shortly.")

    def show_bark_test_result(self, ok):
        if not self.bark_busy:
            return
        self.bark_busy = False
        self.update_bark_controls()
        if ok:
            self.bark_message("Bark 已接收测试请求，请查看 iPhone。", "Bark accepted the test. Check your iPhone.")
        else:
            self.bark_message("Bark 测试发送失败，请检查已保存的网址后重试。",
                              "Could not send the Bark test. Check the saved URL and try again.")

    def values(self):
        return {"language": self.controls["language"].currentData(), "theme": self.controls["theme"].currentData(),
                "refresh": self.controls["refresh"].value(), "float": self.controls["float"].isChecked(),
                "notifications": self.controls["notifications"].isChecked(), "bark": self.bark.isChecked(),
                "alert_events": ",".join(event for event, check in self.event_controls.items() if check.isChecked())}


class BarkDelivery(QThread):
    def __init__(self, parent, operation, zh, notices=None):
        super().__init__(parent)
        self.operation, self.zh, self.notices = operation, zh, notices
        self.ok = False

    def run(self):
        try:
            url = BarkCredential.read()
            if url is not None:
                self.ok = alerts.handle({"op": self.operation, "zh": self.zh, "url": url, "notices": self.notices})["ok"]
        except Exception:
            self.ok = False


class Collection(QThread):
    def __init__(self, parent):
        super().__init__(parent)
        self.snapshot = None
        self.error = None

    def run(self):
        try:
            self.snapshot = parse_snapshot(collect.main())
        except collect.CollectionBusyError:
            self.error = "busy"
        except settings.ConfigError:
            self.error = "config"
        except Exception:
            self.error = "collection"


class Monitor(QObject):
    bark_test_finished = Signal(bool)
    bark_activity_changed = Signal()

    def __init__(self, app, directory=None, demo=False, tray_enabled=True):
        super().__init__(app)
        self.app, self.directory, self.demo = app, directory, demo
        self.preferences = Preferences(None if demo else directory)
        self.observed_alerts = {}
        self.alert_error = False
        self.bark_worker = None
        self.bark_queue = deque()
        self.snapshot = None
        self.error = None
        self.worker = None
        self.closing = False
        self.setup_open = False
        self.tray = self.menu = None
        self.menu_actions = {}
        self.float_placed = False
        self.details, self.floating = Details(), FloatWindow()
        self.icon = make_icon()
        self.app.setWindowIcon(self.icon)
        self.details.installEventFilter(self)
        self.details.refresh_requested.connect(self.refresh)
        self.details.setup_requested.connect(self.configure)
        self.details.preferences_requested.connect(self.edit_preferences)
        self.details.float_requested.connect(self.toggle_float)
        self.details.disposition_requested.connect(self.change_failure)
        self.floating.details_requested.connect(self.open_details)
        self.floating.hide_requested.connect(self.toggle_float)
        self.floating.move_requested.connect(self.place_float)
        self.floating.position_changed.connect(self.save_position)
        if tray_enabled and QSystemTrayIcon.isSystemTrayAvailable():
            self.install_tray()
        self.auto = QTimer(self)
        self.auto.timeout.connect(self.refresh)
        self.clock = QTimer(self)
        self.clock.setInterval(30_000)
        self.clock.timeout.connect(self.render)
        self.screen_layout_timer = QTimer(self)
        self.screen_layout_timer.setSingleShot(True)
        self.screen_layout_timer.timeout.connect(self.fit_windows)
        for screen in self.app.screens():
            self.watch_screen(screen)
        self.app.screenAdded.connect(self.watch_screen)
        self.app.screenRemoved.connect(self.schedule_window_fit)
        self.app.primaryScreenChanged.connect(self.schedule_window_fit)
        self.app.styleHints().colorSchemeChanged.connect(self.apply_preferences)
        self.apply_preferences()

    @property
    def zh(self):
        value = self.preferences.get("language")
        return value == "zh" or (value not in ("en", "zh") and QLocale.system().name().startswith("zh"))

    @property
    def dark(self):
        value = self.preferences.get("theme")
        return value == "dark" or (value != "light" and self.app.styleHints().colorScheme() == Qt.ColorScheme.Dark)

    def install_tray(self):
        self.menu = QMenu()
        for key, callback in (("details", self.open_details), ("float", self.toggle_float),
                              ("refresh", self.refresh), ("preferences", self.edit_preferences),
                              ("setup", self.configure), ("quit", self.request_quit)):
            if key in {"preferences", "quit"}:
                self.menu.addSeparator()
            action = self.menu.addAction("")
            action.triggered.connect(callback)
            self.menu_actions[key] = action
        self.tray = QSystemTrayIcon(self.icon, self)
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self.tray_activated)

    def tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.open_details()

    def apply_preferences(self, *_):
        apply_theme(self.app, self.dark)
        self.auto.setInterval(self.preferences.get("refresh") * 60_000)
        self.render()

    def start(self, background=False, setup_automation=None):
        if self.demo:
            self.snapshot = demo_snapshot()
        elif not (self.directory / "config.json").is_file():
            if not self.configure(first_run=True, automation=setup_automation):
                return False
        else:
            self.load_cache()
            self.refresh()
        self.run_ui(background)
        return True

    def run_ui(self, background):
        if self.tray is not None:
            self.tray.show()
        self.show_float(self.preferences.get("float"))
        if not background or self.tray is None or self.demo:
            self.open_details()
        if not self.demo:
            self.auto.start()
        self.clock.start()
        self.render()

    def load_cache(self):
        try:
            raw = (self.directory / "snapshot.json").read_text(encoding="utf-8")
            self.snapshot = stale_snapshot(parse_snapshot(json.loads(raw)))
        except FileNotFoundError:
            pass
        except (ValueError, OSError, RecursionError):
            self.error = "cache"

    def configure(self, *, first_run=False, automation=None):
        if self.directory is None or self.worker is not None or self.setup_open or self.closing:
            return False
        from win_setup import SetupDialog

        self.setup_open = True
        try:
            dialog = SetupDialog(self.visible_parent(), self.zh)
            if automation is not None:
                QTimer.singleShot(0, lambda: automation(dialog))
            result = dialog.exec()
            demo_requested = dialog.demo_requested
            dialog.deleteLater()
        finally:
            self.setup_open = False
        if demo_requested:
            self.demo = True
            self.preferences = Preferences()
            self.auto.stop()
            self.snapshot = demo_snapshot()
            self.error = None
            self.observed_alerts = {}
            self.alert_error = False
            self.bark_queue.clear()
            self.apply_preferences()
            if not first_run:
                self.run_ui(False)
            return True
        if result != QDialog.DialogCode.Accepted:
            return False
        was_demo = self.demo
        if was_demo:
            self.demo = False
            self.preferences = Preferences(self.directory)
            self.apply_preferences()
            self.show_float(self.preferences.get("float"))
            self.auto.start()
        self.observed_alerts = {}
        self.alert_error = False
        self.bark_queue.clear()
        self.snapshot = None
        self.error = None
        self.refresh()
        return True

    def visible_parent(self):
        return self.details if self.details.isVisible() else None

    def edit_preferences(self):
        dialog = PreferencesDialog(self.visible_parent(), self.zh, self.preferences,
                                   allow_login=sys.platform == "win32" and not self.demo, monitor=self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            if dialog.login is not None and dialog.login.isChecked() != dialog.original_login:
                try:
                    set_login(dialog.login.isChecked())
                except OSError:
                    QMessageBox.warning(dialog, APP_NAME, tr(self.zh, "无法修改登录启动设置。", "Could not change the login setting."))
            for key, value in dialog.values().items():
                self.preferences.set(key, value)
            if not self.preferences.get("bark"):
                self.bark_queue.clear()
            self.show_float(self.preferences.get("float"))
            self.apply_preferences()
        dialog.deleteLater()

    def refresh(self):
        if self.worker is not None or self.setup_open or self.closing:
            return
        if self.demo:
            self.snapshot = demo_snapshot()
            self.render()
            return
        self.worker = Collection(self)
        self.worker.finished.connect(self.collection_finished)
        self.worker.start()
        self.render()

    def collection_finished(self):
        worker = self.worker
        self.snapshot = worker.snapshot if worker.snapshot is not None else self.snapshot
        self.error = worker.error
        self.worker = None
        worker.deleteLater()
        if self.closing:
            if self.bark_worker is None:
                self.app.quit()
            return
        if self.error:
            if self.snapshot is not None and self.error != "busy":
                self.snapshot = stale_snapshot(self.snapshot)
        elif worker.snapshot is not None:
            self.observe_alerts(worker.snapshot)
        self.render()

    def observe_alerts(self, snapshot):
        if (self.demo or snapshot.get("demo") or snapshot.get("isDemo") or
                not 0 <= time.time() - snapshot["updated"] <= alerts.MAX_SNAPSHOT_AGE):
            return
        try:
            result = alerts.handle({"op": "observe", "snapshot": self.with_failure_history(snapshot, for_alerts=True),
                                    "previous": self.observed_alerts,
                                    "events": self.preferences.alert_events(), "zh": self.zh})
            self.observed_alerts = result["previous"]
            notices = result["notices"]
        except Exception:
            self.alert_error = True
            return
        self.alert_error = False
        if not notices:
            return
        if self.preferences.get("bark") and not self.start_bark("send", notices):
            self.bark_queue.append(notices)
        if self.tray is not None and self.preferences.get("notifications") and self.tray.supportsMessages():
            self.notify(notices)

    def start_bark(self, operation, notices=None):
        if self.demo or self.closing or self.bark_worker is not None:
            return False
        self.bark_worker = BarkDelivery(self, operation, self.zh, notices)
        self.bark_worker.finished.connect(self.bark_finished)
        self.bark_worker.start()
        self.bark_activity_changed.emit()
        return True

    def bark_finished(self):
        worker = self.bark_worker
        self.bark_worker = None
        worker.deleteLater()
        if worker.operation == "test":
            self.bark_test_finished.emit(worker.ok)
        if self.closing:
            if self.worker is None:
                self.app.quit()
        elif self.demo or not self.preferences.get("bark"):
            self.bark_queue.clear()
        elif self.bark_queue:
            self.start_bark("send", self.bark_queue.popleft())
        self.bark_activity_changed.emit()

    def notify(self, notices):
        zh = self.zh
        title = notices[0]["title"] if len(notices) == 1 else tr(zh, "ClusterETA · 作业状态更新", "ClusterETA · Job updates")
        message = (notices[0].get("localBody") or notices[0]["body"]) if len(notices) == 1 else "\n".join(
            f"{notice['title'].removeprefix('ClusterETA · ')} · {notice.get('localBody') or notice['body']}" for notice in notices[:3])
        if len(notices) > 3:
            message += tr(zh, f"\n另有 {len(notices) - 3} 项", f"\n{len(notices) - 3} more")
        icon = (QSystemTrayIcon.MessageIcon.Warning if any(notice["level"] == "warning" for notice in notices)
                else QSystemTrayIcon.MessageIcon.Information)
        self.tray.showMessage(title, message, icon)

    def open_details(self):
        self.details.showNormal()
        self.fit_details()
        self.details.raise_()
        self.details.activateWindow()

    def toggle_float(self):
        visible = not self.floating.isVisible()
        self.preferences.set("float", visible)
        self.show_float(visible)
        self.render()

    def show_float(self, visible):
        if visible:
            self.floating.adjustSize()
            self.place_float(self.floating.pos() if self.float_placed else self.preferences.position)
            self.float_placed = True
        self.floating.setVisible(visible)

    def watch_screen(self, screen):
        screen.availableGeometryChanged.connect(self.schedule_window_fit)
        screen.geometryChanged.connect(self.schedule_window_fit)
        screen.logicalDotsPerInchChanged.connect(self.schedule_window_fit)
        self.schedule_window_fit()

    def schedule_window_fit(self, *_):
        self.screen_layout_timer.start(0)

    def work_area(self, frame, anchor=None):
        if anchor is not None:
            screen = self.app.screenAt(anchor)
            if screen is not None:
                return screen.availableGeometry(), True
        if frame is not None:
            screens = [(frame.intersected(screen.geometry()), screen) for screen in self.app.screens()]
            if screens:
                overlap, screen = max(screens, key=lambda item: item[0].width() * item[0].height())
                if not overlap.isEmpty():
                    return screen.availableGeometry(), True
        primary = self.app.primaryScreen()
        return (primary.availableGeometry() if primary is not None else None), False

    @staticmethod
    def bounded_position(position, size, area):
        return QPoint(max(area.left(), min(position.x(), area.right() - size.width() + 1)),
                      max(area.top(), min(position.y(), area.bottom() - size.height() + 1)))

    def place_float(self, position, anchor=None):
        frame = self.floating.frameGeometry() if position is not None else None
        if frame is not None:
            frame.moveTopLeft(position)
        area, matched = self.work_area(frame, anchor)
        if anchor is not None and not matched:
            area, matched = self.work_area(self.floating.frameGeometry())
        if area is None:
            return
        self.floating.fit_width(area.width())
        width, height = self.floating.width(), self.floating.height()
        if not matched:
            position = QPoint(area.right() - width - 20, area.top() + 30)
        self.floating.move(self.bounded_position(position, QSize(width, height), area))

    def fit_details(self):
        if not self.details.isVisible() or self.details.isMaximized() or self.details.isMinimized():
            return
        frame = self.details.frameGeometry()
        area, matched = self.work_area(frame)
        if area is None:
            return
        margins = frame.size() - self.details.size()
        available = (area.size() - margins).expandedTo(QSize(1, 1))
        self.details.setMinimumSize(QSize(680, 500).boundedTo(available))
        self.details.resize(self.details.size().boundedTo(available))
        frame = self.details.frameGeometry()
        position = frame.topLeft() if matched else area.center() - QPoint(frame.width() // 2, frame.height() // 2)
        self.details.move(self.bounded_position(position, frame.size(), area))

    def fit_windows(self):
        if self.floating.isVisible():
            self.floating.adjustSize()
            self.place_float(self.floating.pos())
        self.fit_details()

    def save_position(self, position):
        self.place_float(position)
        self.preferences.move(self.floating.pos())

    def change_failure(self, key, status):
        job = None
        if status in FAILURE_STATUSES and self.snapshot is not None:
            keys = failure_keys(self.snapshot["jobs"])
            job = next((row for row in self.snapshot["jobs"] if keys.get(job_key(row)) == key), None)
            if job is None:
                return
        elif status != "restore" or key not in self.preferences.failure_history:
            return
        if not self.preferences.record_failure(key, status, job):
            QMessageBox.warning(self.details, APP_NAME, tr(self.zh, "无法保存失败处理记录。", "Could not save failure history."))
        self.render()

    def with_failure_history(self, snapshot, *, for_alerts=False):
        if snapshot is None:
            return None
        keys = failure_keys(snapshot["jobs"])
        jobs = []
        for job in snapshot["jobs"]:
            key = keys.get(job_key(job))
            if key is None:
                jobs.append(job)
                continue
            history = self.preferences.failure_history.get(key)
            if for_alerts:
                jobs.append(dict(job, locallyHandled=True) if history and job["state"] == "failed" else job)
            elif history is None or history["status"] != "removed":
                jobs.append(dict(job, _failureKey=key, locallyHandled=history is not None))
        return dict(snapshot, jobs=jobs)

    def eventFilter(self, watched, event):
        if watched is self.details and event.type() == QEvent.Type.WindowStateChange:
            self.schedule_window_fit()
        if watched is self.details and event.type() == QEvent.Type.Close and self.tray is None:
            if self.setup_open:
                event.ignore()
                return True
            self.request_quit()
            if self.closing:
                event.ignore()
                return True
        return super().eventFilter(watched, event)

    def request_quit(self):
        if self.setup_open:
            return
        self.auto.stop()
        if self.worker is not None or self.bark_worker is not None:
            self.closing = True
            self.render()
        else:
            self.app.quit()

    def error_text(self):
        zh = self.zh
        if self.closing:
            return tr(zh, "等待当前操作结束后退出。", "Waiting for the current operation to finish before quitting.")
        messages = {
            "busy": ("另一采集器正在刷新，稍后重试。", "Another collector is refreshing. Try again shortly."),
            "config": ("配置无法读取，请检查集群设置。", "Configuration unavailable. Check cluster setup."),
            "cache": ("无法读取上次记录，请刷新。", "Last saved records could not be read. Refresh to try again."),
            "collection": ("采集失败 · 保留上次记录。", "Refresh failed · Last known data retained."),
        }
        if self.error in messages:
            return tr(zh, *messages[self.error])
        return tr(zh, "无法检查作业通知。", "Job alerts could not be checked.") if self.alert_error else ""

    def render(self):
        now = time.time()
        snapshot = self.with_failure_history(current_snapshot(self.snapshot, now))
        zh, error, busy = self.zh, self.error_text(), self.worker is not None
        self.details.render(snapshot, zh, self.dark, busy, error, self.floating.isVisible(), now,
                            failure_history=self.preferences.failure_history)
        self.details.setup_button.setEnabled(not busy and not self.closing and self.directory is not None)
        self.floating.render(snapshot, zh, busy, error, now, dark=self.dark)
        if self.floating.isVisible():
            self.floating.adjustSize()
            self.place_float(self.floating.pos())
        if self.tray is not None:
            words = {"details": ("作业详情", "Job details"), "refresh": ("立即刷新", "Refresh now"),
                     "preferences": ("偏好设置", "Preferences"), "setup": ("集群设置", "Cluster setup"),
                     "quit": ("退出", "Quit")}
            words["float"] = ("隐藏浮窗", "Hide float") if self.floating.isVisible() else ("显示浮窗", "Show float")
            if busy:
                words["refresh"] = ("正在刷新…", "Refreshing…")
            for key, action in self.menu_actions.items():
                action.setText(tr(zh, *words[key]))
            self.menu_actions["refresh"].setEnabled(not busy and not self.closing)
            self.menu_actions["setup"].setEnabled(not busy and not self.closing and self.directory is not None)
            self.tray.setToolTip(APP_NAME + " · " + self.floating.summary.property("fullText"))


def _report_smoke_exception(stage):
    import traceback

    message = f"{stage} smoke test failed\n{traceback.format_exc()}"
    if sys.stderr is not None:
        print(message, file=sys.stderr)
    log = os.environ.get("CLUSTERETA_SMOKE_LOG")
    if log:
        with Path(log).open("x", encoding="utf-8") as stream:
            stream.write(message)


def smoke_test(app, directory):
    monitor = Monitor(app, directory=directory, tray_enabled=False)
    result = 1

    def choose_demo(dialog):
        button = next((button for button in dialog.findChildren(QPushButton)
                       if "demo" in button.objectName().casefold() or
                       "demo" in button.text().casefold() or "演示" in button.text()), None)
        if button is None or not button.isVisible() or not button.isEnabled():
            dialog.reject()
        else:
            button.click()
            if not dialog.demo_requested:
                dialog.reject()

    def check():
        nonlocal result
        try:
            if not monitor.start(setup_automation=choose_demo) or not monitor.demo:
                return
            app.processEvents()
            details, floating = monitor.details, monitor.floating
            if not details.isVisible() or not floating.isVisible() or details.proxy.rowCount() < 2:
                return
            details.search.setText("1040")
            details.table.selectRow(0)
            if "1040" not in details.identity.text() or "1039" not in details.job_notes.text():
                return
            floating.close_button.click()
            if floating.isVisible():
                return
            details.float_button.click()
            if not floating.isVisible() or not floating.windowFlags() & Qt.WindowType.WindowStaysOnTopHint:
                return
            details.hide()
            floating.open_button.click()
            if not details.isVisible():
                return
            previous = monitor.snapshot
            details.refresh_button.click()
            if (previous is monitor.snapshot or not monitor.snapshot.get("demo") or monitor.worker is not None or
                    (directory.exists() and any(directory.iterdir()))):
                return
            result = 0
        except Exception:
            _report_smoke_exception("UI")
        finally:
            monitor.clock.stop()
            monitor.details.hide()
            monitor.floating.hide()
            monitor.details.deleteLater()
            monitor.floating.deleteLater()
            monitor.deleteLater()
            app.quit()

    QTimer.singleShot(0, check)
    app.exec()
    return result



def collection_smoke(directory):
    """Refresh from synthetic local and SSH records without using the network."""
    from datetime import datetime, timezone
    from socket import gethostname
    from subprocess import CompletedProcess
    from unittest.mock import patch

    directory.mkdir()
    directory = directory.resolve(strict=True)
    receipt = directory / "status.json"
    now = datetime.now(timezone.utc)
    stamp = now.isoformat()
    if getattr(sys, "frozen", False):
        script = Path(sys.executable).name
    else:
        script = Path(__file__).name
    body = json.dumps({
        "host": gethostname(), "pid": os.getpid(), "started_utc": stamp, "updated_utc": stamp,
        "status": "running", "phase": "sample", "done": 1, "total": 2,
    }).encode("utf-8")
    if sys.platform == "win32":
        import pywintypes
        import win32api
        import win32con
        import win32file
        import win32security
        from win_background import _process_sid

        # An elevated test runner can default to a group owner for new files.
        owner = win32security.ConvertStringSidToSid(_process_sid(win32api.GetCurrentProcess()))
        security = pywintypes.SECURITY_ATTRIBUTES()
        security.SECURITY_DESCRIPTOR.SetSecurityDescriptorOwner(owner, False)
        handle = win32file.CreateFile(str(receipt), win32con.GENERIC_WRITE, 0, security,
                                      win32con.CREATE_NEW, win32con.FILE_ATTRIBUTE_NORMAL, None)
        try:
            if win32file.WriteFile(handle, body) != (0, len(body)):
                raise OSError("Could not write collection smoke receipt")
        finally:
            handle.Close()
    else:
        receipt.write_bytes(body)
    (directory / "config.json").write_text(json.dumps({
        "backgroundTasks": [{
            "id": "smoke-local", "name": "Local sample", "file": receipt.name,
            "script": script, "args": ["--smoke-test"], "expected": {"started_utc": stamp}, "total": 2,
        }],
        "hosts": [{
            "name": "Offline", "target": "offline-host", "scheduler": "slurm",
            "backgroundTasks": [{
                "id": "smoke-remote", "name": "Remote sample", "file": "/tmp/smoke-status.json",
                "script": "worker.py", "args": [], "expected": {"started_utc": stamp}, "total": 4,
            }],
        }],
    }), encoding="utf-8")

    def fake_ssh(command, *, input, **options):
        if (command[-2:] != ["offline-host", "python3 -B -"] or not options.get("capture_output")
                or b"def probe(" not in input or b"def background_rows(" not in input):
            raise ValueError("Unexpected SSH smoke invocation")
        rows = {
            "scheduler": [{"id": "17", "name": "Scheduled sample", "state": "queued"}],
            "background": [{
                "id": "bg-smoke-remote", "state": "running", "done": 3, "total": 4,
                "stamp": now.timestamp(), "attempt": "offline-attempt",
            }],
        }
        stdout = b"SSH banner\nHPC_RESULT=" + json.dumps(rows).encode("utf-8") + b"\n"
        return CompletedProcess(command, 0, stdout, b"")

    with patch.object(collect, "ssh_executable", return_value="offline-ssh"), patch.object(
            collect.subprocess, "run", side_effect=fake_ssh) as ssh:
        result = parse_snapshot(collect.main())
    jobs = {job["id"]: job for job in result["jobs"]}
    if ssh.call_count != 1 or set(jobs) != {"17", "bg-smoke-remote", "bg-smoke-local"}:
        raise ValueError(f"Collection smoke got {ssh.call_count} SSH calls and job IDs {sorted(jobs)}")
    if result["errors"]:
        raise ValueError(f"Collection smoke reported {result['errors']}")
    for job_id, expected in (
            ("17", ("queued", None)), ("bg-smoke-remote", ("running", 0.75)), ("bg-smoke-local", ("running", 0.5))):
        job = jobs[job_id]
        actual = (job["state"], job.get("progress"))
        if actual != expected:
            if job_id == "bg-smoke-local":
                # Surface receipt API errors that the collector presents as an unknown state.
                from sources import _owned_bytes

                _owned_bytes(receipt, len(body))
            raise ValueError(f"Collection smoke got {actual} for {job_id}, expected {expected}. {job.get('note', '')}")
    if not (directory / "snapshot.json").is_file():
        raise OSError("Collection smoke snapshot was not written")


def make_app():
    app = QApplication([sys.argv[0]])
    app.setApplicationName(APP_NAME)
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


def main(argv=None):
    parser = argparse.ArgumentParser(prog=APP_NAME)
    parser.add_argument("--demo", action="store_true", help="show offline sample jobs")
    parser.add_argument("--background", action="store_true", help="start without opening the details window")
    parser.add_argument("--smoke-test", action="store_true", help="exercise the UI and collector offline and exit")
    args = parser.parse_args(argv)
    if args.smoke_test:
        variables = ("HPC_DATA", "HOME", "USERPROFILE", "QT_QPA_PLATFORM")
        original = {variable: os.environ.get(variable) for variable in variables}
        try:
            with tempfile.TemporaryDirectory(prefix="clustereta-smoke-") as root:
                # The collector checks Windows handle paths against their canonical spelling.
                root = Path(root).resolve(strict=True)
                home, directory = root / "home", root / "data"
                home.mkdir()
                os.environ.update(HOME=str(home), USERPROFILE=str(home), HPC_DATA=str(directory),
                                  QT_QPA_PLATFORM="offscreen")
                result = smoke_test(make_app(), directory)
                if result != 0:
                    return result
                try:
                    collection_smoke(directory)
                except Exception:
                    _report_smoke_exception("Collection")
                    return 2
                return 0
        finally:
            for variable, value in original.items():
                if value is None:
                    os.environ.pop(variable, None)
                else:
                    os.environ[variable] = value
    app = make_app()
    lock = instance_lock()
    if not lock.tryLock(0):
        if lock.error() == QLockFile.LockError.LockFailedError:
            return 0
        QMessageBox.warning(None, APP_NAME, tr(QLocale.system().name().startswith("zh"),
                                               "无法取得应用锁。", "Could not acquire the application lock."))
        return 1
    try:
        directory = None if args.demo else settings.data_dir()
        monitor = Monitor(app, directory, args.demo)
        if not monitor.start(args.background):
            return 0
        return app.exec()
    except settings.ConfigError as exc:
        QMessageBox.warning(None, APP_NAME, str(exc))
        return 1
    finally:
        lock.unlock()


if __name__ == "__main__":
    raise SystemExit(main())
