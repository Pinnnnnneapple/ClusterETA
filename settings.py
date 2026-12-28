"""Private local configuration shared by the collector and desktop clients."""

import json
import math
import os
import re
from pathlib import Path, PurePosixPath

from identity import job_number, retry_scope_is_path, single_job_id
from probe import log_rule_error
from sources import _utc_seconds


SCHEDULERS = frozenset({"lsf", "pbs", "slurm"})
PLUGINS = frozenset({"wrf", "progress", "campaigns", "cycles"})
LOCAL_BACKGROUND_HOST = "本机"


class ConfigError(ValueError):
    """Configuration error whose message is safe to show without exposing values."""


def data_dir() -> Path:
    override = os.environ.get("HPC_DATA")
    if override is not None:
        if not override.strip() or "\0" in override:
            raise ConfigError("HPC_DATA must point to a private directory")
        try:
            return Path(override).expanduser()
        except (ValueError, RuntimeError):
            raise ConfigError("HPC_DATA could not be expanded") from None
    return Path.home() / "Projects" / "HPCMonitorData"


def valid_target(value):
    return isinstance(value, str) and re.fullmatch(r"[\w.][\w.@-]*", value, re.ASCII) is not None


def _records(value, field):
    if not isinstance(value, list):
        raise ConfigError(f"{field} must be a list")
    for index, record in enumerate(value):
        where = f"{field}[{index}]"
        if not isinstance(record, dict):
            raise ConfigError(f"{where} must be an object")
        yield record, where


def _text(record, key, where):
    value = record.get(key)
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ConfigError(f"{where}.{key} must be nonempty text")
    return value


def _string_map(value, where):
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        raise ConfigError(f"{where} must map names to strings")


def _local_path(value, directory, where):
    try:
        path = directory / Path(value).expanduser()
    except (ValueError, RuntimeError):
        raise ConfigError(f"{where} must be a usable local path") from None
    if not path.is_absolute():
        raise ConfigError(f"{where} must be absolute or relative to config.json")
    return str(path)


def validate_log_rule(rule):
    """Validate the optional per-host application log rule."""
    error = log_rule_error(rule)
    if error:
        raise ConfigError("logRule " + error)


def _validate_remote_sources(host, where):
    _string_map(host.get("wrf", {}), f"{where}.wrf")
    if "logRule" in host:
        try:
            validate_log_rule(host["logRule"])
        except ConfigError as exc:
            raise ConfigError(f"{where}.{exc}") from None
    for campaign, field in _records(host.get("campaigns", []), f"{where}.campaigns"):
        for key in ("name", "path"):
            _text(campaign, key, field)
        for key in ("size", "generations"):
            value = campaign.get(key)
            if type(value) is not int or value < 1:
                raise ConfigError(f"{field}.{key} must be a positive integer")
        run = campaign.get("run")
        if ("receiptLayout" not in campaign or "run" in campaign) and not (
                isinstance(run, str) or type(run) is int):
            raise ConfigError(f"{field}.run must be text or an integer")
        if "runId" in campaign:
            _text(campaign, "runId", field)
        if "receiptLayout" in campaign:
            if campaign["receiptLayout"] != "generation-v1":
                raise ConfigError(f"{field}.receiptLayout must be generation-v1")
            _text(campaign, "runId", field)
            if (max(campaign["size"], campaign["generations"]) > 128
                    or campaign["size"] * campaign["generations"] > 4096):
                raise ConfigError(f"{field} exceeds the generation-v1 receipt limits")
        if "paused" in campaign and not isinstance(campaign["paused"], bool):
            raise ConfigError(f"{field}.paused must be a boolean")
    cycles = host.get("cycles", {})
    if not isinstance(cycles, dict):
        raise ConfigError(f"{where}.cycles must map job IDs to objects")
    for index, cycle in enumerate(cycles.values(), 1):
        field = f"{where}.cycles entry {index}"
        if not isinstance(cycle, dict):
            raise ConfigError(f"{field} must be an object")
        for key in ("name", "group", "folder"):
            _text(cycle, key, field)
        stamps = cycle.get("stamps")
        if (not isinstance(stamps, list) or not 1 <= len(stamps) <= 500
                or any(not isinstance(s, str) or s in ("", ".", "..") or "/" in s or "\0" in s
                       for s in stamps)
                or len(set(stamps)) != len(stamps)):
            raise ConfigError(f"{field}.stamps must contain 1–500 unique directory names")


def _validate_groups(host, where):
    campaigns = [campaign["name"] for campaign in host.get("campaigns", [])]
    names, linked = set(), set()
    selectors = {"members", "controllers", "jobIds", "controllerIds"}
    for group, field in _records(host.get("groups", []), f"{where}.groups"):
        name = _text(group, "name", field)
        if name in names:
            raise ConfigError(f"{field}.name must be unique within the host")
        names.add(name)
        if group.keys() - selectors - {"name", "campaign"}:
            raise ConfigError(f"{field} contains an unsupported field")
        if "campaign" in group:
            campaign = _text(group, "campaign", field)
            if campaigns.count(campaign) != 1 or campaign in linked:
                raise ConfigError(f"{field}.campaign must link a unique campaign on this host once")
            linked.add(campaign)
        elif "group:" + name in campaigns:
            raise ConfigError(f"{field}.name must not collide with a campaign identifier")
        for key in selectors & group.keys():
            values = group[key]
            if (not isinstance(values, list)
                    or any(not isinstance(v, str) or not v.strip() or "\0" in v for v in values)):
                raise ConfigError(f"{field}.{key} must contain nonempty strings")
            normalized = values if key.endswith("Ids") else [v.casefold() for v in values]
            if len(normalized) != len(set(normalized)):
                raise ConfigError(f"{field}.{key} must contain unique strings")


def _validate_retry_links(host, where):
    scopes, ids = {}, {}
    for link, field in _records(host.get("retryLinks", []), f"{where}.retryLinks"):
        required = {"unit", "cwd", "failed", "retry"}
        if not required <= link.keys() <= required | {"dependency"}:
            raise ConfigError(f"{field} must contain unit, cwd, failed, and retry")
        unit, cwd = _text(link, "unit", field), _text(link, "cwd", field)
        if not cwd.startswith("/") or ".." in PurePosixPath(cwd).parts:
            raise ConfigError(f"{field}.cwd must be an absolute scheduler working directory")
        scope = (cwd, unit)
        scopes.setdefault(scope, []).append(link)
        exact = {}
        dependency = _text(link, "dependency", field) if "dependency" in link else None
        retry_timing = "startedExact" if dependency else "submittedExact"
        for side, timing in (("failed", "finishedExact"), ("retry", retry_timing)):
            attempt, location = link[side], f"{field}.{side}"
            if not isinstance(attempt, dict) or attempt.keys() - {"id", "name", "submitted", timing}:
                raise ConfigError(f"{location} must describe one scheduler attempt")
            identifier = _text(attempt, "id", location)
            if not single_job_id(identifier, host["scheduler"]):
                raise ConfigError(f"{location}.id must be a nonarray scheduler job ID")
            sequence = job_number(identifier)
            if sequence in ids and ids[sequence] != scope:
                raise ConfigError(f"{location}.id must be unique across retryLinks on this host")
            ids[sequence] = scope
            _text(attempt, "name", location)
            times = ("submitted", timing) if timing in attempt else ("submitted",)
            for key in times:
                value = attempt.get(key)
                if type(value) is not int or not 0 < value < 1 << 53:
                    raise ConfigError(f"{location}.{key} must be positive integer Unix seconds")
            if timing in attempt:
                if attempt[timing] < attempt["submitted"]:
                    raise ConfigError(f"{location}.{timing} cannot be before submitted")
                exact[side] = attempt[timing]
        if dependency and dependency != link["failed"]["id"]:
            raise ConfigError(f"{field}.dependency must match failed.id exactly")
        if exact and (len(exact) != 2 or exact["failed"] > exact["retry"]
                      or (not dependency and exact["failed"] == exact["retry"])):
            raise ConfigError(f"{field} requires matching exact times with failure before retry")
    if any(not retry_scope_is_path(links) for links in scopes.values()):
        raise ConfigError(f"{where}.retryLinks unit must be unique or describe one unambiguous chain")


def _validate_background(value, field, ids, directory=None):
    tasks, retry_parents = {}, {}
    for task, where in _records(value, field):
        identifier = _text(task, "id", where)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", identifier):
            raise ConfigError(f"{where}.id must be 1–64 letters, digits, dots, underscores, or hyphens")
        if identifier in ids:
            raise ConfigError(f"{where}.id must be unique across backgroundTasks")
        ids.add(identifier)
        tasks[identifier] = (task, where)
        if "retryOf" in task:
            retry_parents[identifier] = _text(task, "retryOf", where)
        for key in ("name", "script"):
            _text(task, key, where)
        for key in ("project", "purpose", "unit", "retryUnit"):
            if key in task:
                _text(task, key, where)
        for key in ("file", "manifest", "exitFile"):
            if key == "file" or key in task:
                path = _text(task, key, where)
                if directory is not None:
                    task[key] = _local_path(path, directory, f"{where}.{key}")
                elif not path.startswith(("/", "~/")):
                    raise ConfigError(f"{where}.{key} must be absolute or start with ~/ on the remote host")
        for key in ("total", "stallSeconds"):
            if key in task and (type(task[key]) is not int or task[key] < 1):
                raise ConfigError(f"{where}.{key} must be a positive integer")
        if task.get("total", 0) > 1 << 53:
            raise ConfigError(f"{where}.total exceeds the supported progress range")
        args = task.get("args")
        if not isinstance(args, list) or any(not isinstance(arg, str) or "\0" in arg for arg in args):
            raise ConfigError(f"{where}.args must be a list of arguments")
        expected = task.get("expected")
        if (not isinstance(expected, dict) or any(
                not key.strip() or "\0" in key
                or type(val) not in (str, int, float, bool, type(None))
                or (isinstance(val, float) and not math.isfinite(val))
                or (isinstance(val, str) and "\0" in val)
                for key, val in expected.items())):
            raise ConfigError(f"{where}.expected must map field names to scalar values")
        started = _text(expected, "started_utc", f"{where}.expected")
        try:
            if _utc_seconds(started) <= 0:
                raise ValueError
        except (ValueError, OverflowError, OSError):
            raise ConfigError(f"{where}.expected.started_utc must be an ISO timestamp in UTC") from None
    for identifier, parent in retry_parents.items():
        task, where = tasks[identifier]
        if parent not in tasks or parent == identifier:
            raise ConfigError(f"{where}.retryOf must reference a different task in the same list")
        original, _ = tasks[parent]
        if _utc_seconds(task["expected"]["started_utc"]) <= _utc_seconds(original["expected"]["started_utc"]):
            raise ConfigError(f"{where}.retryOf must reference an earlier launch")
        if task.get("retryUnit") != original.get("retryUnit"):
            raise ConfigError(f"{where}.retryUnit must match the original task")


def load_config(path: Path) -> dict:
    """Validate config.json and resolve only paths consumed on this computer."""
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError:
        raise ConfigError("config.json could not be read") from None
    except (ValueError, RecursionError):
        raise ConfigError("config.json must contain valid UTF-8 JSON") from None
    if not isinstance(config, dict):
        raise ConfigError("config.json must contain an object")

    directory = path.absolute().parent
    local_tasks = config.get("backgroundTasks", [])
    background_ids = set()
    _validate_background(local_tasks, "backgroundTasks", background_ids, directory)
    hosts = config.get("hosts")
    if not isinstance(hosts, list) or (not hosts and not local_tasks):
        raise ConfigError("hosts must be a list and may be empty only with local backgroundTasks")
    names = set()
    for host, where in _records(hosts, "hosts"):
        name = _text(host, "name", where)
        if name in names or (local_tasks and name == LOCAL_BACKGROUND_HOST):
            raise ConfigError(f"{where}.name must be unique")
        names.add(name)
        if not valid_target(host.get("target")):
            raise ConfigError(f"{where}.target must be an SSH alias or user@host")
        if _text(host, "scheduler", where) not in SCHEDULERS:
            raise ConfigError(f"{where}.scheduler must be lsf, pbs, or slurm")
        if host.get("identity") not in (None, ""):
            identity = _text(host, "identity", where)
            host["identity"] = _local_path(identity, directory, f"{where}.identity")
        if "plugins" in host:
            plugins = host["plugins"]
            if (not isinstance(plugins, list)
                    or any(not isinstance(p, str) or p not in PLUGINS for p in plugins)
                    or len(set(plugins)) != len(plugins)):
                raise ConfigError(f"{where}.plugins must list unique names from "
                                  "wrf, progress, campaigns, and cycles")
        for key in ("workloads", "retryUnits"):
            _string_map(host.get(key, {}), f"{where}.{key}")
        for rule, field in _records(host.get("projects", []), f"{where}.projects"):
            _text(rule, "prefix", field)
            _text(rule, "project", field)
            _string_map(rule.get("purposes", {}), f"{field}.purposes")
        _validate_remote_sources(host, where)
        _validate_groups(host, where)
        _validate_retry_links(host, where)
        _validate_background(host.get("backgroundTasks", []), f"{where}.backgroundTasks", background_ids)
    schedulers = {host["name"]: host["scheduler"] for host in hosts}
    for summary, where in _records(config.get("summaries", []), "summaries"):
        _text(summary, "name", where)
        summary["file"] = _local_path(_text(summary, "file", where), directory, f"{where}.file")
        _validate_summary_bindings(summary.get("bindings", {}), where, schedulers)
        if type(summary.get("singleActiveBatch", False)) is not bool:
            raise ConfigError(f"{where}.singleActiveBatch must be a boolean")
        interval = summary.get("intervalSeconds", 1800)
        if type(interval) is not int or not 1 <= interval <= 86400:
            raise ConfigError(f"{where}.intervalSeconds must be 1–86400")
        used = set()
        for link, field in _records(summary.get("replacements", []), f"{where}.replacements"):
            keys = {"failed", "failedId", "retry", "retryId"}
            if set(link) != keys:
                raise ConfigError(f"{field} must identify both metrics and job IDs")
            for key in keys:
                _text(link, key, field)
            names = {link["failed"], link["retry"]}
            if len(names) != 2 or names & used or link["failedId"] == link["retryId"]:
                raise ConfigError(f"{field} needs unique metrics and distinct job IDs")
            used.update(names)
    return config


def _validate_summary_bindings(bindings, where, schedulers):
    from identity import ARRAY_IDS, LSF_ARRAY_NAME

    if not isinstance(bindings, dict):
        raise ConfigError(f"{where}.bindings must map summary metrics to scheduler bindings")
    for index, (metric, binding) in enumerate(bindings.items()):
        field = f"{where}.bindings entry {index + 1}"
        if not metric.strip() or "\0" in metric:
            raise ConfigError(f"{field} requires a nonempty summary metric")
        required = {"host", "project", "attempts", "total"}
        if (not isinstance(binding, dict) or not required <= binding.keys()
                or binding.keys() - required - {"offset"}):
            raise ConfigError(f"{field} must contain host, project, attempts, total, and optional offset")
        scheduler = schedulers.get(_text(binding, "host", field))
        if scheduler is None:
            raise ConfigError(f"{field}.host must reference a configured scheduler host")
        _text(binding, "project", field)
        total, offset = binding["total"], binding.get("offset", 0)
        if type(total) is not int or not 0 < total <= 1 << 53:
            raise ConfigError(f"{field}.total must be a positive integer in the supported progress range")
        if type(offset) is not int or not 0 < total + offset <= 1 << 53:
            raise ConfigError(f"{field}.offset must be an integer with a positive adjusted total")
        attempts = list(_records(binding["attempts"], f"{field}.attempts"))
        if not attempts:
            raise ConfigError(f"{field}.attempts must contain at least one scheduler attempt")
        ids = set()
        for attempt, location in attempts:
            if attempt.keys() != {"id", "name", "submitted"}:
                raise ConfigError(f"{location} must contain id, name, and submitted")
            identifier = _text(attempt, "id", location)
            name = _text(attempt, "name", location)
            if (not ARRAY_IDS[scheduler].fullmatch(identifier)
                    and (not single_job_id(identifier, scheduler)
                         or scheduler == "lsf" and LSF_ARRAY_NAME.search(name))):
                raise ConfigError(f"{location}.id must identify an individual scheduler job")
            if identifier in ids:
                raise ConfigError(f"{location}.id must be unique within the binding")
            ids.add(identifier)
            submitted = attempt["submitted"]
            if type(submitted) is not int or not 0 < submitted < 1 << 53:
                raise ConfigError(f"{location}.submitted must be positive integer Unix seconds")
