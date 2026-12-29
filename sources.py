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
from collections import Counter, OrderedDict
from datetime import datetime, timezone
from pathlib import Path

if "_open_work_dir" not in globals():
    from probe import _open_work_dir, _safe_open, _wrf


def small(path):
    st = path.lstat()
    if (path.is_symlink() or not path.is_file() or st.st_uid != os.getuid()
            or st.st_size > 1024 * 1024):
        raise ValueError("invalid file")
    with path.open("rb") as f:
        return json.loads(f.read(1024 * 1024)), st.st_mtime


def _owned_bytes(value, limit, identities=None):
    path = Path(value).expanduser()
    if sys.platform == "win32":
        try:
            from win_background import owned_bytes
        except ImportError:
            raise ValueError("Windows receipt verification is unavailable") from None
        return owned_bytes(path, limit, identities)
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
    if identities is not None and st.st_ino:
        identities.append((st.st_dev, st.st_ino))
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


def _sha256_hex(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


# The local collector also validates background history hashes.
_background_hash = _sha256_hex


def _strong_background_work(fields):
    values = fields.values()
    return any(_sha256_hex(value) for value in values) or sum(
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
        if not isinstance(task, dict) or task.get("id") == primary.get("id") or task.get("retryOf"):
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


def _background_exit(path, record, started, now, identities=None):
    try:
        raw, mtime = _owned_bytes(path, 4096, identities)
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
    identities = []
    raw, mtime = _owned_bytes(spec["file"], 1024 * 1024, identities)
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
    exit_invalid = False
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
    if verifier is None and spec.get("exitFile"):
        try:
            exit_record = _background_exit(spec["exitFile"], receipt, started, now, identities)
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            if row["state"] != "failed":
                raise
            exit_invalid = True
        if exit_record is not None:
            code = exit_record[0]
        if code is not None and code != 0 and row["state"] != "failed":
            row.update(state="failed", note="后台任务以非零状态退出")

    if len(identities) == 2:
        # Bind proof to the actual open handles, including across remote probes.
        row["_retryFiles"] = [hashlib.sha256(repr(key).encode()).hexdigest() for key in identities]
    row.update(_background_counts(receipt, spec.get("total")))
    if row["state"] == "failed":
        if code is not None and code != 0:
            row["failureCode"] = "exit " + str(code)
        if not exit_invalid and code != 0:
            row["retryFailureAt"] = max(stamp, exit_record[1]) if exit_record else stamp
            if exit_record is not None:
                row["_retryExitAt"] = exit_record[1]
        return
    if status in ("complete", "completed", "success", "succeeded"):
        if row.get("done") != row.get("total"):
            row["note"] = "完成记录的计数尚未齐全"
            return
        if spec.get("manifest"):
            digest = receipt.get("manifest_sha256")
            row["note"] = "完成记录的清单待核实"
            if phase != "ready" or not _sha256_hex(digest):
                return
            manifest, _ = _owned_bytes(spec["manifest"], 16 * 1024 * 1024)
            if hashlib.sha256(manifest).hexdigest() != digest:
                return
        elif "total" not in row and code != 0:
            row["note"] = "缺少完成计数或本次成功退出的凭据"
            return
        row.update(state="completed", note="后台任务完成凭据已核实")
        if not spec.get("exitFile") or (code == 0 and exit_record[1] >= stamp):
            row["retryCompletionVerified"] = True
            if exit_record is not None:
                row["_retryExitAt"] = exit_record[1]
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
                or not _sha256_hex(parent) or checked["receipt"].get("parent_sha256") != parent):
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
            if any(isinstance(data[k], bool) for k in ("done", "total", "stamp")):
                continue
            done, total, stamp = (float(data[k]) for k in ("done", "total", "stamp"))
            start = float(row.get("start_hint") or 0)
            if not start and row.get("elapsed") is not None and row["state"] == "running":
                start = time.time() - row["elapsed"]
            if (data["id"] == key and start > 0 and start - 5 <= stamp <= time.time() + 5
                    and abs(mtime - stamp) < 60 and math.isfinite(total)
                    and 0 <= done <= total and total > 0):
                row.pop("progressBasis", None)
                row.update(done=done, total=total, stamp=stamp,
                           workload=str(data.get("workload", ""))[:100])
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            pass
    return rows


_CAMPAIGN_ERRORS = (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError)


def _campaign_require(condition):
    if not condition:
        raise ValueError("inconsistent campaign metadata")


def _campaign_int(value, maximum):
    return type(value) is int and 1 <= value <= maximum


def _campaign_parent(path, dirs):
    if path in dirs:
        dirs.move_to_end(path)
        return dirs[path]
    if path == path.parent:
        fd = _safe_open(str(path), directory=True)
    else:
        fd = _safe_open(path.name, parent=_campaign_parent(path.parent, dirs), directory=True)
    if len(dirs) >= 32:
        _, old_fd = dirs.popitem(last=False)
        os.close(old_fd)
    dirs[path] = fd
    return fd


def _campaign_json(path, budget, dirs=None):
    _campaign_require(hasattr(os, "O_NOFOLLOW") and budget["reads"] > 0 and budget["bytes"] > 0
                      and time.monotonic() <= budget["deadline"])
    budget["reads"] -= 1
    parent = _open_work_dir(str(path.parent)) if dirs is None else _campaign_parent(path.parent, dirs)
    try:
        with os.fdopen(_safe_open(path.name, parent=parent), "rb") as stream:
            before = os.fstat(stream.fileno())
            limit = min(1024 * 1024, budget["bytes"])
            _campaign_require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid()
                              and before.st_size <= limit)
            raw = stream.read(before.st_size + 1)
            after = os.fstat(stream.fileno())
    finally:
        if dirs is None:
            os.close(parent)
    budget["bytes"] -= len(raw)
    _campaign_require(len(raw) == before.st_size and
                      (before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
                      (after.st_size, after.st_mtime_ns, after.st_ctime_ns))

    def pairs(items):
        data = {}
        for key, value in items:
            _campaign_require(key not in data)
            data[key] = value
        return data

    def invalid(_):
        raise ValueError("nonfinite campaign metadata")

    data = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=invalid)
    _campaign_require(isinstance(data, dict))
    return data, hashlib.sha256(raw).hexdigest(), before.st_mtime


def _campaign_indices(value, size):
    _campaign_require(isinstance(value, list) and 0 < len(value) <= size
                      and all(_campaign_int(index, size) for index in value))
    indices = set(value)
    _campaign_require(len(indices) == len(value))
    return indices


def _campaign_number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _campaign_directory(root, generation, stage, attempt):
    return root / ("g%02d" % generation) / stage / ("attempt%02d" % attempt)


class _GenerationReceipts:
    def __init__(self, item, budget, dirs):
        self.path = Path(item["path"]).expanduser()
        self.root = self.path.parent
        self.size = item["size"]
        self.generations = item["generations"]
        self.budget = budget
        self.dirs = dirs
        self.intents = {}
        self.ledger_stamps = []
        _campaign_require(self.path.is_absolute() and ".." not in self.path.parts
                          and len(self.path.parts) <= 48 and
                          _campaign_int(self.size, 128) and _campaign_int(self.generations, 128)
                          and self.size * self.generations <= 4096)
        self.checkpoint, self.digest, self.stamp = self.read(self.path)
        self.generation = self.checkpoint["generation"]
        self.stage = self.checkpoint["stage"]
        self.attempt = self.checkpoint["attempt"]
        self.phase = self.checkpoint["phase"]
        _campaign_require(_campaign_int(self.generation, self.generations)
                          and self.stage in ("materialize", "wrf")
                          and _campaign_int(self.attempt, 1000)
                          and self.phase in ("ready", "intent", "running", "failed", "finished"))
        self.indices = _campaign_indices(self.checkpoint["indices"], self.size)
        self.context = {key: self.checkpoint[key] for key in ("run", "manifest_sha", "state_sha")}
        _campaign_require(isinstance(item["runId"], str) and bool(item["runId"].strip())
                          and self.context["run"] == item["runId"]
                          and all(_sha256_hex(self.context[key])
                                  for key in ("manifest_sha", "state_sha")))
        self.keys = {str(index) for index in range(1, self.size + 1)}

    def read(self, path):
        return _campaign_json(path, self.budget, self.dirs)

    def intent(self, generation, stage, attempt):
        key = generation, stage, attempt
        if key in self.intents:
            return self.intents[key]
        directory = _campaign_directory(self.root, *key)
        intent, digest, _ = self.read(directory / (stage + ".intent.json"))
        expected = dict(run=self.context["run"], manifest_sha=self.context["manifest_sha"],
                        generation=generation, stage=stage, attempt=attempt)
        if generation == self.generation:
            expected["state_sha"] = self.context["state_sha"]
        _campaign_require(_matches(intent, expected) and _sha256_hex(intent.get("state_sha")))
        indices = _campaign_indices(intent["indices"], self.size)
        self.intents[key] = directory, intent, digest, indices
        return self.intents[key]

    def ledger(self, generation):
        path = self.root / ("g%02d" % generation) / "wrf.accepted.json"
        try:
            ledger, _, stamp = self.read(path)
        except FileNotFoundError:
            if generation < self.generation:
                raise
            return {}
        _campaign_require(ledger.keys() == self.keys)
        if generation < self.generation:
            self.ledger_stamps.append(stamp)
        return ledger

    def score_row(self, row):
        _campaign_require(isinstance(row, dict) and _campaign_int(row.get("attempt"), 1000)
                          and _campaign_int(row.get("job"), (1 << 63) - 1)
                          and _campaign_number(row.get("J"))
                          and all(_sha256_hex(row.get(key))
                                  for key in ("intent_sha", "done_sha", "score_sha")))

    def previous(self):
        for generation in range(1, self.generation):
            ledger = self.ledger(generation)
            state_shas, jobs = set(), {}
            for particle, row in ledger.items():
                state_shas.add(self.check_score(generation, int(particle), row))
                _campaign_require(jobs.setdefault(row["attempt"], row["job"]) == row["job"])
            _campaign_require(len(state_shas) == 1)
        return (self.generation - 1) * self.size

    def checked_done(self, directory, particle, stage, row):
        done, digest, _ = self.read(directory / (stage + ".done.json"))
        _campaign_require(digest == row["done_sha"] and
                          _matches(done, dict(job=row["job"], particle=particle,
                                              intent_sha=row["intent_sha"])))
        return done

    def check_materialized(self, generation, particle, row, state_sha):
        _campaign_require(isinstance(row, dict) and _campaign_int(row.get("attempt"), 1000)
                          and _campaign_int(row.get("job"), (1 << 63) - 1)
                          and all(_sha256_hex(row.get(key))
                                  for key in ("intent_sha", "done_sha", "qc_sha", "input_sha")))
        directory, intent, digest, indices = self.intent(generation, "materialize", row["attempt"])
        _campaign_require(digest == row["intent_sha"] and particle in indices
                          and intent["state_sha"] == state_sha)
        directory = directory / ("p%02d" % particle)
        done = self.checked_done(directory, particle, "materialize", row)
        qc, digest, _ = self.read(directory / "qc.json")
        _campaign_require(digest == row["qc_sha"] and
                          _matches(done, {key: row[key] for key in ("qc_sha", "input_sha")}) and
                          _matches(qc, dict(generation=generation, particle=particle,
                                            wrfinput_sha256=row["input_sha"])) and qc["pass"] is True)

    def check_score(self, generation, particle, row, live=None):
        self.score_row(row)
        directory, intent, digest, indices = self.intent(generation, "wrf", row["attempt"])
        _campaign_require(digest == row["intent_sha"] and particle in indices)
        directory = directory / ("p%02d" % particle)
        done = self.checked_done(directory, particle, "wrf", row) if live is None else live
        score, digest, _ = self.read(directory / "score.json")
        materialized = intent["materialized"][str(particle)]
        _campaign_require(digest == row["score_sha"] and done["score_sha"] == digest
                          and _campaign_number(score["J"]) and _campaign_number(done["J"])
                          and score["J"] == done["J"] == row["J"]
                          and _matches(score, dict(job=str(row["job"]), index=str(particle)))
                          and done["materialized"] == materialized)
        if generation == self.generation:
            _campaign_require(self.checkpoint["materialized"][str(particle)] == materialized)
        self.check_materialized(generation, particle, materialized, intent["state_sha"])
        return intent["state_sha"]

    def current_intent(self):
        directory, intent, digest, indices = self.intent(self.generation, self.stage, self.attempt)
        _campaign_require(indices == self.indices and
                          intent["materialized"] == self.checkpoint["materialized"] and
                          isinstance(self.checkpoint["materialized"], dict) and
                          _campaign_int(self.checkpoint["job"], (1 << 63) - 1) and
                          isinstance(self.checkpoint["name"], str) and
                          re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", self.checkpoint["name"]))
        return directory, digest

    def counts(self, live_intent):
        previous = self.previous()
        ledger = self.ledger(self.generation)
        checkpoint_rows = self.checkpoint["accepted"] if self.stage == "wrf" else {}
        _campaign_require(isinstance(checkpoint_rows, dict) and checkpoint_rows.keys() <= self.keys
                          and (self.stage == "wrf" or not ledger)
                          and all(key not in ledger or ledger[key] == row
                                  for key, row in checkpoint_rows.items()))
        accepted = dict(ledger, **checkpoint_rows)
        for key, row in accepted.items():
            self.check_score(self.generation, int(key), row)
            _campaign_require(row["attempt"] <= self.attempt)
            if live_intent is not None and row["attempt"] == self.attempt:
                _campaign_require(row["job"] == self.checkpoint["job"])
        live_count, degraded, stamp = 0, False, self.stamp
        if live_intent is not None and self.stage == "wrf":
            directory, digest = live_intent
            for index in sorted(self.indices):
                if str(index) in accepted:
                    continue
                try:
                    done, done_sha, mtime = self.read(directory / ("p%02d" % index) / "wrf.done.json")
                except FileNotFoundError:
                    continue
                except _CAMPAIGN_ERRORS:
                    degraded = True
                    continue
                try:
                    _campaign_require(_matches(done, dict(job=self.checkpoint["job"], particle=index,
                                                          intent_sha=digest)))
                    row = dict(done, done_sha=done_sha, attempt=self.attempt)
                    self.check_score(self.generation, index, row, live=done)
                except _CAMPAIGN_ERRORS:
                    degraded = True
                    continue
                live_count += 1
                stamp = max(stamp, mtime)
        return previous + len(accepted), len(accepted) + live_count, stamp, degraded


def _campaign_workers(receipts, scheduler_rows, scheduler, parent, directory):
    base = str(receipts.checkpoint["job"])
    index = r"([1-9]\d{0,2})"
    if scheduler == "slurm":
        pattern = re.compile(base + "_" + index)
    elif scheduler == "lsf":
        pattern = re.compile(base + r"\[" + index + r"\]")
    elif scheduler == "pbs":
        suffix = r"(\.[A-Za-z0-9][A-Za-z0-9.-]{0,127})?"
        pattern = re.compile(base + r"\[" + index + r"\]" + suffix)
        variants = re.compile(base + r"(?:\[[\d,: %\-]*\])?" + suffix + r"(@[\w.-]+)?")
        servers = {match.groups() for job in scheduler_rows
                   for match in [variants.fullmatch(job["id"])] if match is not None}
        if len(servers) != 1 or next(iter(servers))[1] is not None:
            return []
    else:
        return []
    name = receipts.checkpoint["name"]
    linked = []
    for job in scheduler_rows:
        match = pattern.fullmatch(job["id"])
        if match is None:
            continue
        index = int(match[1])
        if index in receipts.indices and job["name"] in (name, "%s[%d]" % (name, index)):
            particle = directory / ("p%02d" % index) if receipts.stage == "wrf" else None
            linked.append((job, parent, index, particle))
    return linked


def _generation_snapshot(item, row, scheduler_rows, scheduler, budget, dirs):
    receipts = _GenerationReceipts(item, budget, dirs)
    live_intent, workers = None, []
    if receipts.phase == "running":
        live_intent = receipts.current_intent()
        workers = _campaign_workers(receipts, scheduler_rows, scheduler, row["id"], live_intent[0])
    data = dict(generation=receipts.generation, generations=receipts.generations,
                generationSize=receipts.size, attempt=receipts.context["run"])
    states = {job["state"] for job, _, _, _ in workers}
    if receipts.phase == "failed":
        data["state"] = "failed"
    elif item.get("paused"):
        data["state"] = "paused"
    elif receipts.phase == "running":
        for state in ("running", "queued", "paused"):
            if state in states:
                data["state"] = state
                break
    try:
        accepted, generation_done, stamp, degraded = receipts.counts(live_intent)
    except _CAMPAIGN_ERRORS:
        data["note"] = "计分或验收记录待核实"
    else:
        done = (receipts.generation - 1) * receipts.size + generation_done
        total = receipts.size * receipts.generations
        data.update(accepted=accepted, generationDone=generation_done, done=done, total=total,
                    stamp=stamp, progress=done / total,
                    note="部分实时计分记录待核实" if degraded else "计分进度 · 科研验收另行核实")
        if not degraded:
            # Adjacent accepted generations include queueing, retries, and array concurrency.
            # These stamps reuse the ledger reads already required for progress verification.
            data["generationReceipts"] = receipts.ledger_stamps[-8:]
        if receipts.phase == "finished":
            reason = receipts.checkpoint.get("stop_reason")
            if (receipts.stage == "wrf" and accepted == receipts.generation * receipts.size
                    and isinstance(reason, str) and reason.strip()):
                data.update(state="completed", generationReceiptVerified=True,
                            note="调度结束 · 科研验收另行核实")
            else:
                data["note"] = "结束记录待核实"
    # Preserve a separate check for array identity even if historical verification
    # uses up its budget. Reopen by path to detect replacement of the campaign root.
    confirm = {"reads": 1, "bytes": 1024 * 1024, "deadline": time.monotonic() + 1}
    if _campaign_json(receipts.path, confirm)[1] != receipts.digest:
        return []
    row.update(data)
    return workers


def _campaign_wrf_path(particle):
    fd = _open_work_dir(str(particle))
    try:
        if os.fstat(fd).st_uid != os.getuid():
            return None
        try:
            entries = os.scandir(fd)
        except TypeError:
            # Python 3.6 on Linux lacks the fd form of scandir.
            entries = os.scandir("/proc/self/fd/%d" % fd)
        name = None
        with entries:
            for count, entry in enumerate(entries):
                if count >= 64:
                    return None
                if re.fullmatch(r"wrf-attempt-[A-Za-z0-9_-]{1,64}", entry.name):
                    if name is not None or not entry.is_dir(follow_symlinks=False):
                        return None
                    name = entry.name
        return str(particle / name / "wrf") if name is not None else None
    finally:
        os.close(fd)


def _link_campaign_workers(workers, rows, config):
    if not workers:
        return
    claims = Counter(job["id"] for job, _, _, _ in workers)
    row_counts = Counter(job["id"] for job in rows)
    paths = {}
    for job in rows:
        if job["state"] not in ("running", "paused"):
            continue
        for cwd in (job.get("cwd"), config.get("wrf", {}).get(job["id"])):
            if isinstance(cwd, str) and cwd.startswith("/") and ".." not in cwd.split("/"):
                path = os.path.normpath("/" + cwd.lstrip("/"))
                paths.setdefault(path, set()).add(job["id"])
    fresh, remaining = config.get("_campaign_wrf", ({}, 0))
    if "wrf" not in config.get("plugins", ("wrf",)):
        remaining = 0
    for job, parent, index, particle in workers:
        if claims[job["id"]] != 1 or row_counts[job["id"]] != 1:
            continue
        job.update(parentId=parent, unitIndex=index, role="worker")
        if job.get("progressBasis") == "wrf":
            for key in ("progressBasis", "done", "total", "stamp"):
                job.pop(key, None)
        if particle is None or "done" in job or "total" in job:
            continue
        job["progressBasis"] = "wrf"
        if job["id"] not in fresh or remaining <= 0:
            continue
        remaining -= 1
        try:
            path = _campaign_wrf_path(particle)
            if path is not None and paths.get(path, set()) <= {job["id"]}:
                progress = _wrf(path, fresh[job["id"]], owned=True)
                if progress:
                    job.update(progress, progressBasis="wrf")
        except _CAMPAIGN_ERRORS:
            continue


def _campaigns(rows, config):
    scheduler_rows = tuple(rows)
    workers = []
    budget = {"reads": 26000, "bytes": 64 * 1024 * 1024, "deadline": time.monotonic() + 20}
    campaign_names = Counter(item["name"] for item in config.get("campaigns", []))
    roots = {}
    for item in config.get("campaigns", []):
        if item.get("receiptLayout") == "generation-v1":
            try:
                path = Path(item["path"]).expanduser()
                if path.is_absolute() and ".." not in path.parts:
                    roots[item["name"]] = "/" + str(path.parent).lstrip("/")
            except (TypeError, ValueError, KeyError, RuntimeError):
                pass
    root_claims = Counter(roots.values())
    for item in config.get("campaigns", []):
        # Estimate work units from an ordered generation checkpoint. Never certify results.
        name = item["name"]
        row = dict(id="@"+name, name=name, state="unknown", note="无法核实检查点")
        rows.append(row)
        if "receiptLayout" in item:
            if (item["receiptLayout"] == "generation-v1" and campaign_names[name] == 1
                    and root_claims[roots.get(name)] == 1):
                dirs = OrderedDict()
                try:
                    workers.extend(_generation_snapshot(item, row, scheduler_rows,
                                                         config.get("detected"), budget, dirs))
                except _CAMPAIGN_ERRORS:
                    pass
                finally:
                    for fd in dirs.values():
                        os.close(fd)
            continue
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
    _link_campaign_workers(workers, scheduler_rows, config)
    return rows


def _cycle_times(root, group, stamps, budget, now):
    if (not 0 < len(stamps) <= 500 or len(set(stamps)) != len(stamps)
            or ".." in root.parts or len(root.parts) > 48):
        raise ValueError("invalid cycle sequence")
    times, dirs = [], OrderedDict()
    try:
        _campaign_parent(root, dirs)
        for key in stamps:
            if not isinstance(key, str) or not key or "/" in key or key in (".", ".."):
                raise ValueError("invalid cycle stamp")
            path = root / key
            try:
                data, _, mtime = _campaign_json(path / "COMPLETE.json", budget, dirs)
            except FileNotFoundError:
                # A published directory without its receipt is inconsistent.
                try:
                    path.lstat()
                except FileNotFoundError:
                    break
                raise
            if not _matches(data, dict(stamp=key, status="PASS", group=group)):
                raise ValueError("inconsistent cycle")
            if "completed_utc" in data and abs(_utc_seconds(data["completed_utc"]) - mtime) > 60:
                raise ValueError("inconsistent cycle completion time")
            if not 0 < mtime <= now:
                raise ValueError("invalid cycle completion time")
            times.append(mtime)
    finally:
        for fd in dirs.values():
            os.close(fd)
    return times


def _cycle_start(row, now):
    try:
        start = float(row.get("start_hint"))
        submitted = row.get("submitted", 0)
        if 0 <= submitted <= start <= now and start > 0:
            return start
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def _cycle_timing(row, peers, times, now):
    start = _cycle_start(row, now)
    if start is None or any(peer is not row and peer["state"] == "running" for peer in peers):
        return [], {"invalid": True}
    # Report observed allocation boundaries so a later poll can still compare
    # resource configurations after a finished scheduler row ages out.
    allocations = []
    for peer in peers:
        if peer is row:
            continue
        began = _cycle_start(peer, now)
        finished = peer.get("finished")
        if began is None or began >= start:
            continue
        end = start
        if type(finished) in (int, float) and began <= finished < start:
            end = finished
        allocations.append([began, end, peer.get("resources")])
    allocations = sorted(allocations, key=lambda allocation: allocation[0])[-63:]
    allocations.append([start, now, row.get("resources")])

    # Reordered or repeated timestamps cannot establish the cadence of this
    # canonical chain, even when all cycle counts are independently valid.
    if any(a >= b for a, b in zip(times, times[1:])):
        return [], {"invalid": True, "allocations": allocations}
    live = [stamp for stamp in times if stamp >= start][-8:]
    older = [stamp for stamp in times if stamp < start][-16:]
    history = [[b, b - a] for a, b in zip(older, older[1:])]
    return live, {"start": start, "history": history, "allocations": allocations}


def _unique_cycle_writer(row, peers, stamp, now):
    for peer in peers:
        if peer is row or peer["state"] == "queued":
            continue
        if peer["state"] in ("failed", "completed") and 0 < (peer.get("finished") or 0) < stamp:
            continue
        start = _cycle_start(peer, now)
        if start is None or start <= stamp:
            return False
    return True


def cycles(rows, config):
    """Read one canonical chain per configured cycle group, within a shared budget."""
    definitions = config.get("cycles", {})
    identifiers = Counter(row["id"] for row in rows)
    terminal_ids = set(config.get("_terminalCycles", ()))
    terminal_ids.update(link["retry"]["id"] for link in config.get("retryLinks", [])
                        if "dependency" in link)
    groups = {}
    for row in rows:
        spec = definitions.get(row["id"])
        if not spec or row["name"] != spec["name"] or identifiers[row["id"]] != 1:
            continue
        key = (Path(spec["folder"]).expanduser().absolute(), spec["group"], tuple(spec["stamps"]))
        groups.setdefault(key, []).append(row)
    # Receipt scans share a small deadline apart from scheduler and campaign work.
    budget = {"reads": 5000, "bytes": 64 * 1024 * 1024, "deadline": time.monotonic() + 5}
    now = time.time()
    for (root, group, stamps), peers in groups.items():
        active = [row for row in peers if row["state"] == "running"]
        terminal = [row for row in peers if row["state"] == "completed" and
                    (row.get("_cycleParent") or row["id"] in terminal_ids)]
        if not active and not terminal:
            continue
        try:
            times = _cycle_times(root, group, stamps, budget, now)
        except _CAMPAIGN_ERRORS:
            for row in active + terminal:
                row["cycleReadInvalid"] = True
                row["note"] = "轮次记录待核实"
            continue
        for row in terminal:
            # A successful wrapper may have done no work. Require the whole
            # contiguous sequence, and let identity check its final timestamp.
            if (times and len(times) == len(stamps)
                    and _unique_cycle_writer(row, peers, times[-1], now)
                    and all(a < b for a, b in zip(times, times[1:]))):
                row.update(done=len(times), total=len(stamps), stamp=times[-1])
            else:
                row["cycleReadInvalid"] = True
        for row in active:
            recent, evidence = _cycle_timing(row, peers, times, now)
            if times and not _unique_cycle_writer(row, peers, times[-1], now):
                evidence["ambiguousWriter"] = True
            row.pop("progressBasis", None)
            row.update(done=len(times), total=len(stamps), receipts=recent, cycleEvidence=evidence,
                       note="已发布 %d/%d 轮" % (len(times), len(stamps)))
            if times:
                row["stamp"] = times[-1]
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
