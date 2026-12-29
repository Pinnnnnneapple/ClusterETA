"""Read-only scheduler and application progress probe for Python 3.6 and later."""

import getpass
import hashlib
import json
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import time
from collections import Counter
from datetime import datetime
from fnmatch import fnmatchcase


COMMAND_TIMEOUT = 7
COMMAND_LIMIT = 2 * 1024 * 1024
NAMELIST_LIMIT = 64 * 1024
LOG_TAIL = 64 * 1024
MAX_WRF_JOBS = 128
MAX_LOG_JOBS = 128
LSF_FIELDS = "jobid jobindex stat submit_time start_time run_time slots exec_cwd job_name"
LSF_FORMAT = LSF_FIELDS + " finish_time command delimiter='|'"
LSF_LEGACY_FORMAT = LSF_FIELDS + " delimiter='|'"
PBS_ID = re.compile(r"\d+(?:\[[\d,: %\-]*\])?(?:\.[\w.-]+)?(?:@[\w.-]+)?")
LSF_ID = re.compile(r"\d+(?:\[[\d,:%\-]+\])?(?:@[\w.-]+)?")
LSF_ARRAY_SUFFIX = re.compile(r"\s*\[([\d,:%\-]+)\]$")
SLURM_ID = re.compile(r"\d+(?:_\d+|_\[[\d,:%\-]+\]|\+\d+)?")
STATES = {
    "lsf": {
        "RUN": "running", "PEND": "queued", "WAIT": "queued", "FWD_PEND": "queued",
        "PSUSP": "paused", "USUSP": "paused", "SSUSP": "paused",
        "DONE": "completed", "EXIT": "failed", "ZOMBI": "failed",
    },
    "pbs": {
        "R": "running", "E": "running", "Q": "queued", "W": "queued",
        "T": "queued", "H": "paused", "S": "paused", "U": "paused",
    },
    "slurm": {
        "RUNNING": "running", "COMPLETING": "running", "SIGNALING": "running",
        "STAGE_OUT": "running", "PENDING": "queued", "CONFIGURING": "queued",
        "REQUEUED": "queued", "REQUEUE_FED": "queued", "RESIZING": "running",
        "SUSPENDED": "paused", "STOPPED": "paused", "REQUEUE_HOLD": "paused",
        "COMPLETED": "completed", "BOOT_FAIL": "failed", "CANCELLED": "failed",
        "DEADLINE": "failed", "FAILED": "failed", "NODE_FAIL": "failed",
        "OUT_OF_MEMORY": "failed", "PREEMPTED": "failed", "REVOKED": "failed",
        "SPECIAL_EXIT": "failed", "TIMEOUT": "failed",
    },
}
EMPTY_LSF = {"no job found", "no unfinished job found"}


class ProbeError(RuntimeError):
    """The scheduler did not supply a trustworthy snapshot."""


class CommandExit(ProbeError):
    def __init__(self, tool, code, diagnostic):
        self.diagnostic = diagnostic
        super().__init__("{} exited {}{}".format(
            tool, code, " (" + diagnostic + ")" if diagnostic else ""
        ))


def _query(argv):
    """Bound stdout and stderr jointly without temporary files or a shell."""
    env = dict(os.environ, LC_ALL="C", SLURM_TIME_FORMAT="standard")
    for key in ("SACCT_FORMAT", "SACCT_FEDERATION", "SLURM_CLUSTERS", "SQUEUE_FORMAT",
                "SQUEUE_FORMAT2", "SQUEUE_FEDERATION", "LSB_BJOBS_FORMAT"):
        env.pop(key, None)
    tool = argv[0]
    buffers = [bytearray(), bytearray()]
    deadline = time.monotonic() + COMMAND_TIMEOUT
    try:
        with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env, start_new_session=True) as proc:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ, 0)
                    selector.register(proc.stderr, selectors.EVENT_READ, 1)
                    while selector.get_map():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(argv, COMMAND_TIMEOUT)
                        for key, _ in selector.select(remaining):
                            data = os.read(key.fd, 32768)
                            if not data:
                                selector.unregister(key.fd)
                                continue
                            buffers[key.data].extend(data)
                            if sum(map(len, buffers)) > COMMAND_LIMIT:
                                raise ProbeError("{} output exceeded the limit".format(tool))
                code = proc.wait(timeout=max(0, deadline - time.monotonic()))
            except BaseException:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
    except subprocess.TimeoutExpired:
        raise ProbeError("{} timed out".format(tool))
    except OSError as exc:
        raise ProbeError("{} unavailable ({})".format(tool, exc.strerror))
    stdout, stderr = (buffer.decode("utf-8", errors="replace") for buffer in buffers)
    message = " ".join(("{} {}".format(stdout, stderr)).split()).rstrip(".").lower()
    if tool == "bjobs" and message in EMPTY_LSF:
        return ""
    if code:
        # Custom LSF stdout can contain full user commands, even on failure.
        diagnostic = ("" if tool == "bjobs" and LSF_FORMAT in argv else
                      " ".join((stderr or stdout).split())[:160])
        raise CommandExit(tool, code, diagnostic)
    if not stdout.strip() and stderr.strip():
        raise ProbeError("{} produced diagnostics without a snapshot".format(tool))
    return stdout


def _field(value):
    if value.lower() in {"", "-", "--", "n/a", "none", "unknown", "not set", "(null)"}:
        return ""
    return value


def _wall_seconds(value):
    value = value.strip()
    if re.fullmatch(r"\d{1,12}", value):
        return int(value)
    match = re.fullmatch(r"(?:(\d{1,8})-)?(\d{1,8}):(\d{2})(?::(\d{2}))?", value)
    if not match:
        return None
    days, first, second, third = match.groups()
    if third is None and days is None:
        minutes, seconds = int(first), int(second)
        return 60 * minutes + seconds if seconds < 60 else None
    if third is None:
        return None
    hours, minutes, seconds = int(first), int(second), int(third)
    if minutes >= 60 or seconds >= 60:
        return None
    return int(days or 0) * 86400 + hours * 3600 + minutes * 60 + seconds


def _clock(value):
    """Parse local scheduler time, returning epoch and displayed precision."""
    value = _field(" ".join(value.split()))
    if re.fullmatch(r"\d{9,11}", value):
        return int(value), 1
    for form, precise in (
        ("%Y-%m-%dT%H:%M:%S", 1), ("%Y-%m-%d %H:%M:%S", 1),
        ("%a %b %d %H:%M:%S %Y", 1), ("%b %d %H:%M:%S %Y", 1),
        ("%a %b %d %H:%M %Y", 60), ("%b %d %H:%M %Y", 60),
        ("%b %d %H:%M:%S", 1), ("%b %d %H:%M", 60),
        ("%m/%d-%H:%M", 60),
    ):
        try:
            if "%Y" in form:
                event = datetime.strptime(value, form)
            else:
                year = datetime.now().year
                event = datetime.strptime("{} {}".format(year, value), "%Y " + form)
                if event.timestamp() > time.time() + 300:
                    event = event.replace(year=year - 1)
            return int(event.timestamp()), precise
        except (ValueError, OverflowError, OSError):
            continue
    return None, None


def _job(jid, name, state, submit="", start="", run="", elapsed=None, resources="", cwd="",
         limit=None, finish="", submitted=None):
    job = {"id": jid, "name": name, "state": state}
    start_epoch, precision = _clock(start)
    submit_epoch, submit_precision = _clock(submit if submitted is None else submitted)
    if submit_epoch is not None:
        job["submitted"] = submit_epoch
        if submit_precision > 1:
            job["_submit_upper"] = submit_epoch + submit_precision - 1
    if finish and state in {"completed", "failed"}:
        finish_epoch, finish_precision = _clock(finish)
        if finish_epoch is not None:
            finish_upper = finish_epoch + finish_precision - 1
            if all(t is None or t <= finish_upper for t in (submit_epoch, start_epoch)):
                job["finished"] = finish_upper
                if finish_precision > 1:
                    job["_finish_lower"] = finish_epoch
    if start_epoch is not None and state != "queued":
        job["start_hint"] = str(start_epoch)
        if precision > 1 and state in {"running", "completed", "failed"}:
            job["_start_upper"] = start_epoch + precision - 1
        # A minute-resolution timestamp only proves freshness after that minute.
        job["_fresh_after"] = start_epoch + (60 if precision == 60 else 0)
    if state == "queued":
        start = ""
    attempt = [_field(value) for value in (submit, start, run)]
    if any(attempt):
        job["attempt"] = "|".join(attempt)
    if elapsed is not None:
        job["elapsed"] = elapsed
    elif start_epoch is not None and state == "running":
        job["elapsed"] = max(0, int(time.time()) - start_epoch)
    if resources:
        job["resources"] = resources
    if limit is not None and limit > 0:
        job["limit"] = limit
    if cwd.startswith("/") and "\0" not in cwd:
        job["cwd"] = cwd
    return job


def _lsf_id(jid, array_index, name):
    if not LSF_ID.fullmatch(jid):
        raise ProbeError("bjobs returned an invalid job ID")
    if "[" not in jid:
        suffix = LSF_ARRAY_SUFFIX.search(name)
        index = array_index if re.fullmatch(r"[1-9]\d*", array_index) else ""
        if not index and suffix:
            index = suffix.group(1)
        if index:
            base, marker, cluster = jid.partition("@")
            jid = "{}[{}]{}{}".format(base, index, marker, cluster)
    return jid


def _lsf_command_name(name, command):
    command = _field(command.strip())
    return bool(command and command in (name, LSF_ARRAY_SUFFIX.sub("", name)))


def _lsf_command_like_name(name):
    # A legacy listing may use the submitted command in place of a job name.
    return bool(re.search(
        r"[\x00-\x1f|;&<>`$]|(?:^|\s)(?:\.{0,2}/|--?\w)|"
        r"^(?:env|(?:ba|z|c|tc)?sh|python[\d.]*|mpiexec|mpirun|srun)\s+",
        name,
    ))


def _lsf_jobs(output, wide=False, extended=False):
    jobs = []
    lines = output.split("\n")
    if lines[-1] == "":
        lines.pop()
    for line in lines:
        if not line.strip():
            if extended:
                raise ProbeError("unexpected bjobs extended format")
            continue
        finish = command = ""
        if wide:
            if line.split()[:1] == ["JOBID"]:
                continue
            fields = line.split(maxsplit=6)
            if len(fields) != 7:
                raise ProbeError("unexpected bjobs wide format")
            jid, _, raw, queue, _, _, name_time = fields
            # In the wide listing SUBMIT_TIME starts with a C-locale month.
            match = re.fullmatch(
                r"(.*?)\s+((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
                r"\s+\d{1,2}\s+\d\d:\d\d(?::\d\d)?(?:\s+\d{4})?)",
                name_time,
            )
            if match:
                name, submit = match.groups()
            else:
                name, submit = name_time, ""
            index, start, elapsed, cwd = "", "", None, ""
            resources = "queue=" + queue if _field(queue) else ""
        else:
            fields = line.split("|", 10)
            if extended and len(fields) != 11:
                raise ProbeError("unexpected bjobs extended format")
            if len(fields) == 11:
                command = fields.pop()
                finish = fields.pop()
                if "|" in command:
                    # A default job name may repeat the piped command on both
                    # sides of finish_time, including every embedded delimiter.
                    tail = (fields[8] + "|" + finish + "|" + command).split("|")
                    middle = len(tail) // 2
                    name_candidate = "|".join(tail[:middle]).strip()
                    command_candidate = "|".join(tail[middle + 1:])
                    if len(tail) % 2 and _lsf_command_name(name_candidate, command_candidate):
                        fields[8], finish, command = name_candidate, tail[middle], command_candidate
                finish = re.sub(r"\s+[ELX]$", "", finish.strip())
                if extended and _field(finish) and _clock(finish)[0] is None:
                    raise ProbeError("unexpected bjobs finish time")
            fields = [part.strip() for part in fields]
            if len(fields) == 1:
                fields = line.split(maxsplit=2)
            if len(fields) == 3:  # Older site-specific jobid/stat/name format.
                jid, raw, name = fields
                submit = index = start = cwd = resources = ""
                elapsed = None
            elif len(fields) == 9:
                jid, index, raw, submit, start, runtime, slots, cwd, name = fields
                elapsed = _wall_seconds(runtime)
                resources = "slots=" + slots if re.fullmatch(r"[1-9]\d*", slots) else ""
            else:
                raise ProbeError("unexpected bjobs custom format")
        if not name or not re.fullmatch(r"[A-Z_]+", raw):
            raise ProbeError("unexpected bjobs job record")
        state = STATES["lsf"].get(raw, "unknown")
        jid = _lsf_id(jid, index, name)
        encoded = command.encode("utf-8")
        command_text = _field(command.strip())
        # With no display width requested, a value at LSF's command limit can
        # still be incomplete. Marker or decode-loss cases are also ambiguous.
        complete_command = (command_text and len(encoded) < 4094
                            and not re.search(r"[\x00\r\ufffd]", command)
                            and not re.search(r"^\.{3}|\.{3}$|^…|…$|[<\[]truncated[>\]]$",
                                              command_text, flags=re.IGNORECASE))
        if _lsf_command_name(name, command) or (not complete_command and _lsf_command_like_name(name)):
            name = "Job " + jid
        # LSF's finish display is an estimate except for DONE and EXIT jobs.
        job = _job(jid, name, state, submit, start, elapsed=elapsed, resources=resources,
                   cwd=cwd, finish=finish if raw in {"DONE", "EXIT"} else "")
        if state == "failed":
            job["failureCode"] = raw
        if complete_command:
            job["commandKey"] = hashlib.sha256(encoded).hexdigest()
        jobs.append(job)
    return jobs


def _cycle_dependencies(jobs, config):
    """Read only direct failure/termination dependencies for registered cycle peers."""
    scopes = {}
    for job in jobs:
        spec = config.get("cycles", {}).get(job["id"])
        if (spec and spec["name"] == job["name"] and re.fullmatch(r"[0-9]{1,18}", job["id"])):
            key = (spec["folder"], spec["group"], tuple(spec["stamps"]))
            scopes.setdefault(key, []).append(job)
    targets = {}
    for peers in scopes.values():
        # Never guess between simultaneous writers or branches.
        if len(peers) != 2 or not any(j["state"] == "failed" for j in peers):
            continue
        for job in peers:
            if job["state"] in ("running", "failed", "completed"):
                targets[job["id"]] = job
    if not targets or len(targets) > 64:
        return
    try:
        output = _query(["bjobs", "-a", "-noheader", "-o",
                         "jobid jobindex dependency delimiter='|'"] + sorted(targets))
    except ProbeError:
        return
    found = {}
    for line in output.splitlines():
        fields = [part.strip() for part in line.split("|", 2)]
        if len(fields) != 3 or fields[0] not in targets or fields[0] in found:
            return
        if fields[1] not in ("", "-", "0"):
            return
        found[fields[0]] = fields[2]
    if found.keys() != targets.keys():
        return
    for identifier, condition in found.items():
        match = re.fullmatch(r"(?:ended|exit)\(([0-9]+)\)", condition)
        targets[identifier]["_cycleParent"] = match.group(1) if match else ""


def _lsf():
    try:
        return _lsf_jobs(_query(["bjobs", "-a", "-noheader", "-o", LSF_FORMAT]), extended=True)
    except ProbeError:
        pass
    try:
        return _lsf_jobs(_query(["bjobs", "-a", "-noheader", "-o", LSF_LEGACY_FORMAT]))
    except ProbeError:
        return _lsf_jobs(_query(["bjobs", "-a", "-w"]), wide=True)


def _pbs_state(raw, exit_status):
    if raw in {"C", "F", "X"}:
        if re.fullmatch(r"[+-]?\d{1,12}", exit_status):
            return "completed" if int(exit_status) == 0 else "failed"
        return "unknown"
    return STATES["pbs"].get(raw, "unknown")


def _pbs_jobs(output, username):
    jobs = []
    sections = re.split(r"(?m)^Job Id:[ \t]*", output)
    if len(sections) == 1:
        # Some PBS clients give the -u table when -f and -u are combined.
        for line in output.splitlines():
            words = line.split()
            if (not words or re.fullmatch(r"[\w.-]+:", line.strip())
                    or words[:2] == ["Job", "ID"] or words[0] == "Req'd"
                    or re.fullmatch(r"[-\s]+", line)):
                continue
            if len(words) != 11 or not PBS_ID.fullmatch(words[0]):
                raise ProbeError("unexpected qstat format")
            jid, owner, queue, name, _, nodes, cpus, memory, _, raw, _ = words
            if owner != username:
                continue
            # This view shares the time columns between CPU and wall time.
            jobs.append(_job(jid, name, _pbs_state(raw, ""),
                             resources="queue={},nodes={},cpus={},memory={}".format(
                                 queue, nodes, cpus, memory)))
        return jobs
    if sections[0].strip():
        raise ProbeError("unexpected qstat preamble")
    for block in sections[1:]:
        lines = block.splitlines()
        jid = lines[0].strip() if lines else ""
        if not PBS_ID.fullmatch(jid):
            raise ProbeError("qstat returned an invalid job ID")
        fields = {}
        key = None
        for line in lines[1:]:
            match = re.fullmatch(r"\s+([\w.]+)\s+=\s*(.*)", line)
            if match:
                key, value = match.groups()
                fields[key] = value
            elif key and line[:1].isspace():
                fields[key] += line.strip()
        owner = fields.get("Job_Owner", "").split("@", 1)[0]
        if owner and owner != username:
            continue
        name, raw = fields.get("Job_Name"), fields.get("job_state")
        if not name or not raw:
            raise ProbeError("incomplete qstat job record")
        state = _pbs_state(raw, fields.get("Exit_status", fields.get("exit_status", "")))
        workdir = re.search(r"(?:^|,)PBS_O_WORKDIR=((?:\\.|[^,\\])*)", fields.get("Variable_List", ""))
        cwd = fields.get("init_work_dir", "") or (
            re.sub(r"\\([,\\])", r"\1", workdir.group(1)) if workdir else ""
        )
        resources = ",".join("{}={}".format(key, fields.get("Resource_List." + key))
                             for key in ("nodect", "ncpus", "nodes", "select", "mem")
                             if fields.get("Resource_List." + key))
        jobs.append(_job(jid, name, state, fields.get("ctime", fields.get("qtime", "")),
                         fields.get("stime", ""), fields.get("run_count", ""),
                         _wall_seconds(fields.get("resources_used.walltime", "")),
                         resources, cwd,
                         _wall_seconds(fields.get("Resource_List.walltime", "")),
                         finish=fields.get("obittime", ""), submitted=fields.get("ctime", "")))
        if state == "failed":
            code = fields.get("Exit_status", fields.get("exit_status", ""))
            jobs[-1]["failureCode"] = "PBS exit " + code
    return jobs


def _pbs(username):
    current = _pbs_jobs(_query(["qstat", "-f", "-u", username]), username)
    try:
        # OpenPBS needs -w with -f and -u to preserve the full job attributes.
        history = _pbs_jobs(_query(["qstat", "-x", "-f", "-u", username, "-w"]), username)
    except ProbeError:
        return current
    details = {job["id"]: job for job in history}
    current = [details[job["id"]] if job["id"] in details
               and "attempt" not in job and details[job["id"]]["state"] == job["state"]
               else job for job in current]
    existing = {job["id"] for job in current}
    return current + [job for job in history if job["id"] not in existing
                      and job["state"] in {"completed", "failed"}]


def _slurm_jobs(output, accounting=False):
    jobs = []
    for line in output.splitlines():
        if not line.strip():
            continue
        fields = [part.strip() for part in line.split("|")]
        finish = fields.pop() if accounting and len(fields) == 11 else ""
        if len(fields) != 10:
            raise ProbeError("unexpected {} format".format("sacct" if accounting else "squeue"))
        jid, raw, submit, start, runtime, cpus, nodes, wall, cwd, name = fields
        if accounting and "." in jid:
            continue
        if not SLURM_ID.fullmatch(jid) or not name or not raw:
            raise ProbeError("unexpected Slurm job record")
        state = STATES["slurm"].get(raw.split()[0].rstrip("+"), "unknown")
        resources = ",".join("{}={}".format(key, count)
                             for key, count in (("nodes", nodes), ("cpus", cpus))
                             if re.fullmatch(r"[1-9]\d*", count))
        jobs.append(_job(jid, name, state, submit, start,
                         elapsed=_wall_seconds(runtime), resources=resources, cwd=cwd,
                         limit=_wall_seconds(wall), finish=finish))
        if state == "failed":
            jobs[-1]["failureCode"] = raw.split()[0].rstrip("+")
    return jobs


def _slurm(username):
    current = _slurm_jobs(_query([
        "squeue", "--array", "--noheader", "--states=all", "--user=" + username,
        "--format=%i|%T|%V|%S|%M|%C|%D|%l|%Z|%j",
    ]))
    try:
        recent = _slurm_jobs(_query([
            "sacct", "--allocations", "--noheader", "--parsable2", "--user=" + username,
            "--starttime=" + datetime.fromtimestamp(time.time() - 86400).strftime("%Y-%m-%dT%H:%M:%S"),
            "--format=JobID%100,State%32,Submit,Start,ElapsedRaw,AllocCPUS,NNodes,Timelimit,WorkDir%4096,JobName%4096,End",
        ]), accounting=True)
    except ProbeError:
        return current
    existing = {job["id"] for job in current}
    return current + [job for job in recent if job["id"] not in existing
                      and job["state"] in {"completed", "failed"}]


def _safe_open(path, parent=None, directory=False):
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    if directory:
        flags |= os.O_DIRECTORY
    return os.open(path, flags, dir_fd=parent)


def _open_work_dir(cwd):
    # Open each component relative to the previous fd so path swaps and symlinks
    # cannot redirect the reads after validation.
    elements = cwd.split("/")[1:]
    if not cwd.startswith("/") or ".." in elements or len(elements) > 64:
        raise ValueError("unsafe working directory")
    fd = _safe_open("/", directory=True)
    try:
        for part in elements:
            if part in {"", "."}:
                continue
            child = _safe_open(part, parent=fd, directory=True)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _file_excerpt(parent, name, limit, fresh_after=None, owned=False):
    with os.fdopen(_safe_open(name, parent=parent), "rb") as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or (owned and before.st_uid != os.getuid())
                or (fresh_after is not None and before.st_nlink != 1)):
            return None, None
        if fresh_after is None:
            if before.st_size > limit:
                return None, None
        elif not fresh_after <= before.st_mtime <= time.time() + 2:
            return None, None
        offset = max(0, before.st_size - limit)
        stream.seek(offset)
        data = stream.read(min(limit, before.st_size))
        after = os.fstat(stream.fileno())
        if after.st_size < before.st_size:
            return None, None
        if (after.st_mtime_ns != before.st_mtime_ns
                and (fresh_after is None or after.st_size == before.st_size)):
            return None, None
    if offset:
        data = data.partition(b"\n")[2]  # The first line may start mid-record.
    return data.decode("utf-8", errors="replace"), before.st_mtime


def _namelist(text):
    block = re.search(r"(?is)&time_control\b(.*?)(?:^\s*/|&end\b|\Z)",
                      re.sub(r"!.*", "", text), re.MULTILINE)
    if not block:
        return None, None
    fields = {}
    for key, repeated, value in re.findall(
        r"(?i)\b((?:start_|end_|run_)\w+)\s*=\s*(?:(\d+)\s*\*\s*)?([+-]?\d{1,9})\b",
        block.group(1),
    ):
        if repeated == "0":
            return None, None
        fields[key.lower()] = int(value)

    def date(prefix):
        dates = [fields[prefix + "_" + unit] for unit in ("year", "month", "day")]
        clock = [fields.get(prefix + "_" + unit, 0) for unit in ("hour", "minute", "second")]
        return datetime(*(dates + clock))

    start = date("start")
    pieces = [fields.get("run_" + unit, 0) for unit in ("days", "hours", "minutes", "seconds")]
    if any(piece < 0 for piece in pieces):
        return None, None
    length = sum(part * factor for part, factor in zip(pieces, (86400, 3600, 60, 1)))
    if not length:
        length = int((date("end") - start).total_seconds())
    return start, length


def _wrf(cwd, fresh_after, owned=False):
    directory = _open_work_dir(cwd)
    try:
        if owned and os.fstat(directory).st_uid != os.getuid():
            return {}
        namelist, _ = _file_excerpt(directory, "namelist.input", NAMELIST_LIMIT, owned=owned)
        if not namelist:
            return {}
        start, total = _namelist(namelist)
        if not start or total <= 0:
            return {}
        progress = []
        for name in ("rsl.out.0000", "rsl.error.0000"):
            try:
                tail, stamp = _file_excerpt(directory, name, LOG_TAIL, fresh_after, owned=owned)
            except OSError:
                continue
            if not tail:
                continue
            # Model timestamps are independent of the cluster's local timezone.
            matches = re.findall(
                r"Timing for main:\s*time\s+(\d{4}-\d\d-\d\d_\d\d:\d\d:\d\d)"
                r"\s+on domain\s+0*1\s*:",
                tail,
            )
            for value in reversed(matches):
                try:
                    simulated = datetime.strptime(value, "%Y-%m-%d_%H:%M:%S")
                except ValueError:
                    continue
                done = int((simulated - start).total_seconds())
                if 0 <= done <= total:
                    progress.append((done, stamp))
                    break
        if progress:
            done, stamp = max(progress)
            return {"done": done, "total": total, "stamp": stamp}
        return {}
    finally:
        os.close(directory)


def log_rule_error(rule):
    """Return a safe validation error for local settings and the standalone probe."""
    if not isinstance(rule, dict) or rule.keys() != {"pattern", "file", "marker"}:
        return "must be an object with pattern, file, and marker"
    pattern, name, marker = (rule[key] for key in ("pattern", "file", "marker"))
    if not isinstance(pattern, str) or not re.fullmatch(r"[A-Za-z0-9_.?* -]{1,128}", pattern):
        return "pattern must be a job-name glob with only * and ? wildcards"
    if (not isinstance(name, str) or name in {".", ".."}
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,255}", name)):
        return "file must be a single ASCII filename"
    if not isinstance(marker, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,31}", marker):
        return "marker must be an ASCII label starting with a letter"
    return None


def _log_progress(cwd, name, line_pattern, fresh_after):
    directory = _open_work_dir(cwd)
    try:
        tail, stamp = _file_excerpt(directory, name, LOG_TAIL, fresh_after, owned=True)
    finally:
        os.close(directory)
    if tail and tail.endswith("\n"):
        # File mtime cannot establish the age of a counter on an earlier line.
        latest = tail.splitlines()
        if not latest:
            return {}
        for done, total in reversed(line_pattern.findall(latest[-1])):
            done, total = int(done), int(total)
            if total > 0 and done <= total:
                return {"done": done, "total": total, "stamp": stamp}
    return {}


def _log_name_matches(name, pattern):
    if "*" not in pattern:
        return fnmatchcase(name, pattern)
    prefix, *pieces, suffix = pattern.split("*")
    start, end = len(prefix), len(name) - len(suffix)
    if start > end or not fnmatchcase(name[:start], prefix) or not fnmatchcase(name[end:], suffix):
        return False
    # Find each fixed-width piece in order. Older fnmatch implementations can
    # backtrack across every combination of '*' matches in a long name.
    for piece in filter(None, pieces):
        part = re.compile(re.escape(piece).replace(r"\?", "."), re.DOTALL)
        match = part.search(name, start, end)
        if match is None:
            return False
        start = match.end()
    return True


def _active_paths(jobs, overrides):
    paths = {}
    for job in jobs:
        if job["state"] in {"running", "paused"}:
            cwd = overrides.get(job["id"], job.get("cwd"))
            if isinstance(cwd, str) and cwd.startswith("/") and ".." not in cwd.split("/"):
                paths[job["id"]] = os.path.normpath("/" + cwd.lstrip("/"))
    return paths, Counter(paths.values())


# Resolve built-ins at call time to support isolated fixtures and site overrides in code.
SCHEDULERS = {
    "lsf": lambda username: _lsf(),
    "pbs": lambda username: _pbs(username),
    "slurm": lambda username: _slurm(username),
}
SCHEDULER_CLIENTS = (("slurm", "squeue", "scontrol"), ("lsf", "bjobs", "lsid"),
                     ("pbs", "qstat", "pbsnodes"))


def _detect_scheduler():
    available = [(name, companion) for name, client, companion in SCHEDULER_CLIENTS
                 if shutil.which(client)]
    if not available:
        raise ProbeError("unsupported")
    if len(available) == 1:
        return available[0][0]
    # Some sites put compatibility queue commands for another scheduler on PATH.
    confirmed = [name for name, companion in available if shutil.which(companion)]
    if len(confirmed) == 1:
        return confirmed[0]
    raise ProbeError("ambiguous")


def probe(config):
    """Return scheduler jobs with progress verified against the start."""
    scheduler = config.get("scheduler")
    if scheduler == "auto":
        scheduler = _detect_scheduler()
    username = getpass.getuser()
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", username):
        raise ProbeError("invalid scheduler account name")
    adapter = SCHEDULERS.get(scheduler)
    if adapter is None:
        raise ProbeError("unsupported scheduler")
    log_rule = config.get("logRule")
    if "logRule" in config:
        error = log_rule_error(log_rule)
        if error:
            raise ProbeError("logRule " + error)
        line_pattern = re.compile(
            r"(?<!\w)" + re.escape(log_rule["marker"]) + r"(?:[ \t]*:[ \t]*|[ \t]+)"
            r"([0-9]{1,12})[ \t]*/[ \t]*([0-9]{1,12})[ \t]*\Z"
        )
    jobs = adapter(username)
    if scheduler == "lsf" and "cycles" in config.get("plugins", ("cycles",)):
        _cycle_dependencies(jobs, config)
    config["detected"] = scheduler

    campaign_freshness = {}
    config.pop("_campaign_wrf", None)
    generation_receipts = ("campaigns" in config.get("plugins", ("campaigns",))
                           and any(item.get("receiptLayout") == "generation-v1"
                                   for item in config.get("campaigns", [])))
    wrf_enabled = "plugins" not in config or "wrf" in config["plugins"]
    wrf_paths, wrf_usage = _active_paths(jobs, config.get("wrf", {})) if wrf_enabled else ({}, {})
    log_paths, log_usage = _active_paths(jobs, {}) if log_rule else ({}, {})
    wrf_examined = log_examined = 0
    for job in jobs:
        fresh_after = job.pop("_fresh_after", None)
        if job["state"] != "running" or fresh_after is None:
            continue
        if generation_receipts:
            campaign_freshness[job["id"]] = fresh_after
        # A generic log fills a gap in WRF progress. Explicit progress JSON and
        # cycle receipts still take precedence when applied after this probe.
        wrf_cwd = wrf_paths.get(job["id"])
        if wrf_cwd and wrf_usage[wrf_cwd] == 1 and wrf_examined < MAX_WRF_JOBS:
            wrf_examined += 1
            try:
                progress = _wrf(wrf_cwd, fresh_after)
            except (OSError, ValueError, KeyError, OverflowError):
                progress = {}
            if progress:
                job.update(progress, progressBasis="wrf")
                continue
        log_cwd = log_paths.get(job["id"])
        if (log_cwd and log_usage[log_cwd] == 1 and log_examined < MAX_LOG_JOBS
                and _log_name_matches(job["name"], log_rule["pattern"])):
            log_examined += 1
            try:
                job.update(_log_progress(log_cwd, log_rule["file"], line_pattern, fresh_after))
            except (OSError, ValueError):
                pass
    if generation_receipts:
        config["_campaign_wrf"] = (campaign_freshness, MAX_WRF_JOBS - wrf_examined)
    return jobs
