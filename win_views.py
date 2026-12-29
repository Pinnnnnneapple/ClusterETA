"""Presentation and snapshot formatting for the Windows desktop client."""

import math
import re
from collections import Counter
from datetime import datetime
from html import escape
from pathlib import Path

from PySide6.QtCore import QAbstractItemModel, QModelIndex, QPoint, QSignalBlocker, QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMenu, QProgressBar, QPushButton, QSizePolicy, QTreeView, QVBoxLayout, QWidget,
)

from predict import FRESH_SECONDS


APP_NAME = "ClusterETA"
MISSING = "—"
STATES = {
    "failed": ("失败", "Failed", "#b42b42", "#ff8294"),
    "stalled": ("停滞", "Stalled", "#975200", "#f4b563"),
    "running": ("运行中", "Running", "#087466", "#61d9c3"),
    "queued": ("排队中", "Queued", "#245ab0", "#92b9ff"),
    "review": ("待验收", "Pending review", "#816500", "#f3cc59"),
    "pending": ("待启动", "Pending", "#526478", "#a0b3c7"),
    "paused": ("已暂停", "Paused", "#7446a8", "#d3b1ff"),
    "stale": ("状态过期", "Stale", "#526478", "#a0b3c7"),
    "unknown": ("未知", "Unknown", "#526478", "#a0b3c7"),
    "completed": ("已完成", "Completed", "#257141", "#8bdd9f"),
    "ended": ("已结束", "Ended", "#526478", "#a0b3c7"),
    "archived": ("已归档", "Archived", "#526478", "#a0b3c7"),
    "resolved": ("已解决", "Resolved", "#526478", "#a0b3c7"),
    "handled": ("已处理", "Handled", "#526478", "#a0b3c7"),
}
STATE_ORDER = {state: order for order, state in enumerate(STATES)}
INACTIVE_REPORT_STATES = {"archived", "ended", "pending", "review"}
COMPACT_PRIORITY = {"failed": 0, "stalled": 1, "running": 2, "queued": 3, "review": 4}
RECOVERED = ("已恢复运行", "Running after retry", "#816500", "#f3cc59")
DIAGNOSTICS = {
    "连接超时": "Connection timed out", "SSH 连接失败": "SSH connection failed",
    "找不到 SSH 客户端": "SSH client not found", "采集失败": "Collection failed",
    "简报读取失败": "Summary unavailable", "项目简报": "Project summary",
    "进度记录的时间或数值不一致": "Inconsistent progress timestamps or values",
    "进度记录缺少时间": "Missing progress timestamp",
    "进度记录晚于当前时间": "Progress timestamp is in the future",
    "进度记录已过期": "Stale progress", "无法核实检查点": "Checkpoint unavailable",
    "检查点估算，未验收": "Checkpoint estimate, pending verification",
    "计分或验收记录待核实": "Score or acceptance records need verification",
    "部分实时计分记录待核实": "Some live score records need verification",
    "计分进度": "Scoring progress", "科研验收另行核实": "Scientific acceptance tracked separately",
    "调度结束": "Scheduling finished", "结束记录待核实": "Completion record needs verification",
    "轮次记录待核实": "Cycle receipts unverified", "最近一轮耗时异常，待核实": "Last cycle unusually slow",
    "本轮耗时超过近期中位数，等待新记录": "Cycle taking longer than usual; waiting for an update",
    "可能超时": "May time out", "预计耗时超过申请时限": "Forecast exceeds the time limit",
    "未检测到新进度": "No new progress", "已恢复并通过验收": "Recovered and verified",
    "未核实运行，保留原记录": "Run unverified. Original record retained", "已归档": "Archived",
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
ETA_SOURCES = {
    "live": ("实时进度", "Live progress"),
    "history": ("历史记录", "Past runs"),
    "combined": ("实时进度和历史记录", "Live progress and past runs"),
}
ETA_REASONS = {
    "queued": ("开始运行后才能估算", "Estimate available after the job starts"),
    "paused": ("作业已暂停", "The job is paused"),
    "stalled": ("进度停滞", "Progress has stalled"),
    "stale": ("作业状态已过期", "The job status is out of date"),
    "inactive": ("当前作业状态无法估算", "The current job state does not support an estimate"),
    "controller": ("主控任务没有独立计算进度", "The controller has no separate compute progress"),
    "invalid_progress": ("进度记录不一致", "Progress records are inconsistent"),
    "stale_progress": ("进度记录已过期", "The progress record is out of date"),
    "insufficient_samples": ("可比的作业历史记录不足", "Too few comparable past runs"),
    "beyond_history": ("已运行时间超出可比历史记录", "Elapsed time exceeds comparable past runs"),
    "missing_progress": ("缺少可用的进度记录", "No usable progress record"),
    "expired": ("等待更新估算", "Waiting for a new estimate"),
}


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
    if job.get("role") == "controller":
        return None
    progress = number(job.get("progress"))
    return None if progress is None else min(1, max(0, progress))


def state_of(job):
    state = job["state"]
    if isinstance(job.get("resolvedBy"), str) and job["resolvedBy"] and state in ("failed", "stale"):
        return "resolved"
    if job.get("locallyHandled") is True and state in ("failed", "stale"):
        return "handled"
    return state if state in STATES else "unknown"


def state_label(state, zh):
    return tr(zh, *STATES[state][:2])


def job_status(job):
    return RECOVERED if job.get("_retryRunning") else STATES[state_of(job)]


def job_key(job):
    return job["host"], job["id"]


def attention(job):
    return state_of(job) in {"failed", "stalled", "stale", "unknown"}


def compact_priority(job):
    state = state_of(job)
    if job["id"].startswith("@incident:"):
        return 2.5 if state == "failed" else None
    if state == "stale" and job.get("_staleFailure"):
        return COMPACT_PRIORITY["failed"]
    return COMPACT_PRIORITY.get(state)


def compact_issue(job):
    priority = compact_priority(job)
    return priority is not None and priority < COMPACT_PRIORITY["running"]


def is_group(job):
    return job["id"].startswith("@") and job.get("role") == "group"


def partition_jobs(jobs):
    children = {job_key(job): [] for job in jobs if is_group(job)}
    archived_groups = {job_key(job) for job in jobs if is_group(job) and state_of(job) == "archived"}
    roots = []
    for job in jobs:
        parent_id = job.get("parentId")
        parent = (job["host"], parent_id) if isinstance(parent_id, str) else None
        if parent in children and not is_group(job) and (
                parent not in archived_groups or state_of(job) == "archived"):
            children[parent].append(job)
        else:
            roots.append(job)
    return roots, children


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
    jobs = []
    for job in snapshot["jobs"]:
        state = job["state"] if job["state"] in INACTIVE_REPORT_STATES else "stale"
        row = dict(job, state=state, eta=None, eta_spread=None, etaSource=None, etaReason="stale")
        for field in ("recoveringBy", "recoveringFrom", "_retryHidden", "_retryRunning"):
            row.pop(field, None)
        if job["state"] == "failed" and not job.get("resolvedBy"):
            row["_staleFailure"] = True
        if job["id"].startswith("bg-") and str(job.get("resolvedBy") or "").startswith("bg-"):
            row.pop("resolvedBy", None)
            if isinstance(row.get("note"), str):
                row["note"] = " · ".join(part for part in re.split(r" · |。", row["note"]) if part and part != "已恢复并通过验收")
        jobs.append(row)
    return dict(snapshot, jobs=jobs)


def current_snapshot(snapshot, now):
    if snapshot is None:
        return None
    if not 0 <= now - snapshot["updated"] <= FRESH_SECONDS:
        return stale_snapshot(snapshot)
    jobs = snapshot["jobs"]
    if not any(job.get("recoveringFrom") for job in jobs):
        return snapshot
    counts = Counter(map(job_key, jobs))
    unique = {job_key(job): job for job in jobs if counts[job_key(job)] == 1}
    collapsed, running = {}, set()
    for key, retry in unique.items():
        host, identifier = key
        previous_id = retry.get("recoveringFrom")
        if (retry["state"] != "running" or previous_id != retry.get("retryOf")
                or retry.get("etaReason") in ("stale_progress", "invalid_progress")):
            continue
        seen = {identifier}
        chain = []
        # Each failed ancestor points at the live retry, and retryOf walks back one attempt.
        while isinstance(previous_id, str) and previous_id and previous_id not in seen:
            previous_key = host, previous_id
            previous = unique.get(previous_key)
            if (previous is None or previous["state"] != "failed" or previous.get("resolvedBy")
                    or previous.get("recoveringBy") != identifier):
                break
            chain.append(previous_key)
            seen.add(previous_id)
            previous_id = previous.get("retryOf")
        if not chain or (isinstance(previous_id, str) and previous_id in seen):
            continue
        collapsed.update((previous_key, identifier) for previous_key in chain)
        running.add(key)
    presented = []
    for job in jobs:
        key = job_key(job)
        if key in collapsed:
            job = dict(job, _retryHidden=collapsed[key])
        elif key in running:
            job = dict(job, _retryRunning=True)
        presented.append(job)
    return dict(snapshot, jobs=presented)


def remaining(job, updated, now):
    eta = number(job.get("eta"))
    age = now - updated
    if job.get("role") == "controller" or state_of(job) != "running" or eta is None or not 0 <= age <= FRESH_SECONDS:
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


def estimate_details(job, eta, age, zh):
    state = state_of(job)
    if state in INACTIVE_REPORT_STATES or state in {"completed", "failed", "resolved", "handled"}:
        return ""
    if eta is not None:
        source = job.get("etaSource")
        parts = [tr(zh, *ETA_SOURCES[source])] if isinstance(source, str) and source in ETA_SOURCES else []
        spread = job.get("eta_spread")
        if isinstance(spread, list) and len(spread) == 2:
            lower, upper = (number(value) for value in spread)
            if lower is not None and upper is not None and 0 <= lower < upper < 1_000_000_000 and age < upper:
                start = duration(lower - age, zh) if lower > age else "0"
                end = duration(upper - age, zh)
                parts.append(tr(zh, f"范围 {start}–{end}", f"Range {start}–{end}"))
        return " · ".join(parts)

    reason = job.get("etaReason")
    if job["state"] == "stale" or not 0 <= age <= FRESH_SECONDS:
        reason = "stale"
    elif job.get("role") == "controller":
        reason = "controller"
    elif state != "running":
        reason = state if state in ETA_REASONS else "inactive"
    if reason == "insufficient_samples" and is_group(job):
        text = tr(zh, "可比的整组历史记录不足", "Too few comparable runs for the whole group")
    elif reason == "insufficient_samples" and job.get("progressBasis") == "wrf":
        text = tr(zh, "实时估算需至少 3 条近期进度记录，覆盖 30 分钟",
                  "Live estimates need at least 3 recent progress records spanning 30 min")
    elif isinstance(reason, str) and reason in ETA_REASONS:
        text = tr(zh, *ETA_REASONS[reason])
    elif (previous := number(job.get("eta"))) is not None and 0 < previous <= age:
        text = tr(zh, *ETA_REASONS["expired"])
    else:
        text = tr(zh, "缺少估算所需的数据", "Not enough data for an estimate")
    return tr(zh, "剩余未知", "ETA unknown") + " · " + text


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
    if reason in ("连接超时", "SSH 连接失败", "找不到 SSH 客户端"):
        return prefix + separator + tr(zh, "连接异常", "Connection problem") + " · " + diagnostic(reason, zh)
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
        if is_group(job) and value == "作业组":
            return "Job group"
        return PURPOSE_LABELS.get(value, value)
    return DEMO_LABELS.get(value, value) if demo and zh else value


def group_batch(job):
    name = job["name"].strip()
    identifier = job["id"]
    if identifier.startswith("@array:"):
        base = identifier.removeprefix("@array:")
        return f"#{base} {name}" if name and name != base else f"#{base}"
    return name or identifier


def job_title(job, zh, demo):
    if not is_group(job):
        return " · ".join(display(job, field, zh, demo) for field in ("project", "purpose"))
    batch = group_batch(job)
    project = job.get("project")
    if isinstance(project, str):
        project = project.strip()
        if project and project not in (job["name"].strip(), batch):
            return f"{batch} · {project}"
    return batch


def notes_for(job, zh, has_eta):
    notes = job.get("note")
    parts = re.split(r" · |。", notes) if isinstance(notes, str) else []
    if job.get("eta_spread"):
        parts = [part for part in parts if not re.fullmatch(r"范围 [0-9]+–[0-9]+ 分钟", part)]
    if not has_eta:
        parts = [part for part in parts if not (
            part in {"可能超时", "预计耗时超过申请时限"} or
            re.fullmatch(r"(?:范围 |按 \d+ 次同类成功记录估计|近 \d+ 轮中位耗时).*$", part)
        )]
    if job["state"] == "stale":
        parts.insert(0, tr(zh, "上次记录，仅供参考", "Last known data; not a current reading"))
    return " · ".join(diagnostic(part, zh) for part in parts if part)


def unit_label(job, zh):
    unit = job.get("unitIndex")
    return tr(zh, f"单元 #{unit}", f"Unit #{unit}") if type(unit) is int else ""


def running_members(children):
    return [child for child in children if not child["id"].startswith("@") and state_of(child) == "running"]


def group_lines(job, children, zh, updated, now, max_units, *, compact=False):
    lines = []
    generation, generations = number(job.get("generation")), number(job.get("generations"))
    gen_done, gen_size = number(job.get("generationDone")), number(job.get("generationSize"))
    position = []
    if generation is not None:
        value = f"{generation:g}/{generations:g}" if generations is not None else f"{generation:g}"
        position.append(tr(zh, f"第 {value} 代", f"Gen {value}"))
    if gen_done is not None and gen_size is not None:
        position.append(tr(zh, f"本代 {gen_done:g}/{gen_size:g}", f"This gen {gen_done:g}/{gen_size:g}"))
    if position:
        lines.append(" · ".join(position))

    counts = []
    total = number(job.get("total"))
    computed = fraction(job)
    for field, names in (("done", ("已计算", "Computed")), ("accepted", ("已验收", "Accepted"))):
        count = number(job.get(field))
        if count is not None:
            value = f"{count:g}/{total:g}" if total is not None else f"{count:g}"
            if field == "done" and computed is not None:
                value += f" ({computed:.1%})"
            counts.append(f"{tr(zh, *names)} {value}")
        elif field == "done" and computed is not None:
            counts.append(f"{tr(zh, *names)} {computed:.1%}")
    eta = remaining(job, updated, now)
    if eta is not None:
        group_eta = tr(zh, "整组剩余", "Group ETA") + " " + duration(eta, zh)
        if compact:
            source = job.get("etaSource")
            if isinstance(source, str) and source in ETA_SOURCES:
                group_eta += " · " + tr(zh, *ETA_SOURCES[source])
    if counts:
        lines.append(" · ".join(counts))
    if eta is not None:
        lines.append(group_eta)

    running_jobs = running_members(children)
    controllers_running = sum(child.get("role") == "controller" for child in running_jobs)
    workers_running = sum(child.get("role") == "worker" for child in running_jobs)
    others_running = len(running_jobs) - controllers_running - workers_running
    if running_jobs:
        roles = []
        for count, names in ((controllers_running, ("主控", "controller", "controllers")),
                             (workers_running, ("计算", "worker", "workers")),
                             (others_running, ("其他", "other", "other"))):
            if count:
                roles.append(f"{count} {tr(zh, names[0], names[1] if count == 1 else names[2])}")
        lines.append(" · ".join(roles))

    workers = [child for child in children if child.get("role") == "worker"]
    if workers:
        states = [state_of(child) for child in workers]
        queued, failed = states.count("queued"), states.count("failed")
        lines.append(tr(zh, f"{queued} 排队 · {failed} 失败", f"{queued} queued · {failed} failed"))
    needs_attention = compact_issue if compact else attention
    alerts = sum(needs_attention(child) and state_of(child) != "failed" for child in workers)
    alerts += sum(needs_attention(child) for child in children if child.get("role") not in ("worker", "controller"))
    controllers = sorted({state_of(child) for child in children if child.get("role") == "controller"},
                         key=STATE_ORDER.__getitem__)
    activity = []
    if alerts:
        activity.append(tr(zh, f"{alerts} 项需关注", f"{alerts} need attention"))
    if controllers:
        activity.append(tr(zh, "控制器", "Controller") + " " + "/".join(state_label(state, zh) for state in controllers))
    if activity:
        lines.append(" · ".join(activity))

    units = sorted((child for child in running_jobs if child.get("_retryRunning") or
                    (child.get("role") == "worker" and type(child.get("unitIndex")) is int)),
                   key=lambda child: (not child.get("_retryRunning"), number(child.get("unitIndex")) or 0,
                                      natural_key(child["id"])))
    for unit in units[:max_units]:
        recovered = unit.get("_retryRunning")
        wrf = unit.get("progressBasis") == "wrf"
        progress = fraction(unit) if wrf or recovered else None
        eta = remaining(unit, updated, now) if wrf or recovered else None
        value = f"{progress:.0%}" if progress is not None else tr(zh, "进度未知", "Progress unknown")
        parts = [unit_label(unit, zh) or unit["id"]]
        if recovered:
            parts.append(tr(zh, *RECOVERED[:2]))
        parts.append(f"WRF {value}" if wrf else value)
        if eta is not None:
            parts.append(tr(zh, "剩余", "ETA") + " " + duration(eta, zh))
        lines.append(" · ".join(parts))
    if len(units) > max_units:
        extra = len(units) - max_units
        unit = "unit" if extra == 1 else "units"
        lines.append(tr(zh, f"另有 {extra} 个单元运行中", f"{extra} more {unit} running"))
    return lines


def make_icon():
    return QIcon(str(Path(__file__).resolve().parent / "assets" / "ClusterETA.ico"))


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
        QTreeView {{ border: 1px solid {line}; border-radius: 6px; }}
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


def set_float_text(widget, text, limit):
    widget.setProperty("fullText", text)
    widget.setToolTip(tooltip(text))
    metrics = widget.fontMetrics()
    width = max(0, limit)
    trimmed = metrics.elidedText(text, Qt.TextElideMode.ElideRight, width)
    while metrics.horizontalAdvance(trimmed) > limit and width > 0:
        width -= 1
        trimmed = metrics.elidedText(text, Qt.TextElideMode.ElideRight, width)
    widget.setText(trimmed)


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


class JobsModel(QAbstractItemModel):
    sort_role = Qt.ItemDataRole.UserRole + 1

    def __init__(self, parent):
        super().__init__(parent)
        self.roots = []
        self.children = {}
        self.alerts = {}
        self.positions = {}
        self.zh = self.dark = self.demo = False
        self.updated = self.now = 0

    def set_snapshot(self, snapshot, zh, dark, now):
        self.beginResetModel()
        self.roots, self.children = partition_jobs(snapshot["jobs"] if snapshot else [])
        self.alerts = {key: [STATE_ORDER[state_of(job)] for job in jobs if attention(job)]
                       for key, jobs in self.children.items()}
        self.positions = {}
        for row, job in enumerate(self.roots):
            key = job_key(job)
            self.positions[key] = (row, 0)
            for child_row, child in enumerate(self.children.get(key, ())):
                self.positions[job_key(child)] = (child_row, row + 1)
        self.updated = snapshot["updated"] if snapshot else now
        self.demo = bool(snapshot and snapshot.get("demo"))
        self.zh, self.dark, self.now = zh, dark, now
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        if not parent.isValid():
            return len(self.roots)
        if parent.column() != 0 or parent.internalId():
            return 0
        return len(self.children.get(job_key(self.roots[parent.row()]), ()))

    def columnCount(self, parent=QModelIndex()):
        return len(COLUMNS)

    def index(self, row, column, parent=QModelIndex()):
        if not self.hasIndex(row, column, parent):
            return QModelIndex()
        return self.createIndex(row, column, parent.row() + 1 if parent.isValid() else 0)

    def parent(self, index):
        row = index.internalId()
        return self.createIndex(row - 1, 0, 0) if row else QModelIndex()

    def index_for(self, key):
        position = self.positions.get(key)
        return self.createIndex(position[0], 0, position[1]) if position else QModelIndex()

    def job_at(self, index):
        if not index.isValid():
            return None
        parent_row = index.internalId()
        jobs = self.children[job_key(self.roots[parent_row - 1])] if parent_row else self.roots
        return jobs[index.row()]

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return tr(self.zh, *COLUMNS[section])
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        job, col = self.job_at(index), index.column()
        state = state_of(job)
        if role == Qt.ItemDataRole.ToolTipRole:
            details = [self.data(index, Qt.ItemDataRole.DisplayRole)]
            if col == 0 and is_group(job):
                details.extend(group_lines(job, self.children[job_key(job)], self.zh, self.updated, self.now, 2))
            return tooltip("\n".join(details))
        if role == Qt.ItemDataRole.FontRole and is_group(job):
            font = QFont()
            font.setBold(True)
            return font
        if role == Qt.ItemDataRole.ForegroundRole and (col == 0 or state == "handled"):
            return QColor(job_status(job)[3 if self.dark else 2])
        if role in (Qt.ItemDataRole.DisplayRole, self.sort_role):
            sorting = role == self.sort_role
            if col == 0:
                alerts = self.alerts.get(job_key(job), ())
                if sorting:
                    return min(STATE_ORDER[state], *alerts) if alerts else STATE_ORDER[state]
                return tr(self.zh, *job_status(job)[:2]) + (f" · ⚠ {len(alerts)}" if alerts else "")
            if col in (1, 2, 3, 4):
                value = display(job, ("project", "purpose", "host", "id")[col - 1], self.zh, self.demo)
                if col == 2:
                    if is_group(job):
                        value = group_batch(job)
                    elif job.get("role") == "controller":
                        value = tr(self.zh, "控制器", "Controller") + " · " + value
                if sorting:
                    return natural_key(value) if col == 4 else value.casefold()
                return value
            if col == 5:
                progress = fraction(job)
                if sorting:
                    return progress
                if progress is None:
                    return MISSING
                if is_group(job):
                    return f"{progress:.1%}"
                return f"WRF {progress:.0%}" if job.get("progressBasis") == "wrf" else f"{progress:.0%}"
            eta = remaining(job, self.updated, self.now)
            return eta if sorting else duration(eta, self.zh)
        return None


class JobsProxy(QSortFilterProxyModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.query = ""
        self.archive_only = False
        self.setSortRole(JobsModel.sort_role)
        self.setRecursiveFilteringEnabled(True)

    def set_filter(self, query, archive_only):
        self.query = query.strip().casefold()
        self.archive_only = archive_only
        self.invalidateFilter()

    def filterAcceptsRow(self, row, parent):
        model = self.sourceModel()
        job = model.job_at(model.index(row, 0, parent))
        archived = state_of(job) == "archived"
        if self.archive_only and not archived:
            return False
        if not self.query:
            return self.archive_only or not archived
        return self.matches(row, parent) or (parent.isValid() and self.matches(parent.row(), parent.parent()))

    def matches(self, row, parent):
        model = self.sourceModel()
        job = model.job_at(model.index(row, 0, parent))
        return any(self.query in value.casefold() for value in (
            *[str(model.data(model.index(row, col, parent))) for col in range(len(COLUMNS))],
            job["name"], str(job.get("retryOf", "")), str(job.get("resolvedBy", "")),
            str(job.get("group", "")), str(job.get("note", "")), unit_label(job, model.zh),
            display(job, "purpose", model.zh, model.demo),
            tr(model.zh, "作业组", "Job group") if is_group(job) else "",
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


class JobsTree(QTreeView):
    def selectRow(self, row):
        self.setCurrentIndex(self.model().index(row, 0))


class Details(QWidget):
    refresh_requested = Signal()
    setup_requested = Signal()
    preferences_requested = Signal()
    float_requested = Signal()
    disposition_requested = Signal(str, str)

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
        self.archive_filter = QComboBox()
        self.archive_filter.addItems(["", ""])
        self.history_button = QPushButton()
        self.history_menu = QMenu(self.history_button)
        self.history_button.setMenu(self.history_menu)
        self.history_button.hide()
        self.history_entries = {}
        self.retry_history = {}
        self.history_selection = None
        self.history_menu.aboutToShow.connect(self.populate_history)
        self.updated_text = label(quiet=True)
        controls.addWidget(self.search, 1)
        controls.addWidget(self.archive_filter)
        controls.addWidget(self.history_button)
        controls.addWidget(self.updated_text)
        outer.addLayout(controls)
        self.model = JobsModel(self)
        self.proxy = JobsProxy(self)
        self.proxy.setSourceModel(self.model)
        self.group_expansion = {}
        self.search_expansion = {}
        self.table = JobsTree()
        self.table.setModel(self.proxy)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setUniformRowHeights(True)
        self.table.setIndentation(16)
        self.table.header().setStretchLastSection(False)
        self.table.header().setMinimumSectionSize(66)
        for column in range(len(COLUMNS)):
            mode = QHeaderView.ResizeMode.Stretch if column in (1, 2) else QHeaderView.ResizeMode.ResizeToContents
            self.table.header().setSectionResizeMode(column, mode)
        self.table.setSortingEnabled(True)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.open_job_menu)
        self.job_menu = QMenu(self.table)
        self.table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.table.selectionModel().currentRowChanged.connect(self.show_job)
        self.table.expanded.connect(lambda index: self.remember_expansion(index, True))
        self.table.collapsed.connect(lambda index: self.remember_expansion(index, False))
        self.search.textChanged.connect(self.filter_jobs)
        self.archive_filter.currentIndexChanged.connect(self.filter_jobs)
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
        return self.model.job_at(self.proxy.mapToSource(index))

    def open_job_menu(self, position):
        index = self.table.indexAt(position)
        job = self.job_at(index)
        key = job.get("_failureKey") if job else None
        if not key:
            return
        self.table.setCurrentIndex(index)
        self.job_menu.clear()
        zh = self.model.zh
        if state_of(job) == "handled":
            self.job_menu.addAction(tr(zh, "撤销标记", "Undo mark as handled"),
                                    lambda: self.disposition_requested.emit(key, "restore"))
        else:
            self.job_menu.addAction(tr(zh, "标记为已处理", "Mark as handled"),
                                    lambda: self.disposition_requested.emit(key, "handled"))
        self.job_menu.addAction(tr(zh, "从列表移除", "Remove from list"),
                                lambda: self.disposition_requested.emit(key, "removed"))
        self.job_menu.popup(self.table.viewport().mapToGlobal(position))

    def show_history(self, entries, zh):
        self.history_entries = entries
        self.history_button.setText(tr(zh, "失败处理记录", "Failure history"))
        self.history_button.setVisible(bool(entries or self.retry_history))

    def populate_history(self):
        zh = self.model.zh
        self.history_menu.clear()
        for key, row in self.retry_history.items():
            title = f"{row['host']} / {row['id']} / {row['name']}"
            caption = tr(zh, f"查看失败记录 {title}", f"View failed attempt {title}").replace("&", "&&")
            self.history_menu.addAction(caption, lambda _checked=False, key=key: self.show_retry_history(key))
        if self.retry_history and self.history_entries:
            self.history_menu.addSeparator()
        for key, row in reversed(self.history_entries.items()):
            status = (tr(zh, "已移除", "Removed") if row["status"] == "removed"
                      else tr(zh, "已处理", "Handled"))
            stamp = row["time"]
            title = f"{row['host']} / {row['id']} / {row['name']} · {stamp} · {status}"
            caption = tr(zh, f"恢复 {title}", f"Restore {title}").replace("&", "&&")
            self.history_menu.addAction(caption, lambda _checked=False, key=key: self.disposition_requested.emit(key, "restore"))

    def show_retry_history(self, key):
        job = self.retry_history.get(key)
        if job is not None:
            self.table.setCurrentIndex(QModelIndex())
            self.history_selection = key
            self.show_record(job)

    def remember_expansion(self, index, expanded):
        job = self.job_at(index)
        if job is not None and is_group(job):
            expansion = self.search_expansion if self.proxy.query or self.proxy.archive_only else self.group_expansion
            expansion[job_key(job)] = expanded

    def restore_expansion(self):
        searching = bool(self.proxy.query or self.proxy.archive_only)
        expansion = self.search_expansion if searching else self.group_expansion
        with QSignalBlocker(self.table):
            for key, children in self.model.children.items():
                if children:
                    index = self.proxy.mapFromSource(self.model.index_for(key))
                    if index.isValid():
                        show_retry = any(child.get("_retryRunning") for child in children)
                        self.table.setExpanded(index, expansion.get(key, searching or show_retry))

    def restore_selection(self, key):
        index = self.proxy.mapFromSource(self.model.index_for(key))
        if index.parent().isValid() and not self.table.isExpanded(index.parent()):
            index = index.parent()
        if index.isValid():
            self.table.setCurrentIndex(index)
        elif self.proxy.rowCount():
            self.table.selectRow(0)
        else:
            self.table.setCurrentIndex(QModelIndex())
        self.show_job(self.table.currentIndex())

    def filter_jobs(self):
        selected = self.job_at(self.table.currentIndex())
        self.search_expansion.clear()
        self.proxy.set_filter(self.search.text(), self.archive_filter.currentIndex() == 1)
        self.restore_expansion()
        self.restore_selection(job_key(selected) if selected else None)

    def render(self, snapshot, zh, dark, busy, error, floating, now, *, failure_history=None):
        selected = self.job_at(self.table.currentIndex())
        selected_key = job_key(selected) if selected else None
        history_key = self.history_selection
        self.setWindowTitle(tr(zh, "ClusterETA · 作业详情", "ClusterETA · Job details"))
        self.title.setText(tr(zh, "集群作业", "Cluster jobs"))
        self.float_button.setText(tr(zh, "隐藏浮窗", "Hide float") if floating else tr(zh, "显示浮窗", "Show float"))
        self.settings_button.setText(tr(zh, "偏好设置", "Preferences"))
        self.setup_button.setText(tr(zh, "集群设置", "Cluster setup"))
        self.refresh_button.setText(tr(zh, "正在刷新…", "Refreshing…") if busy else tr(zh, "立即刷新", "Refresh now"))
        self.refresh_button.setEnabled(not busy)
        self.search.setPlaceholderText(tr(zh, "搜索项目、作业 ID 或集群", "Search project, job ID or cluster"))
        self.search.setAccessibleName(self.search.placeholderText())
        self.archive_filter.setItemText(0, tr(zh, "作业列表", "Job list"))
        self.archive_filter.setItemText(1, tr(zh, "归档记录", "Archived jobs"))
        self.archive_filter.setAccessibleName(tr(zh, "作业筛选", "Filter jobs"))
        self.updated_text.setText(update_text(snapshot, busy, zh))
        all_jobs = snapshot["jobs"] if snapshot else []
        self.retry_history = {job_key(job): job for job in all_jobs if job.get("_retryHidden")}
        jobs = [job for job in all_jobs if not job.get("_retryHidden")]
        self.show_history(failure_history or {}, zh)
        scheduler_jobs = [job for job in jobs if not job["id"].startswith("@")]
        counts = (sum(state_of(job) == "running" for job in scheduler_jobs),
                  sum(state_of(job) == "queued" for job in scheduler_jobs),
                  sum(attention(job) for job in scheduler_jobs) +
                  sum(state_of(job) == "failed" for job in jobs if job["id"].startswith("@incident:")))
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
        self.model.set_snapshot(dict(snapshot, jobs=jobs) if self.retry_history else snapshot, zh, dark, now)
        self.restore_expansion()
        if history_key in self.retry_history:
            self.show_retry_history(history_key)
        else:
            self.restore_selection(history_key or selected_key)

    def show_job(self, index):
        self.history_selection = None
        self.show_record(self.job_at(index))

    def show_record(self, job):
        zh, demo = self.model.zh, self.model.demo
        if job is None:
            self.inspector_title.setText(tr(zh, "没有匹配的作业", "No matching jobs") if self.proxy.query or self.proxy.archive_only else
                                         tr(zh, "没有作业记录", "No job records"))
            for widget in (self.identity, self.job_metrics, self.job_progress, self.job_notes):
                widget.hide()
            return
        self.inspector_title.setText(job_title(job, zh, demo))
        self.identity.setText(f"{job['host']}  /  {job['id']}  /  {job['name']}")
        progress = fraction(job)
        eta = remaining(job, self.model.updated, self.model.now)
        basis = "WRF" if job.get("progressBasis") == "wrf" else tr(zh, "进度", "Progress")
        parts = [tr(zh, *job_status(job)[:2]), basis + " " +
                 (MISSING if progress is None else f"{progress:.0%}"),
                 tr(zh, "预计剩余", "ETA") + " " + duration(eta, zh)]
        done, total = number(job.get("done")), number(job.get("total"))
        if done is not None and total is not None and 0 <= done <= total and total > 0:
            parts[1] += f" ({done:g}/{total:g})"
        if is_group(job):
            lines = group_lines(job, self.model.children.get(job_key(job), ()), zh, self.model.updated, self.model.now, 2)
            metrics = "\n".join([parts[0], *lines])
        elif job.get("role") == "controller":
            metrics = " · ".join((tr(zh, "控制器", "Controller"), parts[0]))
        else:
            metrics = "   ·   ".join(filter(None, [unit_label(job, zh), *(parts if eta is not None else parts[:2])]))
        estimate = estimate_details(job, eta, self.model.now - self.model.updated, zh)
        self.job_metrics.setText("\n".join(filter(None, (metrics, estimate))))
        notes = [notes_for(job, zh, eta is not None)]
        if job.get("resolvedBy"):
            if (job.get("state") == "resolved" and job["id"].startswith("bg-")
                    and str(job["resolvedBy"]).startswith("bg-")):
                notes.append(tr(zh, f"验收任务 {job['resolvedBy']}", f"Verified by {job['resolvedBy']}"))
            else:
                notes.append(tr(zh, f"已由重试 {job['resolvedBy']} 解决", f"Resolved by retry {job['resolvedBy']}"))
        if retry := job.get("_retryHidden"):
            notes.append(tr(zh, f"重试任务 {retry} 正在运行", f"Retry {retry} is running"))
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
    moved = Signal(QPoint, QPoint)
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
            pointer = event.globalPosition().toPoint()
            self.moved.emit(pointer - self.offset, pointer)
            event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.offset is not None:
            self.offset = None
            self.drag_finished.emit()
            event.accept()


class FloatWindow(QWidget):
    preferred_width = 335
    details_requested = Signal()
    hide_requested = Signal()
    move_requested = Signal(QPoint, QPoint)
    position_changed = Signal(QPoint)

    def __init__(self):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint |
                         Qt.WindowType.WindowStaysOnTopHint)
        self.setWindowTitle(APP_NAME)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        frame = self.float_panel = QFrame()
        frame.setObjectName("floatPanel")
        frame.setFixedWidth(self.preferred_width)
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
        self.brand = label(APP_NAME, eyebrow=True)
        for widget in (mark, self.brand):
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            handle_layout.addWidget(widget)
        handle_layout.addStretch(1)
        self.handle.moved.connect(self.move_requested)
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
            group_info = label(quiet=True)
            group_info.setWordWrap(True)
            group_info.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            card_layout.addWidget(name)
            card_layout.addWidget(status)
            card_layout.addWidget(group_info)
            card_layout.addWidget(bar)
            layout.addWidget(card)
            self.rows.append((card, name, status, bar, group_info))
        self.footer = label(quiet=True)
        layout.addWidget(self.footer)
        self.layout().setSizeConstraint(QVBoxLayout.SizeConstraint.SetFixedSize)

    def fit_width(self, available):
        width = max(1, min(self.preferred_width, available))
        if width == self.float_panel.width():
            return
        self.float_panel.setFixedWidth(width)
        self.brand.setVisible(width >= 215)
        for widget in (self.summary, self.footer):
            set_float_text(widget, widget.property("fullText") or "", width - 28)
        for _, name, status, _, _ in self.rows:
            for widget in (name, status):
                set_float_text(widget, widget.property("fullText") or "", width - 57)
        self.layout().activate()
        self.adjustSize()

    def render(self, snapshot, zh, busy, error, now, *, dark=False):
        self.open_button.setText(tr(zh, "详情", "Details"))
        self.close_button.setAccessibleName(tr(zh, "隐藏浮窗", "Hide float"))
        self.handle.setToolTip(tr(zh, "拖动移动浮窗", "Drag to move the floating window"))
        jobs = [job for job in snapshot["jobs"] if not job.get("_retryHidden")] if snapshot else []
        actual_jobs = [job for job in jobs if not job["id"].startswith("@") and compact_priority(job) is not None]
        demo = bool(snapshot and snapshot.get("demo"))
        failures = len(snapshot["errors"]) if snapshot else 0
        alerts = sum(compact_issue(job) for job in actual_jobs) + sum(
            state_of(job) == "failed" for job in jobs if job["id"].startswith("@incident:"))
        width = self.float_panel.width()
        updated = snapshot["updated"] if snapshot else now
        roots, children = partition_jobs(jobs)
        candidates = []
        for job in roots:
            members = children.get(job_key(job), ())
            eligible = [priority for member in (job, *members) if (priority := compact_priority(member)) is not None]
            if eligible:
                priority = (min(eligible), -sum(compact_issue(child) for child in members),
                            remaining(job, updated, now) or math.inf)
                candidates.append((priority, job, members))
        candidates.sort(key=lambda row: row[0])
        if demo:
            summary = tr(zh, "离线演示", "Offline demo")
        elif failures or error:
            summary = (tr(zh, "连接异常 · 查看详情", "Connection problem · See details")
                       if snapshot and any(any(reason in item for reason in ("连接超时", "SSH 连接失败", "找不到 SSH 客户端"))
                                           for item in snapshot["errors"]) else
                       tr(zh, "采集有异常 · 查看详情", "Collection issues · See details"))
        elif not candidates:
            summary = tr(zh, "暂无活动作业", "No active jobs")
        elif not actual_jobs:
            summary = tr(zh, "项目简报", "Project reports")
        else:
            summary = tr(zh, f"{len(actual_jobs)} 项作业 · {alerts} 项需关注", f"{len(actual_jobs)} jobs · {alerts} need attention")
        set_float_text(self.summary, summary, width - 28)
        for row, (card, name, status, bar, group_info) in enumerate(self.rows):
            card.setVisible(row < len(candidates))
            if row >= len(candidates):
                continue
            _, job, members = candidates[row]
            set_float_text(name, job_title(job, zh, demo), width - 57)
            eta, progress = remaining(job, updated, now), fraction(job)
            parts = [job["host"], tr(zh, *job_status(job)[:2])]
            recovery_color = RECOVERED[3 if dark else 2]
            status.setStyleSheet(f"color: {recovery_color}" if job.get("_retryRunning") else "")
            if is_group(job):
                running = len(running_members(members))
                if running:
                    badge = tr(zh, f"运行 ×{running}", f"Running ×{running}")
                    parts = [badge, job["host"]] if state_of(job) == "running" else [badge, *parts]
                text = "\n".join(group_lines(job, members, zh, updated, now, 1, compact=True))
                recovered_label = tr(zh, *RECOVERED[:2])
                if any(member.get("_retryRunning") for member in members):
                    group_info.setTextFormat(Qt.TextFormat.RichText)
                    colored = f'<span style="color: {recovery_color}">{recovered_label}</span>'
                    group_info.setText(escape(text).replace("\n", "<br>").replace(recovered_label, colored))
                else:
                    group_info.setTextFormat(Qt.TextFormat.PlainText)
                    group_info.setText(text)
                group_info.setToolTip(tooltip(text))
                group_info.setVisible(bool(text))
            else:
                group_info.hide()
                if eta is not None:
                    parts.append(duration(eta, zh))
                if progress is not None:
                    parts.append(f"{progress:.0%}")
            set_float_text(status, " · ".join(parts), width - 57)
            bar.setVisible(progress is not None)
            if progress is not None:
                bar.setValue(round(progress * 1000))
        set_float_text(self.footer, update_text(snapshot, busy, zh), width - 28)
