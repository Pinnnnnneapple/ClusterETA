"""Windows desktop onboarding through the shared, read-only setup probe."""

from pathlib import Path

from PySide6.QtCore import QThread, Qt, Slot
from PySide6.QtWidgets import (QComboBox, QDialog, QFileDialog, QFormLayout, QGroupBox,
                               QHBoxLayout, QLabel, QLineEdit, QProgressBar, QPushButton,
                               QToolButton, QVBoxLayout, QWidget)

from collect import SSHClientMissingError
import setup_host


class _SaveThread(QThread):
    def __init__(self, request, parent):
        super().__init__(parent)
        self.request = request
        self.result = None

    def run(self):
        self.result = setup_host.request(self.request)


class SetupDialog(QDialog):
    def __init__(self, parent, zh: bool):
        super().__init__(parent)
        self.zh = zh
        self.demo_requested = False
        self._worker = None
        self._terminal = None
        self.setWindowTitle(self.tr_text("ClusterETA setup", "ClusterETA 连接设置"))
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(14)
        heading = QLabel(self.tr_text("Connect to a cluster", "连接集群"))
        title_font = heading.font()
        title_font.setPointSize(19)
        title_font.setBold(True)
        heading.setFont(title_font)
        layout.addWidget(heading)
        layout.addWidget(self._text(
            "ClusterETA reads the job queue over SSH. It does not submit or cancel jobs.",
            "ClusterETA 通过 SSH 读取作业队列，不会提交或取消作业。"))

        listing = setup_host.request({"action": "list"})
        self._config_ok = listing["status"] == "ok"
        self._hosts = {host["name"]: host for host in listing.get("hosts", [])}
        self._body = QWidget()
        body = QVBoxLayout(self._body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(12)
        layout.addWidget(self._body)

        connection = QGroupBox(self.tr_text("SSH connection", "SSH 连接"))
        form = QFormLayout(connection)
        form.setVerticalSpacing(9)
        self.saved = QComboBox()
        self.saved.addItem(self.tr_text("Add a server", "添加服务器"), "")
        for name in self._hosts:
            self.saved.addItem(name, name)
        if self._hosts:
            form.addRow(self.tr_text("Connection", "连接"), self.saved)
        else:
            self.saved.setVisible(False)

        self.server = QComboBox()
        self.server.setEditable(True)
        self.server.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.server.addItems(listing.get("aliases", []))
        self.server.setCurrentIndex(-1)
        self.server.lineEdit().setPlaceholderText("cluster-alias / login.example.edu")
        form.addRow(self.tr_text("Server or SSH alias", "服务器或 SSH 别名"), self.server)

        self.username = QLineEdit()
        self.username.setPlaceholderText(self.tr_text("Optional; or enter user@server above",
                                                       "可留空，也可在上方填 用户名@服务器"))
        form.addRow(self.tr_text("Username", "用户名"), self.username)

        self.identity = QLineEdit()
        self.identity.setPlaceholderText(self.tr_text("Optional; use your existing SSH key",
                                                       "可留空，或选择已有的 SSH 私钥"))
        self.browse = QPushButton(self.tr_text("Browse…", "浏览…"))
        self.browse.clicked.connect(self._pick_identity)
        key_row = QHBoxLayout()
        key_row.addWidget(self.identity, 1)
        key_row.addWidget(self.browse)
        form.addRow(self.tr_text("Private key file", "私钥文件"), key_row)

        self.scheduler = QComboBox()
        for label, value in [(self.tr_text("Auto-detect", "自动检测"), "auto"),
                             ("LSF", "lsf"), ("PBS", "pbs"), ("Slurm", "slurm")]:
            self.scheduler.addItem(label, value)
        form.addRow(self.tr_text("Scheduler", "调度器"), self.scheduler)
        body.addWidget(connection)

        self._verification = QWidget()
        verification = QVBoxLayout(self._verification)
        verification.setContentsMargins(0, 0, 0, 0)
        verification.addWidget(self._text(
            "First connection? Get the SSH host fingerprint from your cluster administrator. "
            "In the SSH window, type yes only if the fingerprints match. "
            "Then use Test & Save; monitoring must work without a prompt.",
            "首次连接？先向集群管理员获取 SSH 主机指纹。在 SSH 窗口中，只有指纹一致才输入 yes。"
            "然后点击「检测并保存」；监控必须能在不弹出提示时连接。"))
        self.verify_button = QPushButton(self.tr_text("Open SSH for fingerprint check…",
                                                       "打开 SSH 核对主机指纹…"))
        self.verify_button.clicked.connect(self._verify_fingerprint)
        verification.addWidget(self.verify_button, alignment=Qt.AlignmentFlag.AlignLeft)
        body.addWidget(self._verification)

        self.advanced_button = QToolButton()
        self.advanced_button.setText(self.tr_text("Advanced: log-based progress", "高级：从日志读取进度"))
        self.advanced_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.advanced_button.setArrowType(Qt.ArrowType.RightArrow)
        self.advanced_button.setCheckable(True)
        self.advanced_button.toggled.connect(self._toggle_advanced)
        body.addWidget(self.advanced_button, alignment=Qt.AlignmentFlag.AlignLeft)
        self.advanced = QWidget()
        advanced_form = QFormLayout(self.advanced)
        advanced_form.setContentsMargins(0, 0, 0, 0)
        self.rule_fields = {}
        for key, label, example in (
            ("pattern", self.tr_text("Job-name pattern", "作业名模式"), "train*"),
            ("file", self.tr_text("Log filename", "日志文件名"), "run.log"),
            ("marker", self.tr_text("Line marker", "行标记"), "Step"),
        ):
            field = QLineEdit()
            field.setPlaceholderText(example)
            self.rule_fields[key] = field
            advanced_form.addRow(label, field)
        advanced_form.addRow(self._text(
            "Fill all three fields, or leave all blank. A log line like Step 3/10 means 30%.",
            "请填写全部三项，或全部留空。日志行 Step 3/10 表示已完成 30%。"))
        self.advanced.hide()
        body.addWidget(self.advanced)

        self.status = self._text("", "")
        self.status.hide()
        layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.hide()
        layout.addWidget(self.progress)

        footer = QHBoxLayout()
        self.demo = QPushButton(self.tr_text("Try offline demo", "试用离线演示"))
        self.demo.clicked.connect(self._choose_demo)
        footer.addWidget(self.demo)
        footer.addStretch()
        self.cancel = QPushButton(self.tr_text("Cancel", "取消"))
        self.cancel.clicked.connect(self.reject)
        footer.addWidget(self.cancel)
        self.save = QPushButton()
        self.save.setDefault(True)
        self.save.clicked.connect(self._begin_save)
        footer.addWidget(self.save)
        layout.addLayout(footer)
        self.saved.currentIndexChanged.connect(self._select_connection)
        self._select_connection()
        self.server.setFocus()

    def tr_text(self, en, zh):
        return zh if self.zh else en

    def _text(self, en, zh):
        label = QLabel(self.tr_text(en, zh))
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        return label

    def _set_status(self, text):
        self.status.setText(text)
        self.status.setVisible(bool(text))

    def _toggle_advanced(self, expanded):
        self.advanced_button.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
        self.advanced.setVisible(expanded)

    def _select_connection(self):
        existing = self._hosts.get(self.saved.currentData())
        for widget in (self.server, self.username, self.identity, self.browse, self.scheduler):
            widget.setEnabled(not existing)
        self.server.setEditText(existing["target"] if existing else "")
        self.username.clear()
        self.identity.clear()
        self.scheduler.setCurrentIndex(self.scheduler.findData(existing["scheduler"] if existing else "auto"))
        self._verification.setVisible(not existing)
        for key, field in self.rule_fields.items():
            field.setText(existing.get(key, "") if existing else "")
        self.advanced_button.setChecked(bool(existing))
        self.save.setText(self.tr_text("Save progress rule", "保存进度规则") if existing else
                          self.tr_text("Test && Save", "检测并保存"))
        self.save.setEnabled(self._config_ok)
        self._set_status("" if self._config_ok else self._error("config"))

    def _pick_identity(self):
        path, _ = QFileDialog.getOpenFileName(self, self.tr_text("Choose a private key", "选择 SSH 私钥"),
                                              str(Path.home() / ".ssh"))
        if path:
            self.identity.setText(path)

    def _connection(self):
        target = self.server.currentText().strip()
        username = self.username.text().strip()
        if username:
            if "@" in target or "@" in username:
                self._set_status(self.tr_text("Enter the username once: in its own field or as user@server.",
                                               "用户名只填一次：可单独填写，也可用 用户名@服务器。"))
                return None
            target = f"{username}@{target}"
        if not setup_host.usable_target(target):
            self._set_status(self._error("target"))
            return None
        return target, self.identity.text()

    def _verify_fingerprint(self):
        connection = self._connection()
        if connection is None:
            return
        if self._terminal is not None and self._terminal.poll() is None:
            self._set_status(self.tr_text("Use the SSH window that is already open.", "请使用已打开的 SSH 窗口。"))
            return
        target, value = connection
        try:
            identity = setup_host.identity_path(value)
        except ValueError:
            self._set_status(self._error("identity"))
            return
        try:
            self._terminal = setup_host.launch_fingerprint_terminal(target, identity)
        except SSHClientMissingError:
            self._set_status(self._error("missingSSH"))
        except OSError:
            self._set_status(self._error("terminal"))
        else:
            self._set_status(self.tr_text("Check the fingerprint in the SSH window, then return here.",
                                           "请在 SSH 窗口核对指纹，完成后回到此处。"))

    def _begin_save(self):
        if self._worker is not None or not self._config_ok:
            return
        request = {key: field.text().strip() for key, field in self.rule_fields.items()}
        if any(request.values()):
            try:
                setup_host.validate_log_rule(request)
            except ValueError:
                self.advanced_button.setChecked(True)
                self._set_status(self._error("rule"))
                return
        request.update(action="save", existing=self.saved.currentData())
        if not request["existing"]:
            connection = self._connection()
            if connection is None:
                return
            target, identity = connection
            request.update(target=target, identity=identity, scheduler=self.scheduler.currentData())
        self._body.setEnabled(False)
        for button in (self.save, self.demo, self.cancel):
            button.setEnabled(False)
        self.progress.show()
        self._set_status(self.tr_text("Saving the progress rule…", "正在保存进度规则…") if request["existing"] else
                         self.tr_text("Checking the SSH connection and scheduler queue…", "正在检测 SSH 连接并读取调度器队列…"))
        self._worker = _SaveThread(request, self)
        self._worker.finished.connect(self._save_finished)
        self._worker.start()

    @Slot()
    def _save_finished(self):
        worker, self._worker = self._worker, None
        result = worker.result or {"status": "config"}
        worker.deleteLater()
        self.progress.hide()
        self._body.setEnabled(True)
        for button in (self.save, self.demo, self.cancel):
            button.setEnabled(True)
        if result["status"] == "ok":
            self.accept()
        else:
            self._set_status(self._error(result["status"]))

    def _choose_demo(self):
        if self._worker is None:
            self.demo_requested = True
            self.reject()

    def reject(self):
        if self._worker is None:
            super().reject()

    def _error(self, status):
        messages = {
            "target": ("Enter a valid hostname or SSH alias, such as user@login.example.edu.",
                       "请输入有效的服务器地址或 SSH 别名，例如 user@login.example.edu。"),
            "invalid": ("Check the server address, scheduler, and any progress rule.",
                        "请检查服务器地址、调度器和进度规则。"),
            "identity": ("Choose an existing private key file on your computer, or leave the field blank.",
                         "请选择本机已有的 SSH 私钥文件，或留空。"),
            "missingSSH": ("Windows OpenSSH Client is missing. Install it from Windows Optional Features, then try again.",
                           "缺少 Windows OpenSSH 客户端。请在 Windows 的「可选功能」中安装后重试。"),
            "ssh": ("SSH could not connect without prompting. Check the network or VPN, the host fingerprint, "
                    "and your SSH key or agent. ClusterETA does not save passwords.",
                    "SSH 无法免交互连接。请检查网络或 VPN、主机指纹、SSH 私钥或代理。ClusterETA 不保存密码。"),
            "terminal": ("Could not open a Windows SSH console.", "无法打开 Windows SSH 窗口。"),
            "ambiguous": ("More than one scheduler responded. Select the right one and try again.",
                          "检测到多个调度器。请选择正确的调度器后重试。"),
            "unsupported": ("No supported scheduler responded. Check that LSF, PBS, or Slurm is available over SSH.",
                            "未检测到支持的调度器。请确认 SSH 会话中可使用 LSF、PBS 或 Slurm。"),
            "queue": ("Could not read the queue. Check that Python 3 and scheduler commands are available over SSH.",
                      "无法读取队列。请确认 SSH 会话中可使用 Python 3 和调度器命令。"),
            "exists": ("This server or its display name is already saved. Choose it from the Connection list.",
                       "此服务器或其显示名称已保存，请在连接列表中选择。"),
            "rule": ("Use a job-name pattern like train*, a filename like run.log, and a marker like Step, or clear all three.",
                     "请使用类似 train* 的作业名模式、run.log 的文件名及 Step 的标记，或全部清空。"),
            "busy": ("Another operation is using or updating the configuration. Try again shortly.",
                     "另一项操作正在使用或更新配置，请稍后重试。"),
            "config": ("Could not read or save config.json. Check the configuration and folder permissions.",
                       "无法读取或保存 config.json。请检查配置文件及文件夹权限。"),
        }
        return self.tr_text(*messages.get(status, messages["config"]))
