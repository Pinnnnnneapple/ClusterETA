"""One read-only remote call per configured scheduler; local state stays private."""
import concurrent.futures
import copy
import datetime
import errno
import json
import os
import shutil
import statistics
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from identity import identify, label as label_job
from predict import enrich
from settings import ConfigError, data_dir, load_config, valid_target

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
    remote_keys = ("scheduler", "wrf", "campaigns", "cycles", "plugins", "logRule")
    cfg = {key: host[key] for key in remote_keys if key in host}
    script = "\n".join((ROOT / f).read_text(encoding="utf-8") for f in ("probe.py", "sources.py"))
    script += "\ncfg=json.loads(%r)\n" % json.dumps(cfg, allow_nan=False)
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


def snapshot(config, db, fetch=remote):
    hosts = config["hosts"]
    if not hosts or len({h["name"] for h in hosts}) != len(hosts):
        raise ValueError("host names")
    errors, jobs = [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        calls = [(h, pool.submit(fetch, h)) for h in hosts]
        for h, future in calls:
            label = h["name"]
            key = json.dumps([label, h["target"], h["scheduler"]])
            cache = db.setdefault(key, {})
            try:
                rows = future.result()
                now = time.time()
                for row in rows:
                    row["host"] = label
                    for field in ("id", "name", "state"):
                        if not isinstance(row[field], str):
                            raise ValueError(field)
                    if row["name"] in h.get("workloads", {}):
                        row["workload"] = h["workloads"][row["name"]]
                identify(rows, h, cache, now)
                notes = [r.get("note") for r in rows]
                history = copy.deepcopy(cache.get("history", {}))
                enrich([r for r in rows if "receipts" not in r], history, now)
                for r in rows:
                    if "receipts" in r:
                        r["progress"] = r["done"]/r["total"]
                for r, note in zip(rows, notes):
                    receipt_forecast(r, now)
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
                for row in cache.get("rows", []):
                    old = time.strftime("%m-%d %H:%M", time.localtime(cache["stamp"]))
                    jobs.append(dict(row, state="stale", eta=None, note="上次更新 " + old))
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
