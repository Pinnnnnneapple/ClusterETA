"""One read-only remote call per configured scheduler; local state stays private."""
import concurrent.futures
import copy
import datetime
import errno
import json
import math
import os
import shutil
import statistics
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from identity import identify, label as label_job, link_groups
from predict import MAX_RATE_SAMPLES, RATE_WINDOW_SECONDS, enrich, reset_wrf_samples
from settings import ConfigError, LOCAL_BACKGROUND_HOST, data_dir, load_config, valid_target
from sources import (
    _background_attempt, _background_binding, _background_hash, _background_verifier, background_rows,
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


def local_rows(source):
    """Import an existing project summary, never invoke its collector."""
    payload = json.loads(Path(source["file"]).expanduser().read_text(encoding="utf-8-sig"))
    stamp = datetime.datetime.strptime(payload["checked_bjt"], "%Y-%m-%d %H:%M:%S BJT")
    ts = stamp.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=8))).timestamp()
    for name, data in payload.items():
        if not isinstance(data, dict) or "total" not in data:
            continue
        done, total = data.get("completed"), data["total"]
        if not (type(done) is int and type(total) is int and total > 0 and 0 <= done <= total):
            continue
        verified = data.get("state") in ("accepted", "verified", "complete", "completed")
        state = ("completed" if verified and done == total else
                 "stale" if not 0 <= time.time()-ts < 1800 else
                 "running" if data.get("running_verified") is True else "unknown")
        yield dict(host=source["name"], id="@"+name, name=name, state=state,
                   done=done, total=total, stamp=ts, attempt=str(data.get("attempt", "")),
                   note="项目简报 · %d/%d · %s" % (done,total,payload["checked_bjt"]))


def receipt_forecast(r, now):
    times = r.pop("receipts", [])
    if not times or r["state"] != "running":
        return
    r.pop("eta", None)
    r.pop("eta_samples", None)
    r.pop("eta_spread", None)
    r.pop("note", None)
    durations = [b-a for a,b in zip(times, times[1:])]
    if len(durations) < 3 or min(durations) <= 0 or r["done"] >= r["total"]:
        return
    typical = statistics.median(durations)
    age = now-times[-1]
    if age > max(3*typical, 1800):
        r.update(state="stalled", note="最近一轮耗时异常，待核实")
        return
    if 0 <= age < typical:
        r["eta"] = max(1, round((r["total"]-r["done"])*typical-age))
        r["note"] = "近 %d 轮中位耗时 %.1f 分钟" % (len(durations), typical/60)
    else:
        r["note"] = "本轮耗时超过近期中位数，等待新记录"


def background_forecast(row, run, now, stall_seconds):
    attempt, stamp, done, total = (row.get(key) for key in ("attempt", "stamp", "done", "total"))
    if attempt and (attempt != run.get("attempt") or (total is not None and total != run.get("total"))):
        run.clear()
        run.update(attempt=attempt, total=total)
    if (row["state"] != "running" or not attempt or done is None
            or not (type(stamp) in (int, float) and 0 < stamp <= now)):
        run.pop("samples", None)
        run.pop("flat", None)
        return

    last_stamp = run.get("stamp", 0)
    last_done = run.get("done")
    if stamp < last_stamp or (stamp == last_stamp and done != last_done):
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
        row["note"] += f" · 连续 {(stamp - flat_start) // 60:.0f} 分钟进度未变"
        return
    samples = [sample for sample in run.get("samples", [])[-MAX_RATE_SAMPLES:]
               if now - sample[0] <= RATE_WINDOW_SECONDS]
    run["samples"] = samples
    if len(samples) < 3 or now - samples[-1][0] >= stall_seconds or done >= total:
        return
    seconds_per_unit = [(b[0] - a[0]) / (b[1] - a[1]) for a, b in zip(samples, samples[1:])]
    remaining = (total - done) * statistics.median(seconds_per_unit) - (now - samples[-1][0])
    if math.isfinite(remaining) and remaining > 0:
        row["eta"] = max(1, round(remaining))
        row["eta_samples"] = len(seconds_per_unit)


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
        background_forecast(row, history.setdefault(identifier, {}), now, task.get("stallSeconds", 900))
        jobs.append(row)
    return jobs


def snapshot(config, db, fetch=remote):
    local_tasks = config.get("backgroundTasks", [])
    hosts = config.get("hosts", [])
    if (not hosts and not local_tasks) or len({h["name"] for h in hosts}) != len(hosts):
        raise ValueError("host names")
    errors, jobs = [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        calls = [(h, pool.submit(fetch, h)) for h in hosts]
        for h, future in calls:
            label = h["name"]
            key = json.dumps([label, h["target"], h["scheduler"]])
            cache = db.setdefault(key, {})
            background = None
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
                identify(rows, h, cache, now)
                link_groups(rows, h)
                forecast_rows = [r for r in rows if r.get("role") not in {"group", "controller"}]
                notes = [r.get("note") for r in rows]
                history = copy.deepcopy(cache.get("history", {}))
                enrich([r for r in forecast_rows if "receipts" not in r], history, now)
                for r in forecast_rows:
                    if "receipts" in r:
                        r["progress"] = r["done"]/r["total"]
                    receipt_forecast(r, now)
                for r in rows:
                    role = r.get("role")
                    if role in {"group", "controller"}:
                        for field in ("eta", "eta_samples", "eta_spread", "receipts"):
                            r.pop(field, None)
                    if role == "controller":
                        for field in ("done", "total", "progress", "progressBasis", "stamp", "unitIndex"):
                            r.pop(field, None)
                    if role == "group":
                        r.pop("progress", None)
                        done, total = r.get("done"), r.get("total")
                        if (type(done) in (int, float) and type(total) in (int, float)
                                and 0 <= done <= total < math.inf and total > 0):
                            r["progress"] = done / total
                for r, note in zip(rows, notes):
                    if note and note != r.get("note"):
                        r["note"] = note + (" · "+r["note"] if r.get("note") else "")
                    limit, elapsed, eta = r.get("limit"), r.get("elapsed"), r.get("eta")
                    if limit and elapsed is not None and eta and elapsed + eta >= limit:
                        r["note"] = "可能超时 · " + (r.get("note") or "预计耗时超过申请时限")
                    if r.get("eta_spread"):
                        low, high = r["eta_spread"]
                        r["note"] += " · 范围 %d–%d 分钟" % (low//60, (high+59)//60)
                cache.update(rows=rows, stamp=now, history=history)
                jobs.extend(rows)
            except Exception as exc:
                reason = ("连接超时" if isinstance(exc, subprocess.TimeoutExpired) else
                          "SSH 连接失败" if str(exc) == "SSH" else
                          "找不到 SSH 客户端" if str(exc) == "SSH client missing" else "采集失败")
                errors.append(label + " · " + reason)
                reset_wrf_samples(cache.get("history", {}))
                for row in cache.get("rows", []):
                    old = time.strftime("%m-%d %H:%M", time.localtime(cache["stamp"]))
                    stale = dict(row, state="stale", eta=None, note="上次更新 " + old)
                    stale.pop("eta_spread", None)
                    stale.pop("eta_samples", None)
                    jobs.append(stale)
            if h.get("backgroundTasks") and not isinstance(background, list):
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
    for source in config.get("summaries", []):
        try:
            rows = list(local_rows(source))
            for row in rows:
                label_job(row, {})
            notes = [r["note"] for r in rows]
            enrich(rows, db.setdefault("summary:"+source["name"], {}), time.time())
            for r, note in zip(rows, notes):
                r["note"] = note + (" · "+r["note"] if r.get("note") else "")
            jobs.extend(rows)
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
