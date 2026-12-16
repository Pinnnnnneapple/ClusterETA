"""Presentation and snapshot formatting for the Windows desktop client."""

import math
import re
from datetime import datetime
from html import escape

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QPoint, QPointF, QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPalette, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QProgressBar, QPushButton, QTableView, QVBoxLayout, QWidget,
)

from predict import FRESH_SECONDS


APP_NAME = "ClusterETA"
MISSING = "—"
STATES = {
    "failed": ("失败", "Failed", "#b42b42", "#ff8294"),
    "stalled": ("停滞", "Stalled", "#975200", "#f4b563"),
    "running": ("运行中", "Running", "#087466", "#61d9c3"),
    "queued": ("排队中", "Queued", "#245ab0", "#92b9ff"),
    "paused": ("已暂停", "Paused", "#7446a8", "#d3b1ff"),
    "stale": ("状态过期", "Stale", "#526478", "#a0b3c7"),
    "unknown": ("未知", "Unknown", "#526478", "#a0b3c7"),
    "completed": ("已完成", "Completed", "#257141", "#8bdd9f"),
    "resolved": ("已解决", "Resolved", "#526478", "#a0b3c7"),
}
STATE_ORDER = {state: order for order, state in enumerate(STATES)}
DIAGNOSTICS = {
    "连接超时": "Connection timed out", "SSH 连接失败": "SSH connection failed",
    "找不到 SSH 客户端": "SSH client not found", "采集失败": "Collection failed",
    "简报读取失败": "Summary unavailable", "项目简报": "Project summary",
    "进度记录的时间或数值不一致": "Inconsistent progress timestamps or values",
    "进度记录缺少时间": "Missing progress timestamp",
    "进度记录晚于当前时间": "Progress timestamp is in the future",
    "进度记录已过期": "Stale progress", "无法核实检查点": "Checkpoint unavailable",
    "检查点估算，未验收": "Checkpoint estimate, pending verification",
    "轮次记录待核实": "Cycle receipts unverified", "最近一轮耗时异常，待核实": "Last cycle unusually slow",
    "本轮耗时超过近期中位数，等待新记录": "Cycle taking longer than usual; waiting for an update",
    "可能超时": "May time out", "预计耗时超过申请时限": "Forecast exceeds the time limit",
    "未检测到新进度": "No new progress",
}
DIAGNOSTIC_FORMATS = (
    (r"上次更新 (.+)", r"Last update \1"), (r"已发布 ([0-9/]+) 轮", r"Published \1 cycles"),
    (r"近 (\d+) 轮中位耗时 ([0-9.]+) 分钟", r"Median of last \1 cycles: \2 min"),
    (r"第 ([0-9/]+) 代", r"Generation \1"), (r"范围 ([0-9–]+) 分钟", r"Range \1 min"),
    (r"已连续 (\d+) 分钟观察到进度未变", r"No progress for \1 min"),
    (r"按 (\d+) 次同类成功记录估计", r"Based on \1 comparable runs"),
)
DEMO_LABELS = {
    "Coastal winds": "沿海风场", "WRF forecast": "WRF 预报", "River basin": "河流流域",
    "Ensemble member 3": "集合成员 3", "Validation": "结果验收", "Land cover": "土地覆盖",
    "Raster export": "栅格导出", "Prepare inputs": "准备输入", "Check the latest log": "请检查最新日志",
}
PURPOSE_LABELS = {
    "预检": "Preflight", "前置检查": "Prerequisite check", "数据合并": "Data merge",
    "数据准备": "Prepare data", "数据审查": "Data audit", "结果核验": "Validate results",
    "WRF 模拟": "WRF simulation", "评分": "Scoring", "数据下载": "Download data",
    "模型训练": "Train model", "结果评估": "Evaluate results", "后处理": "Postprocess",
    "实验总进度": "Experiment progress",
}
COLUMNS = (
    ("状态", "Status"), ("项目", "Project"), ("用途", "Purpose"), ("集群", "Cluster"),
    ("作业 ID", "Job ID"), ("进度", "Progress"), ("预计剩余", "ETA"),
)
RUNNING, QUEUED, ATTENTION = ("运行中", "Running"), ("排队中", "Queued"), ("需关注", "Attention")


def tr(zh, chinese, english):
    return chinese if zh else english


def number(value):
    if type(value) not in (float, int):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


def fraction(job):
    progress = number(job.get("progress"))
    return None if progress is None else min(1, max(0, progress))


def state_of(job):
    state = job["state"]
    if isinstance(job.get("resolvedBy"), str) and job["resolvedBy"] and state in ("failed", "stale"):
        return "resolved"
    return state if state in STATES else "unknown"


def state_label(state, zh):
    return tr(zh, *STATES[state][:2])


def job_key(job):
    return job["host"], job["id"]


def attention(job):
    return state_of(job) in {"failed", "stalled", "stale", "unknown"}


def parse_snapshot(data):
    if not isinstance(data, dict) or number(data.get("updated")) is None:
        raise ValueError("Invalid snapshot timestamp")
    jobs, errors = data.get("jobs"), data.get("errors")
    if not isinstance(jobs, list) or not isinstance(errors, list):
        raise ValueError("Invalid snapshot contents")
    if any(not isinstance(job, dict) or any(not isinstance(job.get(field), str)
               for field in ("host", "id", "state", "name")) for job in jobs):
        raise ValueError("Invalid job record")
    if any(not isinstance(error, str) for error in errors):
        raise ValueError("Invalid error record")
    return data


def stale_snapshot(snapshot):
    return dict(snapshot, jobs=[dict(job, state="stale", eta=None, eta_spread=None)
                                for job in snapshot["jobs"]])


def current_snapshot(snapshot, now):
    if snapshot is not None and not 0 <= now - snapshot["updated"] <= FRESH_SECONDS:
        return stale_snapshot(snapshot)
    return snapshot


def remaining(job, updated, now):
    eta = number(job.get("eta"))
    age = now - updated
    if state_of(job) != "running" or eta is None or not 0 <= age <= FRESH_SECONDS:
        return None
    return eta - age if 0 < eta - age < 1_000_000_000 else None


def duration(seconds, zh):
    if seconds is None:
        return MISSING
    minutes = int(seconds // 60)
    hours, minutes = divmod(minutes, 60)
    days, day_hours = divmod(hours, 24)
    if days:
        return tr(zh, f"{days} 天 {day_hours} 小时", f"{days}d {day_hours}h")
    if hours:
        return tr(zh, f"{hours} 小时 {minutes} 分钟", f"{hours}h {minutes}m")
    return tr(zh, f"{minutes} 分钟", f"{minutes} min") if minutes else tr(zh, "<1 分钟", "<1 min")


def diagnostic(text, zh):
    if zh:
        return DEMO_LABELS.get(text, text)
    if text in DIAGNOSTICS:
        return DIAGNOSTICS[text]
    for pattern, replacement in DIAGNOSTIC_FORMATS:
        if re.fullmatch(pattern, text):
            return re.sub(pattern, replacement, text)
    return text


def error_text(message, zh):
    prefix, separator, reason = message.rpartition(" · ")
    return prefix + separator + diagnostic(reason, zh)


def display(job, field, zh, demo=False):
    value = job.get(field)
    if field == "purpose" and not value:
        value = job["name"]
    elif field == "project" and not value:
        value = MISSING
    if not isinstance(value, str) or not value:
        return MISSING
    if field == "purpose" and not zh:
        return PURPOSE_LABELS.get(value, value)
    return DEMO_LABELS.get(value, value) if demo and zh else value


def notes_for(job, zh, has_eta):
    notes = job.get("note")
    parts = re.split(r" · |。", notes) if isinstance(notes, str) else []
    if not has_eta:
        parts = [part for part in parts if not (
            part in {"可能超时", "预计耗时超过申请时限"} or
            re.fullmatch(r"(?:范围 |按 \d+ 次同类成功记录估计|近 \d+ 轮中位耗时).*$", part)
        )]
    if job["state"] == "stale":
        parts.insert(0, tr(zh, "上次记录，仅供参考", "Last known data; not a current reading"))
    return " · ".join(diagnostic(part, zh) for part in parts if part)


def make_icon():
    icon = QIcon()
    for size in (16, 20, 24, 32, 48, 64):
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.scale(size / 64, size / 64)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#075e57"))
        painter.drawRoundedRect(2, 2, 60, 60, 15, 15)
        painter.setPen(QPen(QColor("#a7f6e2"), 5, Qt.PenStyle.SolidLine,
                            Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.drawPolyline(QPolygonF([QPointF(12, 38), QPointF(23, 38), QPointF(30, 22),
                                        QPointF(38, 46), QPointF(45, 29), QPointF(52, 29)]))
        painter.end()
        icon.addPixmap(pixmap)
    return icon


def apply_theme(app, dark):
    canvas, panel, line, fg, quiet, accent, selected = (
        ("#121b25", "#1b2937", "#33475c", "#f0f5fb", "#acbed1", "#61d9c3", "#254e52") if dark else
        ("#eff4f8", "#ffffff", "#d4dfe9", "#182c3e", "#526478", "#087466", "#d9f1ec")
    )
    palette = QPalette()
    for role, color in {
        QPalette.ColorRole.Window: canvas, QPalette.ColorRole.Base: panel,
        QPalette.ColorRole.AlternateBase: canvas, QPalette.ColorRole.Button: panel,
        QPalette.ColorRole.WindowText: fg, QPalette.ColorRole.Text: fg,
        QPalette.ColorRole.ButtonText: fg, QPalette.ColorRole.Highlight: selected,
        QPalette.ColorRole.HighlightedText: fg, QPalette.ColorRole.ToolTipBase: panel,
        QPalette.ColorRole.ToolTipText: fg, QPalette.ColorRole.PlaceholderText: quiet,
    }.items():
        palette.setColor(role, QColor(color))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(quiet))
    app.setPalette(palette)
    app.setStyleSheet(f"""
        QFrame[panel="true"] {{ background: {panel}; border: 1px solid {line}; border-radius: 10px; }}
        QFrame#floatPanel {{ background: {panel}; border: 1px solid {line}; border-radius: 12px; }}
        QLabel {{ background: transparent; }}
        QLabel[quiet="true"] {{ color: {quiet}; }}
        QLabel[eyebrow="true"] {{ color: {accent}; font-weight: 700; }}
        QLabel#hero {{ font-size: 25px; font-weight: 700; }}
        QLabel[metric="true"] {{ font-size: 23px; font-weight: 700; }}
        QLabel#inspectorTitle {{ font-size: 17px; font-weight: 700; }}
        QLabel#banner {{ background: {selected}; padding: 8px; border-radius: 6px; }}
        QPushButton, QLineEdit {{ padding: 6px 9px; border: 1px solid {line};
                                 border-radius: 6px; background: {panel}; }}
        QPushButton:focus, QLineEdit:focus {{ border: 1px solid {accent}; }}
        QPushButton:hover:enabled {{ background: {selected}; }}
        QPushButton[primary="true"] {{ background: {selected}; font-weight: 700; }}
        QTableView {{ border: 1px solid {line}; border-radius: 6px; gridline-color: {line}; }}
        QHeaderView::section {{ background: {panel}; padding: 7px 6px; border: none;
                               border-bottom: 1px solid {line}; }}
        QProgressBar {{ border: none; background: {line}; border-radius: 3px; min-height: 5px; max-height: 5px; }}
        QProgressBar::chunk {{ background: {accent}; border-radius: 3px; }}
    """)


def label(text="", **properties):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    for key, value in properties.items():
        widget.setProperty(key, value)
    return widget


def tooltip(text):
    return "<qt>" + escape(text).replace("\n", "<br>") + "</qt>" if text else ""


def natural_key(value):
    return tuple((0, len(part.lstrip("0")), part.lstrip("0")) if index % 2 else (1, part.casefold())
                 for index, part in enumerate(re.split(r"([0-9]+)", value)))


def panel():
    frame = QFrame()
    frame.setProperty("panel", True)
    return frame


def progress_bar():
    bar = QProgressBar()
    bar.setTextVisible(False)
    bar.setRange(0, 1000)
    return bar


def update_text(snapshot, busy, zh):
    if busy:
        return tr(zh, "正在刷新…", "Refreshing…")
    if snapshot is None:
        return tr(zh, "等待首次采集", "Waiting for first refresh")
    try:
        stamp = datetime.fromtimestamp(snapshot["updated"]).strftime("%Y-%m-%d %H:%M")
    except (ValueError, OSError, OverflowError):
        return tr(zh, "更新时间未知", "Update time unavailable")
    return tr(zh, f"上次采集 {stamp}", f"Last collected {stamp}")


class JobsModel(QAbstractTableModel):
    sort_role = Qt.ItemDataRole.UserRole + 1

    def __init__(self, parent):
        super().__init__(parent)
        self.jobs = []
        self.zh = self.dark = self.demo = False
        self.updated = self.now = 0

    def set_snapshot(self, snapshot, zh, dark, now):
        self.beginResetModel()
        self.jobs = snapshot["jobs"] if snapshot else []
        self.updated = snapshot["updated"] if snapshot else now
        self.demo = bool(snapshot and snapshot.get("demo"))
        self.zh, self.dark, self.now = zh, dark, now
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.jobs)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return tr(self.zh, *COLUMNS[section])
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        job, col = self.jobs[index.row()], index.column()
        state = state_of(job)
        if role == Qt.ItemDataRole.ToolTipRole:
            return tooltip(self.data(index, Qt.ItemDataRole.DisplayRole))
        if role == Qt.ItemDataRole.ForegroundRole and col == 0:
            return QColor(STATES[state][3 if self.dark else 2])
        if role in (Qt.ItemDataRole.DisplayRole, self.sort_role):
            sorting = role == self.sort_role
            if col == 0:
                return STATE_ORDER[state] if sorting else state_label(state, self.zh)
            if col in (1, 2, 3, 4):
                value = display(job, ("project", "purpose", "host", "id")[col - 1], self.zh, self.demo)
                if sorting:
                    return natural_key(value) if col == 4 else value.casefold()
                return value
            if col == 5:
                progress = fraction(job)
                return progress if sorting else MISSING if progress is None else f"{progress:.0%}"
            eta = remaining(job, self.updated, self.now)
            return eta if sorting else duration(eta, self.zh)
        return None


class JobsProxy(QSortFilterProxyModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.query = ""
        self.setSortRole(JobsModel.sort_role)

    def set_query(self, query):
        self.query = query.strip().casefold()
        self.invalidateFilter()

    def filterAcceptsRow(self, row, parent):
        model = self.sourceModel()
        job = model.jobs[row]
        return not self.query or any(self.query in value.casefold() for value in (
            *[str(model.data(model.index(row, col))) for col in range(len(COLUMNS))],
            job["name"], str(job.get("retryOf", "")), str(job.get("resolvedBy", "")),
        ))

    def lessThan(self, left, right):
        model = self.sourceModel()
        left_value = model.data(left, self.sortRole())
        right_value = model.data(right, self.sortRole())
        if left_value is None or right_value is None:
            if left_value is right_value:
                return False
            return (right_value is None) == (self.sortOrder() == Qt.SortOrder.AscendingOrder)
        return left_value < right_value


class Details(QWidget):
    refresh_requested = Signal()
    setup_requested = Signal()
    preferences_requested = Signal()
    float_requested = Signal()

    def __init__(self):
        super().__init__()
        self.resize(900, 640)
        self.setMinimumSize(680, 500)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 18, 22, 18)
        outer.setSpacing(10)
        top = QHBoxLayout()
        brand = QVBoxLayout()
        brand.addWidget(label(APP_NAME, eyebrow=True))
        self.title = label()
        self.title.setObjectName("hero")
        brand.addWidget(self.title)
        top.addLayout(brand, 1)
        self.float_button, self.settings_button, self.setup_button, self.refresh_button = (QPushButton() for _ in range(4))
        self.refresh_button.setProperty("primary", True)
        for button, signal in ((self.float_button, self.float_requested),
                               (self.settings_button, self.preferences_requested),
                               (self.setup_button, self.setup_requested),
                               (self.refresh_button, self.refresh_requested)):
            button.clicked.connect(signal.emit)
            top.addWidget(button)
        outer.addLayout(top)
        metrics = QHBoxLayout()
        self.metrics = []
        for _ in range(3):
            card = panel()
            layout = QVBoxLayout(card)
            name, count = label(quiet=True), label(metric=True)
            layout.addWidget(name)
            layout.addWidget(count)
            metrics.addWidget(card, 1)
            self.metrics.append((name, count))
        outer.addLayout(metrics)
        self.banner = label()
        self.banner.setObjectName("banner")
        self.banner.setWordWrap(True)
        self.banner.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        outer.addWidget(self.banner)
        controls = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.updated_text = label(quiet=True)
        controls.addWidget(self.search, 1)
        controls.addWidget(self.updated_text)
        outer.addLayout(controls)
        self.model = JobsModel(self)
        self.proxy = JobsProxy(self)
        self.proxy.setSourceModel(self.model)
        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(29)
        self.table.horizontalHeader().setMinimumSectionSize(66)
        for column in range(len(COLUMNS)):
            mode = QHeaderView.ResizeMode.Stretch if column in (1, 2) else QHeaderView.ResizeMode.ResizeToContents
            self.table.horizontalHeader().setSectionResizeMode(column, mode)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.table.selectionModel().currentRowChanged.connect(self.show_job)
        self.search.textChanged.connect(self.filter_jobs)
        outer.addWidget(self.table, 1)
        self.inspector = panel()
        inspector_layout = QGridLayout(self.inspector)
        self.inspector_title = label()
        self.inspector_title.setObjectName("inspectorTitle")
        self.identity = label(quiet=True)
        self.job_metrics = label()
        self.job_progress = progress_bar()
        self.job_notes = label(quiet=True)
        self.job_notes.setWordWrap(True)
        for row, widget in enumerate((self.inspector_title, self.identity, self.job_metrics,
                                      self.job_progress, self.job_notes)):
            if isinstance(widget, QLabel):
                widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                widget.setWordWrap(True)
            inspector_layout.addWidget(widget, row, 0)
        outer.addWidget(self.inspector)

    def job_at(self, index):
        if index.isValid():
            return self.model.jobs[self.proxy.mapToSource(index).row()]
        return None

    def filter_jobs(self, text):
        self.proxy.set_query(text)
        if not self.table.currentIndex().isValid() and self.proxy.rowCount():
            self.table.selectRow(0)
        self.show_job(self.table.currentIndex())

    def render(self, snapshot, zh, dark, busy, error, floating, now):
        selected = self.job_at(self.table.currentIndex())
        selected_key = job_key(selected) if selected else None
        self.setWindowTitle(tr(zh, "ClusterETA · 作业详情", "ClusterETA · Job details"))
        self.title.setText(tr(zh, "集群作业", "Cluster jobs"))
        self.float_button.setText(tr(zh, "隐藏浮窗", "Hide float") if floating else tr(zh, "显示浮窗", "Show float"))
        self.settings_button.setText(tr(zh, "偏好设置", "Preferences"))
        self.setup_button.setText(tr(zh, "集群设置", "Cluster setup"))
        self.refresh_button.setText(tr(zh, "正在刷新…", "Refreshing…") if busy else tr(zh, "立即刷新", "Refresh now"))
        self.refresh_button.setEnabled(not busy)
        self.search.setPlaceholderText(tr(zh, "搜索项目、作业 ID 或集群", "Search project, job ID or cluster"))
        self.search.setAccessibleName(self.search.placeholderText())
        self.updated_text.setText(update_text(snapshot, busy, zh))
        jobs = snapshot["jobs"] if snapshot else []
        scheduler_jobs = [job for job in jobs if not job["id"].startswith("@")]
        counts = (sum(state_of(job) == "running" for job in scheduler_jobs),
                  sum(state_of(job) == "queued" for job in scheduler_jobs),
                  sum(attention(job) for job in scheduler_jobs))
        for (name, count), wording, value in zip(self.metrics, (RUNNING, QUEUED, ATTENTION), counts):
            name.setText(tr(zh, *wording))
            count.setText(str(value))
        messages = []
        if snapshot and snapshot.get("demo"):
            messages.append(tr(zh, "离线演示 · 示例作业，不连接集群", "Offline demo · Sample jobs, no cluster connections"))
        if error:
            messages.append(error)
        errors = snapshot["errors"] if snapshot else []
        messages.extend(error_text(item, zh) for item in errors[:3])
        if len(errors) > 3:
            messages.append(tr(zh, f"另有 {len(errors) - 3} 个采集错误", f"{len(errors) - 3} more collection errors"))
        self.banner.setText("\n".join(messages))
        self.banner.setToolTip(tooltip("\n".join(error_text(item, zh) for item in errors)))
        self.banner.setVisible(bool(messages))
        self.model.set_snapshot(snapshot, zh, dark, now)
        if self.proxy.rowCount():
            row = next((row for row, job in enumerate(jobs) if job_key(job) == selected_key), None)
            mapped = self.proxy.mapFromSource(self.model.index(row, 0)) if row is not None else QModelIndex()
            self.table.selectRow(mapped.row() if mapped.isValid() else 0)
        self.show_job(self.table.currentIndex())

    def show_job(self, index):
        job = self.job_at(index)
        zh, demo = self.model.zh, self.model.demo
        if job is None:
            self.inspector_title.setText(tr(zh, "没有匹配的作业", "No matching jobs") if self.search.text() else
                                         tr(zh, "没有作业记录", "No job records"))
            for widget in (self.identity, self.job_metrics, self.job_progress, self.job_notes):
                widget.hide()
            return
        self.inspector_title.setText(" · ".join(display(job, field, zh, demo) for field in ("project", "purpose")))
        self.identity.setText(f"{job['host']}  /  {job['id']}  /  {job['name']}")
        progress = fraction(job)
        eta = remaining(job, self.model.updated, self.model.now)
        parts = [state_label(state_of(job), zh), tr(zh, "进度", "Progress") + " " +
                 (MISSING if progress is None else f"{progress:.0%}"),
                 tr(zh, "预计剩余", "ETA") + " " + duration(eta, zh)]
        done, total = number(job.get("done")), number(job.get("total"))
        if done is not None and total is not None and 0 <= done <= total and total > 0:
            parts[1] += f" ({done:g}/{total:g})"
        self.job_metrics.setText("   ·   ".join(parts))
        notes = [notes_for(job, zh, eta is not None)]
        if job.get("resolvedBy"):
            notes.append(tr(zh, f"已由重试 {job['resolvedBy']} 解决", f"Resolved by retry {job['resolvedBy']}"))
        if job.get("retryOf"):
            notes.append(tr(zh, f"重试自 {job['retryOf']}", f"Retry of {job['retryOf']}"))
        self.job_notes.setText(" · ".join(filter(None, notes)))
        self.identity.show()
        self.job_metrics.show()
        self.job_notes.setVisible(bool(self.job_notes.text()))
        self.job_progress.setVisible(progress is not None)
        if progress is not None:
            self.job_progress.setValue(round(progress * 1000))


class DragHandle(QWidget):
    moved = Signal(QPoint)
    drag_finished = Signal()

    def __init__(self):
        super().__init__()
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.offset = None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.offset = event.globalPosition().toPoint() - self.window().pos()
            event.accept()

    def mouseMoveEvent(self, event):
        if self.offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.moved.emit(event.globalPosition().toPoint() - self.offset)
            event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.offset is not None:
            self.offset = None
            self.drag_finished.emit()
            event.accept()


class FloatWindow(QWidget):
    details_requested = Signal()
    hide_requested = Signal()
    position_changed = Signal(QPoint)

    def __init__(self):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint |
                         Qt.WindowType.WindowStaysOnTopHint)
        self.setWindowTitle(APP_NAME)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedWidth(335)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        frame = QFrame()
        frame.setObjectName("floatPanel")
        outer.addWidget(frame)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(13, 10, 13, 10)
        layout.setSpacing(6)
        header = QHBoxLayout()
        self.handle = DragHandle()
        handle_layout = QHBoxLayout(self.handle)
        handle_layout.setContentsMargins(0, 0, 0, 0)
        mark = label()
        mark.setPixmap(make_icon().pixmap(20, 20))
        title_label = label(APP_NAME, eyebrow=True)
        for widget in (mark, title_label):
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            handle_layout.addWidget(widget)
        handle_layout.addStretch(1)
        self.handle.moved.connect(self.move)
        self.handle.drag_finished.connect(lambda: self.position_changed.emit(self.pos()))
        self.open_button, self.close_button = QPushButton(), QPushButton("×")
        self.close_button.setFixedWidth(30)
        self.open_button.clicked.connect(self.details_requested.emit)
        self.close_button.clicked.connect(self.hide_requested.emit)
        header.addWidget(self.handle, 1)
        header.addWidget(self.open_button)
        header.addWidget(self.close_button)
        layout.addLayout(header)
        self.summary = label(quiet=True)
        layout.addWidget(self.summary)
        self.rows = []
        for _ in range(3):
            card = panel()
            card_layout = QVBoxLayout(card)
            card_layout.setSpacing(4)
            name, status, bar = label(), label(quiet=True), progress_bar()
            card_layout.addWidget(name)
            card_layout.addWidget(status)
            card_layout.addWidget(bar)
            layout.addWidget(card)
            self.rows.append((card, name, status, bar))
        self.footer = label(quiet=True)
        layout.addWidget(self.footer)
        self.layout().setSizeConstraint(QVBoxLayout.SizeConstraint.SetFixedSize)

    def render(self, snapshot, zh, busy, error, now):
        self.open_button.setText(tr(zh, "详情", "Details"))
        self.close_button.setAccessibleName(tr(zh, "隐藏浮窗", "Hide float"))
        self.handle.setToolTip(tr(zh, "拖动移动浮窗", "Drag to move the floating window"))
        jobs = snapshot["jobs"] if snapshot else []
        demo = bool(snapshot and snapshot.get("demo"))
        failures = len(snapshot["errors"]) if snapshot else 0
        alerts = sum(attention(job) and not job["id"].startswith("@") for job in jobs)
        if demo:
            summary = tr(zh, "离线演示", "Offline demo")
        elif failures or error:
            summary = tr(zh, "采集有异常 · 查看详情", "Collection issues · See details")
        elif not jobs:
            summary = tr(zh, "暂无作业", "No jobs to show")
        else:
            summary = tr(zh, f"{len(jobs)} 条记录 · {alerts} 项需关注", f"{len(jobs)} records · {alerts} need attention")
        self.summary.setText(summary)
        updated = snapshot["updated"] if snapshot else now
        candidates = [job for job in jobs if state_of(job) not in {"resolved", "completed"}]
        candidates.sort(key=lambda job: (STATE_ORDER[state_of(job)],
                                         remaining(job, updated, now) or math.inf))
        for row, (card, name, status, bar) in enumerate(self.rows):
            card.setVisible(row < len(candidates))
            if row >= len(candidates):
                continue
            job = candidates[row]
            title = " · ".join(display(job, field, zh, demo) for field in ("project", "purpose"))
            name.setToolTip(tooltip(title))
            name.setText(name.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, 278))
            eta, progress = remaining(job, updated, now), fraction(job)
            parts = [job["host"], state_label(state_of(job), zh)]
            if eta is not None:
                parts.append(duration(eta, zh))
            if progress is not None:
                parts.append(f"{progress:.0%}")
            text = " · ".join(parts)
            status.setToolTip(tooltip(text))
            status.setText(status.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, 278))
            bar.setVisible(progress is not None)
            if progress is not None:
                bar.setValue(round(progress * 1000))
        self.footer.setText(update_text(snapshot, busy, zh))
