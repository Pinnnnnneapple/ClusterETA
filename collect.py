"""One read-only remote call per configured scheduler; local state stays private."""
import concurrent.futures
import copy
import datetime
import errno
import hashlib
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from identity import (
    apply_retry_links, clear_unhealthy_recovery, identify, invalidate_explicit_retry_cache,
    label as label_job, link_groups,
)
from predict import (
    FRESH_SECONDS, MAX_RATE_SAMPLES, RATE_WINDOW_SECONDS, RUN_RETENTION_SECONDS,
    _key as progress_key, clear_eta, enrich, no_eta, reset_wrf_samples, set_eta,
)
from settings import ConfigError, LOCAL_BACKGROUND_HOST, data_dir, load_config, valid_target
from sources import (
    _background_attempt, _background_binding, _background_hash, _background_verifier,
    _background_work_fields, _matches, _strong_background_work, background_rows,
)

ROOT = Path(__file__).resolve().parent


class CollectionBusyError(BlockingIOError):
    """Another process holds the collector lock."""


class SSHClientMissingError(RuntimeError):
    """The system OpenSSH client is not installed."""


def ssh_executable():
    if os.name == "nt":
        system = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        directories = [system / directory / "OpenSSH" for directory in ("System32", "Sysnative")]
        for directory in directories:
            executable = directory / "ssh.exe"
            if directory.is_absolute() and executable.is_file():
                return str(executable)
    else:
        if Path("/usr/bin/ssh").is_file():
            return "/usr/bin/ssh"
        executable = shutil.which("ssh")
        if executable:
            return executable
    raise SSHClientMissingError("SSH client missing")


def ssh_command(target, identity=None, *, interactive=False):
    if not valid_target(target) or target.count("@") > 1 or target.endswith("@"):
        raise ValueError("invalid target")
    batch, strict = ("no", "ask") if interactive else ("yes", "yes")
    cmd = [ssh_executable(), "-T", f"-oBatchMode={batch}", "-oConnectTimeout=12",
           f"-oStrictHostKeyChecking={strict}", "-oClearAllForwardings=yes",
           "-oForwardAgent=no", "-oPermitLocalCommand=no"]
    if interactive or os.name == "nt":
        cmd += ["-x", "-S", "none", "-oVerifyHostKeyDNS=no", "-oUpdateHostKeys=no"]
    if interactive:
        cmd += ["-oRemoteCommand=none"]
    if identity:
        cmd += ["-i", os.path.expanduser(identity)]
    return cmd + [target]


def ssh_background_options():
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def remote(host):
    cmd = ssh_command(host.get("target"), host.get("identity"))
    remote_keys = ("scheduler", "wrf", "campaigns", "cycles", "plugins", "logRule", "backgroundTasks")
    cfg = {key: host[key] for key in remote_keys if key in host}
    cfg["_terminalCycles"] = [link["retry"]["id"] for link in host.get("retryLinks", [])
                              if "dependency" in link]
    script = "\n".join((ROOT / f).read_text(encoding="utf-8") for f in ("probe.py", "sources.py"))
    script += "\ncfg=json.loads(%r)\n" % json.dumps(cfg, allow_nan=False)
    if cfg.get("backgroundTasks"):
        script += """
def _collection_json(reader):
    try:
        return json.dumps(reader(), allow_nan=False)
    except Exception:
        return 'null'

scheduler = _collection_json(lambda: apply_plugins(probe(cfg), cfg))
background = _collection_json(lambda: background_rows(cfg))
print('HPC_RESULT={"scheduler":' + scheduler + ',"background":' + background + '}')
"""
    else:
        script += "print('HPC_RESULT='+json.dumps(apply_plugins(probe(cfg), cfg), allow_nan=False))\n"
    proc = subprocess.run(cmd + ["python3 -B -"], input=script.encode("utf-8"),
                          capture_output=True, timeout=55, **ssh_background_options())
    if proc.returncode:
        raise RuntimeError("SSH" if proc.returncode == 255 else "probe")
    lines = [x[11:] for x in proc.stdout.splitlines() if x.startswith(b"HPC_RESULT=")]
    if len(lines) != 1:
        raise ValueError("invalid result")
    return json.loads(lines[0])


def save(path, obj):
    temp = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
    try:
        with temp:
            json.dump(obj, temp, allow_nan=False)
        os.replace(temp.name, path)
    except BaseException:
        Path(temp.name).unlink(missing_ok=True)
        raise


@contextmanager
def collection_lock(path):
    """Hold a nonblocking operating-system lock for one collection."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise CollectionBusyError("another collector is running") from None
            raise
        try:
            yield
        finally:
            if os.name == "nt":
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


def _report_ttl(source, ts, now, clock):
    # Learn from distinct publications, not desktop polls. Ignore missed days
    # and clock regressions. Never extend scheduler or ETA sample freshness.
    last = clock.get("last", 0)
    if not 0 < ts <= now or ts < last:
        return 0
    if ts > last:
        if last and ts - last <= 86400:
            clock["gaps"] = (clock.get("gaps", []) + [ts - last])[-5:]
        elif last:
            clock.pop("gaps", None)
        clock["last"] = ts
    gaps = clock.get("gaps", [])
    expected = source.get("intervalSeconds", statistics.median(gaps) if len(gaps) >= 3 else 0)
    return max(FRESH_SECONDS, min(172800, 2 * expected))


def _report_recoveries(source, payload):
    recovered = {}
    links = list(source.get("replacements", []))
    # A producer may attest an exact retry in its report instead of requiring
    # a second local mapping. Never infer success from names or elapsed time.
    reserved = {link[key] for link in links for key in ("failed", "retry")}
    claims = Counter(v.get("retryOf") for v in payload.values()
                     if isinstance(v, dict) and isinstance(v.get("retryOf"), str))
    for name, item in payload.items():
        if not isinstance(item, dict) or name in reserved:
            continue
        old_name = item.get("retryOf")
        if not isinstance(old_name, str) or old_name in reserved or claims[old_name] != 1:
            continue
        old = payload.get(old_name)
        if (isinstance(old, dict) and isinstance(item.get("retryUnit"), str)
                and item["retryUnit"].strip() and old.get("retryUnit") == item["retryUnit"]
                and isinstance(item.get("retryJobId"), str) and item["retryJobId"].strip()
                and isinstance(item.get("job_id"), (int, str)) and str(item["job_id"]).strip()
                and str(old.get("job_id")) == item["retryJobId"]
                and str(item.get("job_id")) != item["retryJobId"]):
            links.append(dict(failed=old_name, failedId=item["retryJobId"],
                              retry=name, retryId=str(item.get("job_id"))))
    for link in links:
        old, new = (payload.get(link[key]) for key in ("failed", "retry"))
        if (isinstance(old, dict) and isinstance(new, dict) and old.get("state") == "failed"
                and new.get("state") in ("accepted", "verified")
                and all(type(v.get("job_id")) in (str, int) and str(v["job_id"]) == link[k]
                        for v, k in ((old, "failedId"), (new, "retryId")))
                and type(new.get("completed")) is type(new.get("total")) is int
                and new["completed"] == new["total"] == old.get("total")
                and new.get("running_verified") is not True and old.get("running_verified") is not True):
            recovered[link["failed"]] = "@" + link["retry"]
    return recovered


_FAILURE_CODES = frozenset({"EXIT", "ZOMBI", "FAILED", "TIMEOUT", "OUT_OF_MEMORY",
                            "CANCELLED", "NODE_FAIL", "PREEMPTED", "BOOT_FAIL", "DEADLINE",
                            "REVOKED", "SPECIAL_EXIT"})


def _summary_evidence(payload, attempt, data):
    """Read only exact, batch-bound scheduler evidence. Never forward log text."""
    records = [data]
    report = payload.get("report")
    prefix, sep, token = attempt.partition("/")
    if sep and token and isinstance(report, dict):
        batch = report.get(prefix.lower())
        if isinstance(batch, dict) and batch.get("batch") == token:
            children = batch.get("rows")
            if isinstance(children, dict):
                records.extend(v for v in children.values() if isinstance(v, dict)
                               and (str(v.get("state")) in _FAILURE_CODES or str(v.get("scheduler")) in _FAILURE_CODES))
    evidence = []
    for record in records:
        jid = str(record.get("job_id", record.get("job", "")))
        code = str(record.get("scheduler"))
        if code not in _FAILURE_CODES:
            code = str(record.get("state"))
        if re.fullmatch(r"[0-9]{1,20}(?:_[0-9]+|\[[0-9]+\])?", jid):
            evidence.append((jid, code if code in _FAILURE_CODES else "FAILED"))
    return evidence


def _report_incidents(rows, source):
    # A summary source is one namespace. A failure without an attempt is
    # independent, even if another metric has the same label or counts.
    groups = {}
    for row in rows:
        if row["state"] == "failed" and row.get("attempt", "").strip() and row["attempt"] == row["attempt"].strip():
            groups.setdefault(row["attempt"], []).append(row)
    for row in rows:
        peers = groups.get(row.get("attempt")) if row["state"] == "failed" else None
        if not peers or (len(peers) < 2 and not row.get("_failureEvidence")):
            row.pop("_failureEvidence", None)
            yield row
            continue
        if peers[0] is not row:
            continue
        evidence = sorted({pair for r in peers for pair in r.pop("_failureEvidence", [])})
        batch = row["attempt"].split("/", 1)[0]
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", batch):
            batch = "Batch"
        details = ", ".join("#" + jid + " " + code for jid, code in evidence)
        title = " · ".join([batch, details or "FAILED", str(len(peers)) + " 项指标"])
        token = hashlib.sha256(json.dumps([source["name"], source["file"], row["attempt"]]).encode()).hexdigest()
        yield dict(id="@incident:" + token, host=row["host"], project=row["host"], purpose=title,
                   name=title, state="failed", stamp=row["stamp"], attempt=row["attempt"],
                   notifyProject=row["host"], failureCode=evidence[0][1] if len(evidence) == 1 else "FAILED",
                   failedJobs=[jid for jid, _ in evidence], incidentMembers=[r["id"] for r in peers],
                   note=" · ".join(r["name"] + " %d/%d" % (r["done"], r["total"]) for r in peers),
                   metrics=[{k: r[k] for k in ("name", "done", "total")} for r in peers])


def local_rows(source, now=None, clock=None):
    """Import an existing project summary, never invoke its collector."""
    payload = json.loads(Path(source["file"]).expanduser().read_text(encoding="utf-8-sig"))
    stamp = datetime.datetime.strptime(payload["checked_bjt"], "%Y-%m-%d %H:%M:%S BJT")
    ts = stamp.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=8))).timestamp()
    now = time.time() if now is None else now
    clock = {} if clock is None else clock
    ttl = _report_ttl(source, ts, now, clock)
    archive = clock.setdefault("archive", {}) if source.get("singleActiveBatch") else {}
    present = set()
    live = {v["attempt"] for v in payload.values() if isinstance(v, dict)
            and isinstance(v.get("attempt"), str) and v["attempt"].strip()
            and v.get("running_verified") is True and v.get("state") in (None, "running", "unverified")
            and type(v.get("completed")) is type(v.get("total")) is int
            and 0 <= v["completed"] < v["total"]} if now - ts < ttl else set()
    recovered = _report_recoveries(source, payload) if ttl else {}
    for name, data in payload.items():
        if not isinstance(data, dict) or "total" not in data:
            continue
        done, total = data.get("completed"), data["total"]
        if not (type(done) is int and type(total) is int and total > 0 and 0 <= done <= total):
            continue
        status = data.get("state")
        verified = status in ("accepted", "verified", "complete", "completed")
        running, attempt = data.get("running_verified"), data.get("attempt")
        key = json.dumps([name, attempt], ensure_ascii=False) if isinstance(attempt, str) else None
        present.add(key)
        if not ttl:
            state = "stale"
        elif name in recovered:
            state = "resolved"
        elif status == "failed":
            state = "failed"
        elif verified and done == total:
            state = "completed"
        elif status == "archived" and running is not True:
            state = "archived"
        elif status in ("produced_awaiting_review", "awaiting_review", "review"):
            state = "review"
        elif (status == "unverified" and running is False and isinstance(attempt, str)
              and attempt.strip() and name not in source.get("bindings", {})
              and source.get("singleActiveBatch") is True and attempt not in live
              and (len(live) == 1 or (key in archive and not live))):
            state = "archived"
        elif done == total and running is not True and status in (None, "unverified"):
            state = "review"
        elif now - ts >= ttl:
            state = "stale"
        elif status in ("queued", "pending", "stalled", "paused"):
            state = status
        elif (status == "unverified" and running is False and done == 0
              and isinstance(attempt, str) and attempt in live):
            state = "pending"
        else:
            state = "running" if running is True and not verified else "unknown"
        row = dict(host=source["name"], id="@"+name, name=name, state=state,
                   done=done, total=total, stamp=ts, attempt=str(data.get("attempt", "")),
                   note="项目简报 · %d/%d · %s" % (done,total,payload["checked_bjt"]))
        if state == "failed":
            if not isinstance(attempt, str):
                row["attempt"] = ""
            row["_failureEvidence"] = _summary_evidence(payload, row["attempt"], data)
        if name in recovered:
            row["resolvedBy"] = recovered[name]
        if state == "archived":
            row["note"] += " · " + ("已归档" if status == "archived" else "未核实运行，保留原记录")
        if (name in source.get("bindings", {}) and done < total
                and state in ("running", "stale") and 0 < ts <= now
                and (status in (None, "running", "stale")
                     or status == "unverified" and data.get("running_verified") is True)):
            row["_boundSummary"] = True
        if ttl and key and attempt.strip() and source.get("singleActiveBatch"):
            if state == "archived":
                archive[key] = dict(row)
            else:
                archive.pop(key, None)
        yield row
    # Keep one local record for each retired metric and batch even when the
    # next publication drops that key. A returning live row always wins.
    for key, previous in archive.items():
        if key not in present:
            token = hashlib.sha256(key.encode()).hexdigest()
            yield dict(previous, id="@archive:" + token)


def _healthy_summary_progress(row, history, now, cycles):
    done, total, stamp = (row.get(key) for key in ("done", "total", "stamp"))
    if (row["state"] != "running" or row.get("role") in {"group", "controller"}
            or row.get("etaReason") in {"stale_progress", "invalid_progress"}
            or row.get("_unhealthyRetry")
            or not _finite_timing(total, 1 << 53) or total == 0
            or not _finite_timing(done, total) or done != int(done)
            or not _finite_timing(stamp, now) or now - stamp >= FRESH_SECONDS
            or type(row.get("submitted")) is not int or not 0 < row["submitted"] <= stamp):
        return False
    if row.get("etaSource") == "history" and not cycles:
        # A historical ETA can displace the reason for an invalid live sample.
        key = progress_key(row["host"], row["id"])
        samples = history.get("runs", {}).get(key, {}).get("samples")
        return bool(samples and samples[-1] == [stamp, done, total])
    return True


def _summary_superseded(row, binding, scheduler_rows, healthy_progress, now):
    offset = binding.get("offset", 0)
    attempts = binding["attempts"]
    if row["total"] != binding["total"] + offset or row["done"] < offset:
        return False
    host = binding["host"]
    observed = []
    for attempt in attempts:
        matches = scheduler_rows.get((host, attempt["id"]), [])
        if not matches:
            continue
        if len(matches) != 1:
            return False
        job = matches[0]
        if (job["name"] != attempt["name"] or type(job.get("submitted")) is not int
                or job["submitted"] != attempt["submitted"]
                or job.get("notifyProject") != binding["project"]):
            return False
        observed.append(job)
    if not any(row["attempt"] == host + "/" + job["id"] and row["stamp"] >= job["submitted"]
               for job in observed):
        return False
    running = [job for job in observed if job["state"] == "running"]
    if len(running) != 1:
        return False
    live = running[0]
    if ((host, live["id"]) not in healthy_progress or live["total"] != binding["total"]
            or not 0 <= now - live["stamp"] < FRESH_SECONDS
            or any(job is not live and (job["state"] != "failed"
                                       or job.get("recoveringBy") != live["id"])
                   for job in observed)):
        return False
    adjusted = live["done"] + offset
    return adjusted == row["done"] or (adjusted > row["done"] and live["stamp"] > row["stamp"])


CYCLE_HISTORY_SECONDS = 30 * 24 * 60 * 60


def _finite_timing(value, limit):
    return type(value) in (int, float) and 0 <= value <= limit


def _progress_fraction(row):
    row.pop("progress", None)
    done, total = row.get("done"), row.get("total")
    if _finite_timing(total, 1e100) and total > 0 and _finite_timing(done, total):
        row["progress"] = done / total


def _receipt_times(raw, now):
    if (not isinstance(raw, list) or len(raw) > 8 or
            any(not _finite_timing(stamp, now) for stamp in raw) or
            any(a >= b for a, b in zip(raw, raw[1:]))):
        return None
    return raw


def _comparable_cycle_intervals(durations):
    if len(durations) < 3:
        return []
    typical = statistics.median(durations)
    return [duration for duration in durations if typical / 2 <= duration <= typical * 2]


def _cycle_allocations(cache, spec, evidence, now):
    if not spec or not isinstance(evidence, dict):
        return []
    key = hashlib.sha256(json.dumps([spec["folder"], spec["group"], spec["stamps"]],
                                    ensure_ascii=False).encode("utf-8")).hexdigest()
    saved = cache.setdefault("cycleAllocations", {})
    # Retain boundaries across scheduler row retirement, bounded by the same
    # age limit as the corresponding receipt intervals.
    cutoff = now - CYCLE_HISTORY_SECONDS
    for identifier in list(saved):
        if saved[identifier]["seen"] < cutoff:
            del saved[identifier]
    records = saved.get(key, {}).get("allocations", [])
    observed = evidence.get("allocations", [])
    candidates = records + observed if isinstance(observed, list) and len(observed) <= 64 else records
    spans = {}
    for candidate in candidates:
        if not isinstance(candidate, list) or len(candidate) != 3:
            continue
        began, end, resources = candidate
        if (not _finite_timing(began, now) or not _finite_timing(end, now)
                or end < cutoff or not 0 < began <= end):
            continue
        resources = resources if isinstance(resources, str) and 0 < len(resources) <= 300 else None
        spans[began, resources] = max(end, spans.get((began, resources), 0))
    allocations = [[began, end, resources] for (began, resources), end in spans.items()]
    allocations = sorted(allocations, key=lambda allocation: allocation[1])[-64:]
    saved[key] = {"seen": now, "allocations": allocations}
    return allocations


def _cycle_interval_compatible(end, duration, allocations, resources, start):
    began = end - duration
    for allocation_start, allocation_end, prior_resources in allocations:
        if allocation_start >= start:
            continue
        if (began < allocation_start <= end or began < allocation_end <= end
                or (prior_resources and prior_resources != resources
                    and began < allocation_end and allocation_start <= end)):
            return False
    return True


def receipt_forecast(row, now, allocations=()):
    raw = row.pop("receipts", [])
    evidence = row.pop("cycleEvidence", {})
    no_eta(row, "insufficient_samples")
    if row["state"] != "running":
        return
    row.pop("note", None)
    times = _receipt_times(raw, now)
    done, total = row.get("done"), row.get("total")
    if (times is None or not isinstance(evidence, dict) or evidence.get("invalid") or
            not _finite_timing(done, 500) or not _finite_timing(total, 500) or not 0 <= done <= total):
        no_eta(row, "invalid_progress")
        return
    if done == total:
        no_eta(row, "completed")
        return
    live = [b - a for a, b in zip(times, times[1:])]
    durations = _comparable_cycle_intervals(live)
    source, anchor = "live", times[-1] if times else None
    if len(durations) < 3:
        old = evidence.get("history", [])
        start = evidence.get("start")
        if not (_finite_timing(start, now) and start > 0 and isinstance(old, list) and len(old) <= 15):
            return
        history = _comparable_cycle_intervals([
            sample[1] for sample in old
            if (isinstance(sample, list) and len(sample) == 2 and
                _finite_timing(sample[0], start) and now - sample[0] <= CYCLE_HISTORY_SECONDS and
                _finite_timing(sample[1], CYCLE_HISTORY_SECONDS) and sample[1] > 0 and
                _cycle_interval_compatible(sample[0], sample[1], allocations, row.get("resources"), start))
        ])
        if len(history) < 3:
            return
        typical = statistics.median(history)
        if any(not typical / 2 <= period <= typical * 2 for period in live):
            return
        durations, source = history + live, "combined" if live else "history"
        anchor = anchor if anchor is not None else start
    typical = statistics.median(durations)
    age = now - anchor
    if source == "live" and age > max(3 * typical, 1800):
        row.update(state="stalled", note="最近一轮耗时异常，待核实")
        no_eta(row)
        return
    if age >= typical:
        no_eta(row, "beyond_history")
        row["note"] = "本轮耗时超过近期中位数，等待新记录"
        return
    remaining = total - done
    low = max(0, min(durations) - age) + (remaining - 1) * min(durations)
    high = remaining * max(durations) - age
    set_eta(row, remaining * typical - age, source, len(durations),
            (low, high) if high > low else None)
    row["note"] = "近 %d 轮中位耗时 %.1f 分钟" % (len(durations), typical / 60)


def _campaign_dimensions(row, campaign):
    size, limit = campaign["size"], campaign["generations"]
    generation, within = row.get("generation"), row.get("generationDone")
    if (type(generation) is int and type(within) is int and 1 <= generation <= limit
            and 0 <= within <= size and row.get("generationSize") == size
            and row.get("generations") == limit and row.get("attempt") == campaign["runId"]
            and type(row.get("total")) is int and row["total"] == size * limit
            and type(row.get("done")) is int and row["done"] == (generation - 1) * size + within):
        return generation, within
    return None


def campaign_forecast(row, campaign, now):
    raw = row.pop("generationReceipts", None)
    verified = row.pop("generationReceiptVerified", None)
    no_eta(row)
    if campaign is None:
        return
    dimensions = _campaign_dimensions(row, campaign)
    if dimensions is None:
        if row.get("done") is not None or row.get("total") is not None:
            no_eta(row, "invalid_progress")
        return
    generation, within = dimensions
    size, limit = campaign["size"], campaign["generations"]
    if (row["state"] == "completed" and verified is True and within == size
            and type(row.get("accepted")) is int and row["accepted"] == generation * size):
        row["notifyTerminalVerified"] = True
    if row["state"] != "running":
        return
    if within == size and generation == limit:
        no_eta(row, "completed")
        return
    if raw is None:
        no_eta(row, "invalid_progress")
        return
    times = _receipt_times(raw, now)
    if times is None or len(times) != min(8, generation - 1):
        no_eta(row, "invalid_progress")
        return
    durations = [b - a for a, b in zip(times, times[1:]) if now - a <= RUN_RETENTION_SECONDS]
    if len(durations) < 3:
        no_eta(row, "insufficient_samples")
        return
    # Generations run serially, but their workers run in parallel. Historical
    # wall durations reflect both stages and any gaps between accepted ledgers.
    # Avoid prorating by particle count, which could hide slow or queued workers.
    age = now - times[-1]
    eligible = [duration - age for duration in durations if duration > age]
    future = limit - generation
    if len(eligible) < 2:
        no_eta(row, "beyond_history")
        if future:
            low = future * min(durations) / 3600
            high = future * max(durations) / 3600
            row["note"] = "当前一代耗时超出历史范围 · 后续 %d 代按历史估计 %.1f–%.1f 小时" % (
                future, low, high)
        return
    low = max(0, min(durations) - age) + future * min(durations)
    remaining = statistics.median(eligible) + future * statistics.median(durations)
    high = max(eligible) + future * max(durations)
    set_eta(row, remaining, "combined", len(durations), (low, high))


def background_forecast(row, run, now, stall_seconds):
    attempt, stamp, done, total = (row.get(key) for key in ("attempt", "stamp", "done", "total"))
    no_eta(row)
    if attempt and (attempt != run.get("attempt") or (total is not None and total != run.get("total"))):
        run.clear()
        run.update(attempt=attempt, total=total)
    if (row["state"] != "running" or not attempt or done is None
            or not (type(stamp) in (int, float) and 0 < stamp <= now)):
        if row["state"] == "running" and done is not None:
            no_eta(row, "invalid_progress")
        run.pop("samples", None)
        run.pop("flat", None)
        return

    last_stamp = run.get("stamp", 0)
    last_done = run.get("done")
    if stamp < last_stamp or (stamp == last_stamp and done != last_done):
        no_eta(row, "invalid_progress")
        run.pop("samples", None)
        run.pop("flat", None)
        return
    peak = run.get("peak", -1)
    if stamp > last_stamp:
        run.update(stamp=stamp, done=done, peak=max(peak, done))
        flat_start, flat_count = run.get("flat", (stamp, 0)) if done == last_done else (stamp, 0)
        run["flat"] = [flat_start, flat_count + 1]
        if done < peak:
            run.pop("samples", None)
        else:
            samples = run.setdefault("samples", [])
            if done > peak or not samples:
                samples.append([stamp, done])
    flat_start, flat_count = run.get("flat", (stamp, 0))
    if done < total and flat_count >= 3 and stamp - flat_start >= stall_seconds:
        run.pop("samples", None)
        row["state"] = "stalled"
        no_eta(row)
        row["note"] += f" · 连续 {(stamp - flat_start) // 60:.0f} 分钟进度未变"
        return
    samples = [sample for sample in run.get("samples", [])[-MAX_RATE_SAMPLES:]
               if now - sample[0] <= RATE_WINDOW_SECONDS]
    run["samples"] = samples
    no_eta(row, "completed" if done >= total else
           "stale_progress" if now - stamp >= stall_seconds else "insufficient_samples")
    if len(samples) < 3 or now - samples[-1][0] >= stall_seconds or done >= total:
        return
    seconds_per_unit = [(b[0] - a[0]) / (b[1] - a[1]) for a, b in zip(samples, samples[1:])]
    remaining = (total - done) * statistics.median(seconds_per_unit) - (now - samples[-1][0])
    if math.isfinite(remaining) and remaining > 0:
        age = now - samples[-1][0]
        bounds = [(total - done) * rate - age for rate in (min(seconds_per_unit), max(seconds_per_unit))]
        set_eta(row, remaining, "live", len(seconds_per_unit),
                bounds if round(max(1, bounds[1])) > round(max(1, bounds[0])) else None)


def _verified_background_recovery(task, tasks, evidence, observations, now):
    proof = evidence.get("recovery")
    if not isinstance(proof, dict) or not _background_hash(proof.get("manifest")):
        return False
    verifier = _background_verifier(task, tasks)
    if verifier is None:
        return False
    verifier_id = "bg-" + verifier["id"]
    checked = observations.get(verifier_id) or {}
    if (evidence.get("resolvedBy") != verifier_id or checked.get("state") != "completed"
            or checked.get("verified_recovery") != proof["manifest"]
            or checked.get("attempt") != _background_attempt(verifier["expected"])):
        return False
    identity = dict(host=task["expected"]["host"], pid=proof.get("pid"), started_utc=proof.get("started_utc"))
    started = _background_binding(identity)
    if started is None or evidence.get("attempt") != _background_attempt(identity):
        return False
    failure, exit_time = proof.get("failure"), checked.get("verified_exit")
    stamp, verified_stamp = evidence.get("stamp"), checked.get("stamp")
    if any(type(value) not in (int, float) for value in (failure, stamp, verified_stamp, exit_time)):
        return False
    verify_start = _background_binding(verifier["expected"])
    if (not _background_binding(task["expected"]) <= failure < started <= stamp
            or not stamp <= verified_stamp <= exit_time <= now + 5
            or not failure < verify_start <= verified_stamp):
        return False
    if identity["pid"] == verifier["expected"]["pid"] and (
            started == verify_start or not _background_hash(proof.get("parent"))
            or proof["parent"] != checked.get("verified_parent")):
        return False
    return all(type(row.get(key)) is int and row[key] == task["total"]
               for row in (evidence, checked) for key in ("done", "total"))


def _same_background_work(old, new):
    old_work = _background_work_fields(old["expected"])
    new_work = _background_work_fields(new["expected"])
    unit = old.get("retryUnit")
    if unit or new.get("retryUnit"):
        if not isinstance(unit, str) or not unit.strip() or unit != new.get("retryUnit"):
            return False
        return all(_matches(old_work, {key: value}) or (
            key == "package_sha256" and _background_hash(value) and _background_hash(old_work[key]))
            for key, value in new_work.items() if key in old_work)
    return (_strong_background_work(old_work) and old_work.keys() == new_work.keys()
            and _matches(new_work, old_work))


def _background_retry_scope(task):
    """Use a configured batch unit or a receipt-bound work digest, never a display name."""
    project, unit = task.get("project"), task.get("retryUnit")
    if not isinstance(project, str) or not project.strip():
        return None
    if isinstance(unit, str) and unit.strip():
        return (project, "unit", unit)
    expected, purpose = task.get("expected"), task.get("purpose")
    if not isinstance(expected, dict) or not isinstance(purpose, str) or not purpose.strip():
        return None
    work = _background_work_fields(expected)
    if not any(_background_hash(work.get(key)) for key in ("input_sha256", "work_sha256", "batch_sha256")):
        return None
    return (project, "work", task["script"], tuple(task["args"]), purpose, json.dumps(work, sort_keys=True))


def _background_retry_pair(old_task, new_task, old, new, observations, history, now, *, inferred=False):
    old_expected, new_expected = old_task.get("expected"), new_task.get("expected")
    old_start, new_start = _background_binding(old_expected), _background_binding(new_expected)
    if (old_start is None or new_start is None or old["state"] != "failed"
            or old_expected["host"] != new_expected["host"]
            or old_expected["pid"] == new_expected["pid"]
            or old.get("attempt") != _background_attempt(old_expected)
            or new.get("attempt") != _background_attempt(new_expected)
            or not old.get("notifyProject") or old["notifyProject"] != new.get("notifyProject")
            or old.get("unit") != new.get("unit") or old.get("total") != new.get("total")
            or old_task.get("total") != new_task.get("total")
            or not _same_background_work(old_task, new_task)):
        return False
    paths = [os.path.normcase(os.path.normpath(spec[key])) for spec in (old_task, new_task)
             for key in ("file", "exitFile") if key in spec]
    if len(paths) != len(set(paths)):
        return False
    old_evidence = observations[old["id"]]
    new_evidence = observations[new["id"]]
    stamp = new.get("stamp")
    if inferred:
        # A failure report can be backfilled after the next launch. Its own
        # nonzero exit must still predate that launch.
        files = [evidence.get("_retryFiles") for evidence in (old_evidence, new_evidence)]
        if not all(isinstance(pair, list) and len(pair) == 2 and all(map(_background_hash, pair))
                   for pair in files) or len(set(files[0] + files[1])) != 4:
            return False
        old_exit, new_exit = (evidence.get("_retryExitAt") for evidence in (old_evidence, new_evidence))
        return (new["state"] == "completed" and len(paths) == 4 and "total" in new
                and old_task.get("project") == new_task.get("project") == old["notifyProject"]
                and (old_task.get("total") is None or old["total"] == old_task["total"])
                and new.get("done") == new["total"] and new_evidence.get("retryCompletionVerified") is True
                and all(type(value) in (int, float) for value in (old_exit, new_exit, stamp))
                and old_start <= old_exit < new_start <= stamp <= new_exit <= now
                and old_start <= old.get("stamp", 0) <= stamp)
    failure = old_evidence.get("retryFailureAt")
    if (type(failure) not in (int, float) or type(stamp) not in (int, float)
            or not old_start <= old.get("stamp", 0) <= failure < new_start <= stamp <= now):
        return False
    if old_task.get("total") is not None and old.get("total") != old_task["total"]:
        return False
    if new["state"] == "failed":
        end = new_evidence.get("retryFailureAt")
        return type(end) in (int, float) and stamp <= end <= now
    if new["state"] == "completed":
        return new_evidence.get("retryCompletionVerified") is True
    return (new["state"] == "running" and now - stamp < new_task.get("stallSeconds", 900)
            and new.get("etaReason") not in {"stale_progress", "invalid_progress"}
            and ("done" not in new or new["done"] >= history[new["id"]].get("peak", -1)))


def _link_background_retries(tasks, jobs, observations, history, now):
    ids = Counter(task["id"] for task in tasks)
    by_id = {task["id"]: (task, row) for task, row in zip(tasks, jobs) if ids[task["id"]] == 1}
    claims = Counter(task["retryOf"] for task in tasks if isinstance(task.get("retryOf"), str))
    pairs = []
    reserved = set(claims)
    scopes = {}
    for task, row in zip(tasks, jobs):
        scope = _background_retry_scope(task)
        if scope is not None:
            scopes.setdefault(scope, []).append((task, row))
        parent = task.get("retryOf")
        if "retryOf" in task:
            reserved.add(task["id"])
        if not isinstance(parent, str) or parent not in by_id or claims[parent] != 1 or task["id"] not in by_id:
            continue
        old_task, old = by_id[parent]
        if _background_retry_pair(old_task, task, old, row, observations, history, now):
            if row["state"] == "failed":
                row["retryFailureAt"] = observations[row["id"]]["retryFailureAt"]
            pairs.append((old, row))
    for peers in scopes.values():
        if len(peers) != 2 or any(task["id"] in reserved or task["id"] not in by_id for task, _ in peers):
            continue
        (old_task, old), (new_task, new) = peers if peers[0][1]["state"] == "failed" else reversed(peers)
        if new["state"] == "completed" and _background_retry_pair(
                old_task, new_task, old, new, observations, history, now, inferred=True):
            pairs.append((old, new))
    apply_retry_links(pairs)


def background_snapshot(rows, host, cache, now):
    tasks = host.get("backgroundTasks", [])
    known = {"bg-" + task["id"] for task in tasks}
    history = cache.get("backgroundHistory", {})
    if not known:
        cache.pop("backgroundHistory", None)
        return []
    observations = {}
    if isinstance(rows, list):
        for observation in rows:
            identifier = observation.get("id") if isinstance(observation, dict) else None
            if isinstance(identifier, str) and identifier in known:
                observations[identifier] = None if identifier in observations else observation
    history = {identifier: run for identifier, run in history.items() if identifier in known}
    cache["backgroundHistory"] = history
    jobs = []
    for task in tasks:
        identifier = "bg-" + task["id"]
        evidence = observations.get(identifier) or {}
        state = evidence.get("state")
        resolved = state == "resolved" and _verified_background_recovery(task, tasks, evidence, observations, now)
        if not resolved and state not in ("running", "stalled", "failed", "completed", "unknown"):
            evidence = {}
            state = "unknown" if isinstance(rows, list) else "stale"
        row = dict(id=identifier, name=task["name"], host=host["name"], state=state)
        note = evidence.get("note")
        row["note"] = note if isinstance(note, str) and note else "后台任务状态待核实"
        unit = task.get("unit") or evidence.get("unit")
        if isinstance(unit, str) and unit:
            row["unit"] = unit
        if resolved:
            row.update(resolvedBy=evidence["resolvedBy"], note="已恢复并通过验收")
        attempt, stamp = evidence.get("attempt"), evidence.get("stamp")
        if isinstance(attempt, str) and attempt:
            row["attempt"] = attempt
        if type(stamp) in (int, float) and 0 < stamp < float("inf"):
            row["stamp"] = stamp
        done, total = evidence.get("done"), evidence.get("total")
        if (type(done) is int and type(total) is int and 0 <= done <= total <= 1 << 53 and total > 0
                and ("total" not in task or total == task["total"])):
            row.update(done=done, total=total, progress=done / total)
            row["note"] = f"{done}/{total}{row.get('unit', '')} · {row['note']}"
        label_job(row, host)
        for field in ("project", "purpose"):
            if field in task:
                row[field] = task[field]
                row["notify" + field.title()] = task[field]
        if resolved:
            row["notifyOriginalAttempt"] = _background_attempt(task["expected"])
        if state == "failed" and re.fullmatch(r"exit [+-]?[0-9]{1,3}", str(evidence.get("failureCode"))):
            row["failureCode"] = evidence["failureCode"]
            row["note"] += " · " + row["failureCode"]
        background_forecast(row, history.setdefault(identifier, {}), now, task.get("stallSeconds", 900))
        jobs.append(row)
    _link_background_retries(tasks, jobs, observations, history, now)
    return jobs


def _cycle_handoffs(rows, host):
    """Use a scheduler dependency only within one exact registered work stream."""
    links = host.get("retryLinks", [])
    reserved = {link[side]["id"] for link in links for side in ("failed", "retry")}
    groups = {}
    for row in rows:
        parent = row.get("_cycleParent")
        spec = host.get("cycles", {}).get(row["id"])
        if host["scheduler"] != "lsf" or not spec or spec["name"] != row["name"]:
            continue
        key = (spec["folder"], spec["group"], tuple(spec["stamps"]))
        groups.setdefault(key, []).append((row, parent))
    extra = []
    for key, peers in groups.items():
        if len(peers) != 2 or any(r["id"] in reserved for r, _ in peers):
            continue
        for (new, parent), (old, reverse) in (peers, peers[::-1]):
            cwd = new.get("cwd", "")
            if (parent != old["id"] or reverse or old["state"] != "failed"
                    or not cwd.startswith("/") or cwd != old.get("cwd")
                    or not all(type(r.get("submitted")) is int for r in (old, new))
                    or new["submitted"] > old.get("finished", 0)):
                continue
            for row in (old, new):
                label_job(row, host)
            if not old.get("notifyProject") or old["notifyProject"] != new.get("notifyProject"):
                continue
            failed, retry = ({k: r[k] for k in ("id", "name", "submitted")} for r in (old, new))
            unit = "cycles-" + hashlib.sha256(json.dumps(key).encode()).hexdigest()
            extra.append(dict(unit=unit, cwd=cwd, failed=failed, retry=retry, dependency=parent))
    return dict(host, retryLinks=links + extra) if extra else host


def snapshot(config, db, fetch=remote):
    local_tasks = config.get("backgroundTasks", [])
    hosts = config.get("hosts", [])
    if (not hosts and not local_tasks) or len({h["name"] for h in hosts}) != len(hosts):
        raise ValueError("host names")
    errors, jobs = [], []
    summaries = config.get("summaries", [])
    summary_hosts = {binding["host"] for source in summaries
                     for binding in source.get("bindings", {}).values()}
    scheduler_rows, healthy_progress = {}, set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        calls = [(h, pool.submit(fetch, h)) for h in hosts]
        for h, future in calls:
            label = h["name"]
            key = json.dumps([label, h["target"], h["scheduler"]])
            cache = db.setdefault(key, {})
            background = None
            disconnected = False
            try:
                rows = future.result()
                if isinstance(rows, dict):
                    background = rows.get("background")
                    rows = rows.get("scheduler")
                if not isinstance(rows, list):
                    raise ValueError("invalid scheduler result")
                now = time.time()
                for row in rows:
                    row["host"] = label
                    for field in ("id", "name", "state"):
                        if not isinstance(row[field], str):
                            raise ValueError(field)
                    if row["name"] in h.get("workloads", {}):
                        row["workload"] = h["workloads"][row["name"]]
                retry_cache = {field: cache[field]
                               for field in ("resolutions", "explicitResolutions", "explicitLinkIds")
                               if field in cache}
                identify(rows, _cycle_handoffs(rows, h), retry_cache, now)
                link_groups(rows, h)
                for row in rows:
                    if row.get("recoveringFrom") and row.get("cycleReadInvalid"):
                        row["_unhealthyRetry"] = True
                forecast_rows = [r for r in rows if r.get("role") not in {"group", "controller"}]
                summary_candidates = [(r, "receipts" in r) for r in forecast_rows
                                      if label in summary_hosts and r["state"] == "running"
                                      and not r.get("cycleReadInvalid")
                                      and not r.get("cycleEvidence", {}).get("ambiguousWriter")
                                      and not r.get("cycleEvidence", {}).get("invalid")]
                notes = [r.get("note") for r in rows]
                history = copy.deepcopy(cache.get("history", {}))
                enrich([r for r in forecast_rows if "receipts" not in r], history, now)
                for r in forecast_rows:
                    read_invalid = r.pop("cycleReadInvalid", False)
                    if "receipts" in r:
                        _progress_fraction(r)
                        cycle = h.get("cycles", {}).get(r["id"])
                        allocations = _cycle_allocations(
                            cache, cycle if cycle and cycle["name"] == r["name"] else None,
                            r.get("cycleEvidence"), now)
                        receipt_forecast(r, now, allocations)
                    elif read_invalid and "progress" not in r and "eta" not in r:
                        no_eta(r, "invalid_progress")
                campaigns = {c["name"]: c for c in h.get("campaigns", [])
                             if c.get("receiptLayout") == "generation-v1"}
                group_ids = Counter(r["id"] for r in rows if r.get("role") == "group")
                for r in rows:
                    role = r.get("role")
                    if role in {"group", "controller"}:
                        for field in ("receipts", "cycleEvidence", "cycleReadInvalid"):
                            r.pop(field, None)
                    if role == "controller":
                        for field in ("done", "total", "progress", "progressBasis", "stamp", "unitIndex"):
                            r.pop(field, None)
                        clear_eta(r)
                        r["etaReason"] = "controller"
                    if role == "group":
                        _progress_fraction(r)
                        campaign = campaigns.get(r["name"])
                        valid_group = r["id"] == "@" + r["name"] and group_ids[r["id"]] == 1
                        campaign_forecast(r, campaign if valid_group else None, now)
                    r.pop("generationReceiptVerified", None)
                    r.pop("generationReceipts", None)
                for r, note in zip(rows, notes):
                    if r["state"] == "failed" and r.get("failureCode"):
                        note = " · ".join(filter(None, (r["failureCode"], note)))
                    if note and note != r.get("note"):
                        r["note"] = note + (" · "+r["note"] if r.get("note") else "")
                    limit, elapsed, eta = r.get("limit"), r.get("elapsed"), r.get("eta")
                    if limit and elapsed is not None and eta and elapsed + eta >= limit:
                        r["note"] = "可能超时 · " + (r.get("note") or "预计耗时超过申请时限")
                    if r.get("eta_spread") and r.get("role") != "group":
                        low, high = r["eta_spread"]
                        interval = "范围 %d–%d 分钟" % (low // 60, (high + 59) // 60)
                        r["note"] = r["note"] + " · " + interval if r.get("note") else interval
                current_progress = {(label, r["id"]) for r, cycles in summary_candidates
                                    if _healthy_summary_progress(r, history, now, cycles)}
                clear_unhealthy_recovery(rows)
                cache.update(retry_cache, rows=rows, stamp=now, history=history)
                jobs.extend(rows)
                if label in summary_hosts:
                    healthy_progress.update(current_progress)
                    for r in rows:
                        scheduler_rows.setdefault((label, r["id"]), []).append(r)
            except Exception as exc:
                reason = ("连接超时" if isinstance(exc, subprocess.TimeoutExpired) else
                          "SSH 连接失败" if str(exc) == "SSH" else
                          "找不到 SSH 客户端" if str(exc) == "SSH client missing" else "采集失败")
                disconnected = reason in ("连接超时", "SSH 连接失败", "找不到 SSH 客户端")
                errors.append(label + " · " + reason)
                reset_wrf_samples(cache.get("history", {}))
                invalidate_explicit_retry_cache(h, cache, time.time())
                for row in cache.get("rows", []):
                    old = time.strftime("%m-%d %H:%M", time.localtime(cache["stamp"]))
                    stale = dict(row, state="stale", note="上次更新 " + old)
                    stale.pop("recoveringBy", None)
                    if stale.pop("recoveringFrom", None):
                        stale.pop("retryOf", None)
                    if row.get("state") == "failed":
                        stale["_staleFailure"] = True
                    no_eta(stale)
                    stale["eta"] = None
                    jobs.append(stale)
            if not disconnected and h.get("backgroundTasks") and not isinstance(background, list):
                errors.append(label + " · 后台任务读取失败")
            jobs.extend(background_snapshot(background, h, cache, time.time()))
    if local_tasks:
        local = dict(name=LOCAL_BACKGROUND_HOST, backgroundTasks=local_tasks)
        try:
            rows = background_rows(local)
            if not isinstance(rows, list):
                raise ValueError("invalid background result")
        except Exception:
            rows = None
            errors.append(LOCAL_BACKGROUND_HOST + " · 后台任务读取失败")
        jobs.extend(background_snapshot(rows, local, db.setdefault("local:background", {}), time.time()))
    for source in summaries:
        try:
            now = time.time()
            key = json.dumps([source["name"], source["file"]], ensure_ascii=False)
            clock = db.setdefault("reportClocks", {}).setdefault(key, {})
            rows = list(local_rows(source, now, clock))
            for row in rows:
                label_job(row, {})
                row["notifyProject"] = source["name"]
            notes = [r["note"] for r in rows]
            # A slower publishing cadence keeps the report visible but cannot
            # make an old counter into a fresh ETA or a repeated stall sample.
            samples = []
            for row in rows:
                if row["state"] == "stalled" or (row["state"] == "running" and now-row["stamp"] >= FRESH_SECONDS):
                    _progress_fraction(row)
                    no_eta(row, "stalled" if row["state"] == "stalled" else "insufficient_samples")
                else:
                    samples.append(row)
            enrich(samples, db.setdefault("summary:"+source["name"], {}), now)
            visible = []
            for r, note in zip(rows, notes):
                if r.get("note") == note:
                    r.pop("note")
                r["note"] = note + (" · "+r["note"] if r.get("note") else "")
                if (r.pop("_boundSummary", False) and r["state"] in ("running", "stale")
                        and _summary_superseded(r, source["bindings"][r["name"]],
                                                scheduler_rows, healthy_progress, now)):
                    continue
                visible.append(r)
            jobs.extend(_report_incidents(visible, source))
        except (ValueError, TypeError, KeyError, OSError):
            errors.append(source["name"] + " · 简报读取失败")
    return dict(updated=time.time(), jobs=jobs, errors=errors)


def main():
    data = data_dir()
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    with collection_lock(data / "lock"):
        config = load_config(data / "config.json")
        file = data / "history-v1.json"
        db = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}
        result = snapshot(config, db)
        save(file, db)
        save(data / "snapshot.json", result)
        return result


if __name__ == "__main__":
    try:
        print(json.dumps(main(), allow_nan=False))
    except (CollectionBusyError, ConfigError) as exc:
        raise SystemExit("Collector unavailable: " + str(exc)) from None
    except Exception as exc:
        raise SystemExit("Collector unavailable: " + type(exc).__name__)
