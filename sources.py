"""Read bounded, user-owned progress files in the same connection as the queue."""
import hashlib
import json
import math
import os
import re
import socket
import stat
import struct
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


def small(path):
    st = path.lstat()
    if (path.is_symlink() or not path.is_file() or st.st_uid != os.getuid()
            or st.st_size > 1024 * 1024):
        raise ValueError("invalid file")
    with path.open("rb") as f:
        return json.loads(f.read(1024 * 1024)), st.st_mtime


def _owned_bytes(value, limit):
    path = Path(value).expanduser()
    if sys.platform == "win32":
        try:
            from win_background import owned_bytes
        except ImportError:
            raise ValueError("Windows receipt verification is unavailable") from None
        return owned_bytes(path, limit)
    if not path.is_absolute() or not hasattr(os, "O_NOFOLLOW"):
        raise ValueError("unsupported receipt path")
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > limit:
            raise ValueError("invalid receipt")
        data = f.read(limit + 1)
        after = os.fstat(f.fileno())
    if len(data) > limit or (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
            st.st_size, st.st_mtime_ns, st.st_ctime_ns):
        raise ValueError("receipt changed during read")
    return data, st.st_mtime


def _utc_seconds(value):
    parts = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d{1,6})?(?:Z|\+00:00)", value)
    if parts is None:
        raise ValueError("invalid receipt time")
    whole = datetime.strptime(parts[1], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    return whole.timestamp() + float(parts[2] or 0)


def _matches(data, expected):
    return all(key in data and type(data[key]) is type(value) and data[key] == value
               for key, value in expected.items())


_BACKGROUND_LAUNCH = ("host", "pid", "started_utc")
_BACKGROUND_RECORD_FIELDS = frozenset(_BACKGROUND_LAUNCH + (
    "updated_utc", "status", "state", "phase", "done", "total", "progress", "manifest_sha256",
    "error", "exit_code", "resumed",
))


def _background_attempt(record):
    identity = json.dumps([record[key] for key in _BACKGROUND_LAUNCH]).encode("ascii")
    return hashlib.sha256(identity).hexdigest()


def _background_binding(expected):
    if not isinstance(expected, dict):
        return None
    host, pid = expected.get("host"), expected.get("pid")
    if not isinstance(host, str) or not host.strip() or type(pid) is not int or not 0 < pid < (1 << 31):
        return None
    try:
        started = _utc_seconds(expected["started_utc"])
    except (KeyError, OSError, TypeError, ValueError, OverflowError):
        return None
    return started if started > 0 else None


def _background_work_fields(expected):
    return {key: value for key, value in expected.items() if key not in _BACKGROUND_RECORD_FIELDS}


def _background_hash(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _strong_background_work(fields):
    values = fields.values()
    return any(_background_hash(value) for value in values) or sum(
        type(value) is int or (isinstance(value, str) and bool(value.strip())) for value in values) >= 2


def _background_verifier(primary, tasks):
    """Select an unambiguous verifier from this host's existing configuration."""
    expected = primary.get("expected")
    original = _background_binding(expected)
    total, manifest, exit_file = primary.get("total"), primary.get("manifest"), primary.get("exitFile")
    if (original is None or type(total) is not int or not 0 < total <= (1 << 53)
            or not manifest or not exit_file):
        return None
    # Require a work digest or multiple meaningful work fields beyond launch identity and progress.
    primary_work = _background_work_fields(expected)
    if not _strong_background_work(primary_work):
        return None
    candidates = []
    for task in tasks:
        if not isinstance(task, dict) or task.get("id") == primary.get("id"):
            continue
        if task.get("manifest") != manifest or type(task.get("total")) is not int or task["total"] != total:
            continue
        binding = task.get("expected")
        started = _background_binding(binding)
        if started is None or started <= original or binding["host"] != expected["host"]:
            continue
        if task.get("exitFile"):
            candidates.append(task)
    if len(candidates) != 1:
        return None
    verifier = candidates[0]
    verifier_work = _background_work_fields(verifier["expected"])
    common = {key: value for key, value in verifier_work.items() if key in primary_work}
    if (verifier_work and not common) or not _matches(primary_work, common):
        return None
    paths = [primary.get("file"), verifier.get("file"), exit_file, verifier["exitFile"], manifest]
    if any(not isinstance(path, str) or not path for path in paths) or len(set(paths)) != len(paths):
        return None
    return verifier


def _background_exit(path, record, started, now):
    try:
        raw, mtime = _owned_bytes(path, 4096)
    except FileNotFoundError:
        return None
    if not started <= mtime <= now + 5:
        return None
    if re.fullmatch(rb"[+-]?\d{1,3}", raw.strip()):
        # Plain exit codes are only supported in launch-specific files.
        return int(raw), mtime
    data = json.loads(raw)
    identity = {key: record[key] for key in _BACKGROUND_LAUNCH}
    if not isinstance(data, dict) or not _matches(data, identity):
        return None
    code = data.get("exit_code")
    if type(code) is not int or not -999 <= code <= 999:
        raise ValueError("invalid exit code")
    return code, mtime


def _worker_arguments(argv, script, args):
    if not argv:
        return False
    suffix = os.fsencode(script)
    launcher = os.path.basename(argv[0]).lower()
    index = 0
    if re.fullmatch(rb"(?:python|pypy)(?:\d+(?:\.\d+)*)?", launcher):
        index = 1
        # Options with operands and inline programs are ambiguous.
        while index < len(argv) and argv[index] in (b"-B", b"-u", b"-E", b"-I", b"-s", b"-S"):
            index += 1
    elif re.fullmatch(rb"(?:ba|z|da|k)?sh|ruby|perl|node|rscript", launcher):
        index = 1
    if 0 < index < len(argv) and argv[index] == b"--":
        index += 1
    if index == len(argv):
        return False
    entry = argv[index]
    if entry != suffix and not entry.endswith(b"/" + suffix.lstrip(b"/")):
        return False
    flags = [os.fsencode(arg) for arg in args]
    return not flags or any(argv[i:i + len(flags)] == flags for i in range(index + 1, len(argv)))


def _linux_worker(pid):
    proc = Path("/proc") / str(pid)

    def start_ticks():
        if proc.stat().st_uid != os.getuid():
            raise PermissionError("process owner differs")
        # comm can contain spaces and parenthesis, so split after its closing delimiter.
        with (proc / "stat").open("rb") as f:
            fields = f.read(4096).rsplit(b") ", 1)[1].split()
        if fields[0] in (b"Z", b"X", b"x", b"T", b"t"):
            raise ProcessLookupError("process is not active")
        return int(fields[19])

    ticks = start_ticks()
    with (proc / "cmdline").open("rb") as f:
        raw = f.read(1024 * 1024 + 1)
    if ticks != start_ticks() or not raw.endswith(b"\0") or len(raw) > 1024 * 1024:
        raise ValueError("unverified process arguments")
    tick_rate = os.sysconf("SC_CLK_TCK")
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    if clock is None:  # Python 3.6 does not expose CLOCK_BOOTTIME.
        with open("/proc/uptime", "rb") as f:
            uptime = float(f.read(256).split()[0])
    else:
        uptime = time.clock_gettime(clock)
    # Round the start bound up rather than credit a replacement within the same clock tick.
    return (ticks + 1) / tick_rate + (time.time() - uptime), raw[:-1].split(b"\0")


def _mac_worker(pid):
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    # Darwin's proc_bsdinfo has 120 bytes of 32-bit fields and names before its start timeval.
    layout = struct.Struct("=30I2Q")
    info = ctypes.create_string_buffer(layout.size)

    def started():
        # PROC_PIDTBSDINFO from sys/proc_info.h.
        if libproc.proc_pidinfo(pid, 3, ctypes.c_uint64(0), info, layout.size) != layout.size:
            raise OSError(ctypes.get_errno(), "process info unavailable")
        fields = layout.unpack(info.raw)
        if fields[3] != pid or fields[5] != os.getuid():
            raise PermissionError("process owner differs")
        if fields[1] in (1, 4, 5):  # SIDL, SSTOP, SZOMB from sys/proc.h.
            raise ProcessLookupError("process is not active")
        return fields[-2:]

    start = started()
    # CTL_KERN, KERN_PROCARGS2: argc, exec path, padding, then NUL-terminated argv and environment.
    mib = (ctypes.c_int * 3)(1, 49, pid)
    buf = ctypes.create_string_buffer(1024 * 1024)
    size = ctypes.c_size_t(len(buf))
    if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), "process arguments unavailable")
    if start != started() or not 5 <= size.value <= len(buf):
        raise ValueError("process changed during read")
    argc, = struct.unpack_from("=i", buf.raw)
    _, separator, args = buf.raw[4:size.value].partition(b"\0")
    values = args.lstrip(b"\0").split(b"\0", max(0, argc))
    if not separator or argc <= 0 or len(values) != argc + 1:
        raise ValueError("invalid process arguments")
    return start[0] + start[1] / 1000000, values[:argc]


def _background_live(pid, started_by, spec):
    try:
        if sys.platform.startswith("linux"):
            birth, argv = _linux_worker(pid)
        elif sys.platform == "darwin":
            birth, argv = _mac_worker(pid)
        elif sys.platform == "win32":
            from win_background import background_live

            return background_live(pid, started_by, spec)
        else:
            return None
    except (FileNotFoundError, ProcessLookupError):
        return False
    except (ImportError, OSError, ValueError, IndexError, OverflowError):
        return None
    return 0 < birth <= started_by and _worker_arguments(argv, spec["script"], spec["args"])


def _background_counts(record, target):
    done, total = record.get("done"), record.get("total")
    if target is None and ((done is None and total is None)
                           or (type(done) is int and type(total) is int and done == total == 0)):
        return {}
    if (type(done) is not int or type(total) is not int or not 0 < total <= (1 << 53)
            or not 0 <= done <= total or (target is not None and target != total)):
        raise ValueError("invalid background counters")
    return dict(done=done, total=total)


def _read_background(spec, row, now, tasks):
    raw, mtime = _owned_bytes(spec["file"], 1024 * 1024)
    receipt = json.loads(raw)
    expected = spec["expected"]
    if not isinstance(receipt, dict) or not isinstance(expected, dict) or "started_utc" not in expected:
        return
    verifier = None
    if not _matches(receipt, expected):
        verifier = _background_verifier(spec, tasks)
        fixed = {key: value for key, value in expected.items() if key not in ("pid", "started_utc")}
        if (verifier is None or not _matches(receipt, fixed)
                or receipt.get("status") not in ("complete", "completed", "success", "succeeded")
                or _utc_seconds(receipt["started_utc"]) <= _background_binding(expected)):
            return
        # Keep the ordinary observation unknown until an independent verifier is checked.
        row = dict(state="unknown")
    pid, host = receipt.get("pid"), receipt.get("host")
    local = host == socket.gethostname()
    if (type(pid) is not int or not 0 < pid < (1 << 31) or not isinstance(host, str) or not host
            or (not local and "host" not in expected)):
        row["note"] = "后台记录的主机或进程身份待核实"
        return
    started = _utc_seconds(receipt["started_utc"])
    stamp = _utc_seconds(receipt["updated_utc"])
    if not 0 < started <= stamp <= now + 5:
        return
    row.update(stamp=stamp, attempt=_background_attempt(receipt))
    status, phase = receipt.get("status"), receipt.get("phase")
    code, failure, exit_record = None, None, None
    if status in ("failed", "error") or phase == "failed":
        note = "后台任务报告失败"
        error = receipt.get("error")
        if isinstance(error, str) and re.fullmatch(
                r"TimeoutExpired: Command '\['bjobs', '-w'\]' timed out after \d+(?:\.\d+)? seconds", error):
            note = "后台任务失败 · 队列查询超时"
        row.update(state="failed", note=note)
    elif verifier is not None:
        original_exit = _background_exit(spec["exitFile"], expected, _background_binding(expected), now)
        if original_exit is None or original_exit[0] == 0 or original_exit[1] >= started:
            return
        failure = original_exit[1]
    elif spec.get("exitFile"):
        exit_record = _background_exit(spec["exitFile"], receipt, started, now)
        if exit_record is not None:
            code = exit_record[0]
        if code is not None and code != 0:
            row.update(state="failed", note="后台任务以非零状态退出")

    row.update(_background_counts(receipt, spec.get("total")))
    if row["state"] == "failed":
        return
    if status in ("complete", "completed", "success", "succeeded"):
        if row.get("done") != row.get("total"):
            row["note"] = "完成记录的计数尚未齐全"
            return
        if spec.get("manifest"):
            digest = receipt.get("manifest_sha256")
            row["note"] = "完成记录的清单待核实"
            if phase != "ready" or not _background_hash(digest):
                return
            manifest, _ = _owned_bytes(spec["manifest"], 16 * 1024 * 1024)
            if hashlib.sha256(manifest).hexdigest() != digest:
                return
        elif "total" not in row and code != 0:
            row["note"] = "缺少完成计数或本次成功退出的凭据"
            return
        row.update(state="completed", note="后台任务完成凭据已核实")
        if spec.get("manifest"):
            return dict(row=row, receipt=receipt, started=started, digest=digest, exit=exit_record,
                        failure=failure, verifier=verifier)
    elif status == "running":
        if code == 0:
            row["note"] = "后台进程已退出，等待完成凭据"
            return
        started_by = started
        # A whole-second receipt can be written later in that same second. Its
        # file write must also precede any replacement claiming the recorded PID.
        if "." not in receipt["started_utc"] and stamp <= mtime <= stamp + 2:
            started_by = min(started + 0.999999, mtime)
        live = _background_live(pid, started_by, spec) if local else None
        if live is False:
            row["note"] = "记录中的后台进程已退出或身份已变化"
        elif live is None:
            row["note"] = "后台进程身份待核实"
        elif now - stamp > spec.get("stallSeconds", 900):
            row.update(state="stalled", note="后台进程存在，进度记录已过期")
        else:
            row.update(state="running", note="已核实后台进程")


def _independent_background_files(primary, verifier):
    paths = [primary["file"], verifier["file"], primary["exitFile"], verifier["exitFile"], primary["manifest"]]
    files = set()
    for name in paths:
        info = Path(name).expanduser().stat()
        identity = (info.st_dev, info.st_ino)
        if identity in files:
            return False
        files.add(identity)
    return True


def _resolve_background(primary, row, result, results):
    verifier = result["verifier"]
    verifier_id = "bg-" + verifier["id"]
    checked = results.get(verifier_id)
    replacement = result["row"]
    if (checked is None or checked["verifier"] is not None or checked["exit"] is None
            or checked["exit"][0] != 0 or checked["exit"][1] < checked["row"]["stamp"]
            or checked["started"] <= result["failure"]
            or checked["digest"] != result["digest"] or checked["row"]["stamp"] < replacement["stamp"]
            or checked["row"]["attempt"] == replacement["attempt"]):
        return
    work = {}
    for task, other in ((primary, checked), (verifier, result)):
        receipt = other["receipt"]
        shared = {key: value for key, value in _background_work_fields(task["expected"]).items() if key in receipt}
        if not _matches(receipt, shared):
            return
        work.update(shared)
    receipt = result["receipt"]
    parent = None
    if receipt["pid"] == checked["receipt"]["pid"]:
        # A resumed run can write two receipts under one PID for different stages.
        parent = receipt.get("parent_sha256")
        if (result["started"] == checked["started"] or receipt.get("resumed") is not True
                or not _background_hash(parent) or checked["receipt"].get("parent_sha256") != parent):
            return
    elif not _strong_background_work(work):
        return
    if not _independent_background_files(primary, verifier):
        return
    proof = dict(pid=receipt["pid"], started_utc=receipt["started_utc"], failure=result["failure"],
                 manifest=result["digest"])
    if parent is not None:
        proof["parent"] = parent
        checked["row"]["verified_parent"] = parent
    row.update(replacement, state="resolved", note="已恢复并通过验收", resolvedBy=verifier_id,
               recovery=proof)
    checked["row"].update(verified_recovery=checked["digest"], verified_exit=checked["exit"][1])


def background_rows(cfg):
    """Observe configured standalone tasks using local, attempt-specific receipts."""
    rows, results, seen, replacements = [], {}, set(), []
    tasks = cfg.get("backgroundTasks", [])
    for spec in tasks:
        if not isinstance(spec, dict):
            continue
        ident, name = spec.get("id"), spec.get("name")
        if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", ident):
            continue
        if not isinstance(name, str) or not name:
            continue
        row = dict(id="bg-" + ident, name=name, state="unknown", note="后台状态记录待核实")
        rows.append(row)
        duplicate = row["id"] in seen
        seen.add(row["id"])
        if duplicate:
            results[row["id"]] = None
        if isinstance(spec.get("unit"), str):
            row["unit"] = spec["unit"]
        try:
            result = _read_background(spec, row, time.time(), tasks)
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            continue
        if result is not None and not duplicate:
            results[row["id"]] = result
            if result["verifier"] is not None:
                replacements.append((spec, row, result))
    for spec, row, result in replacements:
        if results.get(row["id"]) is result:
            try:
                _resolve_background(spec, row, result, results)
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                continue
    return rows


def _progress(rows, config):
    for row in rows:
        key = row["id"]
        if row["state"] not in ("running", "completed") or not re.fullmatch(
                r"[0-9][a-zA-Z0-9_.\[\]-]{0,127}", key):
            continue
        try:
            data, mtime = small(Path.home() / ".hpc-progress" / (key + ".json"))
            done, total, stamp = (float(data[k]) for k in ("done", "total", "stamp"))
            start = float(row.get("start_hint") or 0)
            if not start and row.get("elapsed") is not None and row["state"] == "running":
                start = time.time() - row["elapsed"]
            if (data["id"] == key and start > 0 and start - 5 <= stamp <= time.time() + 5
                    and abs(mtime - stamp) < 60 and math.isfinite(total)
                    and 0 <= done <= total and total > 0):
                row.update(done=done, total=total, stamp=stamp,
                           workload=str(data.get("workload", ""))[:100])
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            pass
    return rows


def _campaigns(rows, config):
    for item in config.get("campaigns", []):
        # Estimate work units from an ordered generation checkpoint. Never certify results.
        name = item["name"]
        row = dict(id="@"+name, name=name, state="unknown", note="无法核实检查点")
        rows.append(row)
        try:
            data, stamp = small(Path(item["path"]))
            gen, size, limit = data["generation"], item["size"], item["generations"]
            if not 1 <= gen <= limit:
                continue
            if "scores" in data:
                count = len(data["scores"])
            else:
                if data["stage"] not in ("wrf", "materialize"):
                    continue
                count = len(data["accepted"]) if data["stage"] == "wrf" else 0
            if not 0 <= count <= size:
                continue
            done = (gen - 1)*size + count
            state = "paused" if item.get("paused") or data.get("stop_reason") else "unknown"
            if state == "unknown" and 0 <= time.time()-stamp < 1800 and done < size*limit:
                state = "running"
            row.update(done=done, total=size*limit, stamp=stamp, state=state,
                       attempt=str(item["run"]), progress=done/(size*limit),
                       note="第 %d/%d 代 · %d/%d · 检查点估算，未验收" % (gen, limit, done, size*limit))
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return rows


def cycles(rows, config):
    """Read consecutive cycle receipts. These are progress hints, not scientific QC."""
    for row in rows:
        spec = config.get("cycles", {}).get(row["id"])
        if not spec or row["name"] != spec["name"] or row["state"] != "running":
            continue
        stamps = spec["stamps"]
        root = Path(spec["folder"])
        times = []
        try:
            if not 0 < len(stamps) <= 500 or len(set(stamps)) != len(stamps):
                raise ValueError("invalid cycle sequence")
            published = set(os.listdir(str(root)))
            for key in stamps:
                if key not in published:
                    break
                times.append(key)
            if not times:
                continue
            recent = []
            for key in times:
                data, ts = small(root / key / "COMPLETE.json")
                if (data.get("stamp") != key or data.get("status") != "PASS"
                        or data.get("group") != spec["group"]):
                    raise ValueError("inconsistent cycle")
                if ts >= float(row["start_hint"]) and ts <= time.time():
                    recent.append(ts)
            row.update(done=len(times), total=len(stamps), stamp=ts, receipts=recent[-8:],
                       note="已发布 %d/%d 轮" % (len(times), len(stamps)))
        except (OSError, ValueError, KeyError, TypeError):
            row["note"] = "轮次记录待核实"
    return rows


# WRF runs in probe() while scheduler freshness metadata is still available.
READERS = {"progress": _progress, "campaigns": _campaigns, "cycles": cycles}
PLUGINS = ("wrf",) + tuple(READERS)


def apply_plugins(rows, config):
    enabled = config.get("plugins", PLUGINS)
    if any(key not in PLUGINS for key in enabled):
        raise ValueError("Unknown progress reader")
    for key, reader in READERS.items():
        if key in enabled:
            rows = reader(rows, config)
    return rows


def supplement(rows, config):
    """Legacy entry point used by older probes."""
    return _campaigns(_progress(rows, config), config)
