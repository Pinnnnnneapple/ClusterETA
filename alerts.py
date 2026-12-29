"""Shared status notifications and an optional local scheduler sender."""
import hashlib
import http.client
import ipaddress
import json
import os
import re
import ssl
import stat
import sys
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit

EVENTS = ("failed", "stalled", "timeout", "completed", "resolved", "queued")
DEFAULT_EVENTS = frozenset(EVENTS[:-1])
WARNINGS = frozenset(EVENTS[:3])
LIVE_STATES = {"queued", "running", "paused", "stalled", "completed", "failed", "resolved"}
LABELS = {
    "failed": ("失败", "Failed"),
    "stalled": ("停滞", "Stalled"),
    "timeout": ("可能超时", "May time out"),
    "completed": ("已完成", "Completed"),
    "resolved": ("已恢复并通过验收", "Recovery verified"),
    "queued": ("已排队至少一小时", "Queued for at least one hour"),
}
ARRAYS = (re.compile(r"(\d+)_\d+"), re.compile(r"(\d+)\[\d+\]([.@][A-Za-z0-9_.@-]+)?"))
OWNER_MODE = 0o077
MAX_INPUT = 16 * 1024 * 1024
MAX_NOTICES = 8
MAX_SNAPSHOT_AGE = 30 * 60
ACCOUNTING_GRACE = 15 * 60
HISTORY_AGE = 7 * 86400
HISTORY_LIMIT = 12_000
SEND_TIMEOUT = 12
SEND_SLOT = threading.BoundedSemaphore()


def _number(value):
    return type(value) in (int, float) and -1e15 < value < 1e15


def _token(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=True).encode("ascii")).hexdigest()


def _text(value):
    return isinstance(value, str) and 0 < len(value) <= 2048


def _signature(job, updated):
    if job["id"].startswith(("bg-", "@")):
        attempt = job.get("attempt")
        if _text(attempt):
            return _token(attempt)
    else:
        submitted = job.get("submitted")
        if _number(submitted) and 0 < submitted <= updated + 60 and _text(job.get("name")):
            return _token(submitted, job["name"])
    return None


def _array_parent(identifier):
    for pattern in ARRAYS:
        match = pattern.fullmatch(identifier)
        if match:
            return "@array:" + "".join(field or "" for field in match.groups())
    return None


def _events(job, updated, old):
    state = job["state"]
    if state == "failed" and _text(job.get("resolvedBy")):
        state = "resolved"
    if state == "resolved" and not _text(job.get("resolvedBy")):
        state = "unknown"
    events = {state} & {"completed", "failed", "stalled", "resolved"}
    if job.get("role") == "group" and job.get("notifyTerminalVerified") is not True:
        events.discard("completed")
    if state == "completed" and job["id"].startswith("@") and job.get("role") != "group":
        events.discard("completed")
    finished = job.get("finished")
    if old and _number(finished) and finished < old.get("seen", 0):
        events -= {"completed", "failed"}
    limit, elapsed, eta = (job.get(key) for key in ("limit", "elapsed", "eta"))
    if (state == "running" and all(_number(value) for value in (limit, elapsed, eta))
            and limit > 0 and elapsed >= 0 and eta > 0 and elapsed + eta >= limit):
        events.add("timeout")
    submitted = job.get("submitted")
    if state == "queued" and _number(submitted) and 0 < submitted <= updated - 3600:
        events.add("queued")
    return events


def _label(value):
    if isinstance(value, str):
        value = value.strip()
        if 0 < len(value) <= 56 and any(char.isalnum() for char in value) and all(
                char.isalnum() or char in " _.-·（）()+" for char in value):
            return value
    return ""


def _notice(entries, parent, grouped, zh):
    counts = Counter(event for _, events in entries for event in events)
    labels = LABELS
    if any("resolved" in events and job.get("state") == "failed" for job, events in entries):
        labels = dict(LABELS, resolved=("补跑已完成", "Retry completed"))
    summary = " · ".join(labels[event][0 if zh else 1] +
                         (f" ×{counts[event]}" if counts[event] > 1 else "")
                         for event in EVENTS if counts[event])
    def label_of(job):
        return " / ".join(filter(None, (_label(job.get("notifyProject")), _label(job.get("notifyPurpose")))))

    labels = {label_of(job) for job, _ in entries} - {""}
    label = label_of(parent) or (next(iter(labels)) if len(labels) == 1 else "")
    progress = entries[0][0].get("progress")
    if len(entries) == 1 and _number(progress) and 0 <= progress <= 1:
        summary += f" · {progress:.0%}"
    subject = label or (("作业组" if zh else "Job group") if grouped else ("作业" if zh else "Job"))
    notice = {"title": "ClusterETA · " + subject, "body": summary,
              "level": "warning" if WARNINGS & counts.keys() else "info"}
    local = []
    for job, events in entries:
        if "failed" not in events or not job.get("failureCode"):
            continue
        code = job["failureCode"]
        if not isinstance(code, str) or not re.fullmatch(
                r"EXIT|ZOMBI|TIMEOUT|FAILED|OUT_OF_MEMORY|CANCELLED|NODE_FAIL|PREEMPTED|"
                r"BOOT_FAIL|DEADLINE|REVOKED|SPECIAL_EXIT|(?:PBS )?exit [+-]?[0-9]{1,12}", code):
            continue
        ids = job.get("failedJobs", [job["id"]])
        if isinstance(ids, list):
            numbers = ["#" + i for i in ids if isinstance(i, str)
                       and re.fullmatch(r"[0-9]{1,20}(?:_[0-9]+|\[[0-9]+\])?", i)]
            local.append(" ".join(numbers[:4] + [code]))
    if local:
        # Native-only field. The Bark payload uses title and body exclusively.
        notice["localBody"] = " · ".join([summary] + local)[:256]
    return notice


def _retry_notices(jobs, counts, old_rows, updated):
    """Find superseded failures and fresh retries that ended between polls."""
    index = {(j["host"], j["id"]): j for j in jobs if counts[j["host"], j["id"]] == 1}
    superseded, fresh = set(), set()
    for key, job in index.items():
        host, identifier = key
        original = job.get("retryOf")
        if not _text(original) or original == identifier:
            continue
        source = index.get((host, original))
        if not source or source.get("state") != "failed":
            continue
        if (job.get("state") == "running" and job.get("recoveringFrom") == original
                and source.get("recoveringBy") == identifier):
            while source and source.get("state") == "failed" and source.get("recoveringBy") == identifier:
                ancestor = (host, source["id"])
                if ancestor in superseded:
                    break
                superseded.add(ancestor)
                parent = source.get("retryOf")
                source = index.get((host, parent)) if _text(parent) else None
        elif job.get("state") == "failed":
            # Several attempts may have started and failed between polls.
            # Follow the validated chain back to a known attempt, then only
            # announce the latest failure. Never use a name as identity.
            finished = (job.get("retryFailureAt", job.get("stamp"))
                        if identifier.startswith("bg-") else job.get("finished"))
            ancestors = set()
            while source and source.get("state") == "failed" and _number(finished):
                ancestor = (host, source["id"])
                if ancestor in ancestors or ancestor == key:
                    break
                ancestors.add(ancestor)
                previous = old_rows.get(_token(*ancestor))
                if previous and previous.get("signature") == _signature(source, updated):
                    if (previous.get("signature") and previous["seen"] < finished <= updated + 60
                            and updated - previous["seen"] <= MAX_SNAPSHOT_AGE):
                        fresh.add(key)
                        superseded.update(ancestors)
                    break
                parent = source.get("retryOf")
                source = index.get((host, parent)) if _text(parent) else None
    return superseded, fresh


def _observe(request):
    snapshot = request.get("snapshot")
    previous = request.get("previous")
    if not isinstance(previous, dict):
        previous = {}
    result = {"previous": previous, "notices": []}
    if not isinstance(snapshot, dict) or snapshot.get("demo") or snapshot.get("isDemo"):
        return result
    updated, jobs = snapshot.get("updated"), snapshot.get("jobs")
    now = time.time()
    if not _number(updated) or not now - MAX_SNAPSHOT_AGE <= updated <= now + 60 or not isinstance(jobs, list):
        return result
    last = previous.get("updated", 0)
    if _number(last) and updated <= last:
        return result
    old_rows = previous.get("rows")
    if not isinstance(old_rows, dict):
        old_rows = {}
    old_rows = {key: row for key, row in old_rows.items()
                if isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key)
                and isinstance(row, dict) and _number(row.get("seen"))
                and updated - HISTORY_AGE <= row["seen"] <= updated}
    requested = request.get("events")
    active = ({event for event in requested if isinstance(event, str)} if isinstance(requested, list)
              else DEFAULT_EVENTS)
    zh = request.get("zh") is True
    identifiable = [job for job in jobs if isinstance(job, dict)
                    and _text(job.get("host")) and _text(job.get("id"))]
    counts = Counter((job["host"], job["id"]) for job in identifiable)
    superseded, fresh_retries = _retry_notices(identifiable, counts, old_rows, updated)
    parents = {_token(job["host"], job["id"]): job for job in identifiable
               if job.get("role") == "group" and counts[job["host"], job["id"]] == 1}
    rows, batches = {key: dict(row, present=False) for key, row in old_rows.items()}, defaultdict(list)
    for job in identifiable:
        host, identifier, state = job["host"], job["id"], job.get("state")
        if counts[host, identifier] != 1:
            continue
        key = _token(host, identifier)
        old = old_rows.get(key)
        sig = _signature(job, updated)
        # When metrics first collapse into one incident, carry forward the
        # observed attempt. Initial snapshots and past warnings stay silent.
        if identifier.startswith("@incident:") and not old and sig:
            members = job.get("incidentMembers")
            if isinstance(members, list):
                prior = [old_rows.get(_token(host, metric)) for metric in members if _text(metric)]
                matches = [r for r in prior if r and r.get("signature") == sig and r.get("present")]
                if matches:
                    old = next((r for r in matches if "failed" in r.get("events", [])), matches[0])
        original = job.get("notifyOriginalAttempt")
        link = (_token(original) if (state == "resolved" and identifier.startswith("bg-")
                                     and _text(job.get("resolvedBy")) and _text(original)) else None)
        start = job.get("start_hint")
        start = _token(start) if _text(start) else None
        # A requeued scheduler job can retain its ID and submission timestamp.
        # Only fresh terminal evidence or an observed restart opens a new attempt.
        finish = job.get("finished")
        if (old and sig and old.get("signature") == sig and not identifier.startswith(("@", "bg-"))
                and isinstance(old.get("events"), list) and "failed" in old["events"]
                and (state in ("queued", "running") or
                     (state == "failed" and _number(finish) and _number(old.get("finish"))
                      and max(old["finish"], old["seen"]) < finish <= updated + 60
                      and updated - old["seen"] <= ACCOUNTING_GRACE))):
            old = dict(old, events=[], start=start, present=True)
        if (not old or not sig or (old.get("signature") != sig and (not link or old.get("signature") != link))
                or (start and old.get("start") and old["start"] != start)
                or not isinstance(old.get("events"), list)):
            old = None
        if not isinstance(state, str) or state not in LIVE_STATES or not sig:
            if old:
                rows[key] = old
            continue
        parent_id = job.get("parentId")
        if not _text(parent_id) or parent_id == identifier:
            parent_id = None
        parent = (_token(host, parent_id) if parent_id else
                  (old or {}).get("parent") or (_token(host, array) if (array := _array_parent(identifier)) else None))
        if not isinstance(parent, str) or not re.fullmatch(r"[0-9a-f]{64}", parent):
            parent = None
        events = _events(job, updated, old)
        if parent or job.get("role") in ("worker", "controller"):
            events.discard("completed")
        seen = {event for event in old["events"] if event in EVENTS} if old else set()
        rows[key] = {"signature": sig, "seen": updated, "events": sorted(events | seen), "parent": parent,
                     "start": start or (old or {}).get("start"), "present": True}
        if state == "failed" and _number(finish):
            rows[key]["finish"] = finish
            rows[key]["failureStart"] = start
            # A terminal minute is rounded up. A transient active sample
            # followed by the very same terminal record is not a new failure.
            if old and finish == old.get("finish") and start == old.get("failureStart"):
                seen.add("failed")
        elif old and state in ("queued", "running", "paused", "stalled") and _number(old.get("finish")):
            rows[key]["finish"] = old["finish"]
            rows[key]["failureStart"] = old.get("failureStart")
        pending = (events & active) - seen if old else set()
        retry_key = (host, identifier)
        if (retry_key in fresh_retries and "failed" in events and "failed" in active
                and "failed" not in seen):
            pending.add("failed")
        if retry_key in superseded:
            pending.discard("failed")
        # Keep recording transitions even for a locally dismissed attempt so
        # restoring it will not replay the warning. Never mute its siblings.
        if state == "failed" and job.get("locallyHandled") is True:
            pending.clear()
        if pending and old and not old.get("present", True):
            # A scheduler can briefly omit a job before its accounting row appears.
            finished = job.get("finished")
            if retry_key in fresh_retries:
                pending &= {"failed"}
            elif ("failed" in seen and "resolved" in pending and state == "failed"
                    and updated - old["seen"] <= ACCOUNTING_GRACE):
                pending &= {"resolved"}
            elif (start and old.get("start") == start and not seen & {"completed", "failed", "resolved"}
                    and updated - old["seen"] <= ACCOUNTING_GRACE
                    and _number(finished) and old["seen"] < finished <= updated):
                pending &= {"completed", "failed"}
            else:
                pending.clear()
        if pending:
            grouped = bool(parent or job.get("role") == "group")
            batches[(parent or key, grouped)].append((job, pending))
    # Multiple historical failures may resolve through the same successful
    # attempt. Keep one recovery notice and avoid a second completion ping.
    resolutions = set()
    for entries in batches.values():
        for job, pending in entries:
            if "resolved" in pending and job["state"] == "failed":
                target = (job["host"], job["resolvedBy"])
                if target in resolutions:
                    pending.discard("resolved")
                resolutions.add(target)
    notices = []
    for (key, grouped), entries in batches.items():
        for job, pending in entries:
            if (job["host"], job["id"]) in resolutions:
                pending.discard("completed")
        changes = [(job, pending) for job, pending in entries if pending]
        if changes:
            notices.append(_notice(changes, parents.get(key, {}), grouped, zh))
    if len(notices) > MAX_NOTICES:
        overflow = notices[MAX_NOTICES - 1:]
        notices = notices[:MAX_NOTICES - 1] + [{
            "title": "ClusterETA",
            "body": f"另有 {len(overflow)} 项状态更新" if zh else f"{len(overflow)} more status updates",
            "level": "warning" if any(notice["level"] == "warning" for notice in overflow) else "info",
        }]
    if len(rows) > HISTORY_LIMIT:
        rows = dict(sorted(rows.items(), key=lambda item: item[1]["seen"], reverse=True)[:HISTORY_LIMIT])
    return {"previous": {"updated": updated, "rows": rows}, "notices": notices}


def _endpoint(value):
    if not isinstance(value, str) or not re.fullmatch(r"https://[!-~]{1,490}", value):
        return None
    if any(char in value for char in "%\\?#@"):
        return None
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    match = re.fullmatch(r"/([A-Za-z0-9_-]{8,128})/?", parts.path)
    if not host or not match or port == 0:
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if len(host) > 253 or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                                  for part in host.split(".")):
            return None
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc += f":{port}"
    return (host, port or 443, match[1]) if parts.netloc.lower() == netloc else None


def _push(endpoint, notice, context, timeout):
    host, port, key = endpoint
    payload = json.dumps({"device_key": key, "title": notice["title"], "body": notice["body"]},
                         ensure_ascii=False).encode("utf-8")
    connection = http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
    try:
        connection.request("POST", "/push", payload, {"Content-Type": "application/json", "Accept": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            return False
        reply = response.read(4097)
        if len(reply) > 4096:
            return False
        result = json.loads(reply)
        return isinstance(result, dict) and result.get("code") == 200
    finally:
        connection.close()


def _send(endpoint, notices):
    if not isinstance(notices, list) or len(notices) > MAX_NOTICES or any(
            not isinstance(notice, dict) or any(
                not isinstance(notice.get(key), str) or not 0 < len(notice[key]) <= 256
                or not all(char.isprintable() or char == "\n" for char in notice[key])
                for key in ("title", "body")) for notice in notices):
        return False
    if not notices:
        return True
    if not SEND_SLOT.acquire(blocking=False):
        return False
    deadline = time.monotonic() + SEND_TIMEOUT
    outcome = []

    def deliver():
        try:
            context = ssl.create_default_context()
            success = True
            for notice in notices:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    outcome.append(False)
                    return
                try:
                    sent = _push(endpoint, notice, context, min(4, remaining))
                except Exception:
                    sent = False
                success &= sent
            outcome.append(success)
        except (OSError, ValueError):
            outcome.append(False)
        finally:
            SEND_SLOT.release()

    worker = threading.Thread(target=deliver, daemon=True)
    try:
        worker.start()
    except RuntimeError:
        SEND_SLOT.release()
        return False
    worker.join(max(0, deadline - time.monotonic()))
    return bool(outcome and outcome[0])


def handle(request):
    if not isinstance(request, dict):
        return {"ok": False}
    op = request.get("op")
    if op == "observe":
        return _observe(request)
    endpoint = _endpoint(request.get("url"))
    if endpoint is None or op not in ("validate", "test", "send"):
        return {"ok": False}
    if op == "validate":
        return {"ok": True}
    notices = request.get("notices")
    if op == "test":
        zh = request.get("zh") is True
        notices = [{"title": "ClusterETA", "body": "推送测试" if zh else "Test notification"}]
    return {"ok": _send(endpoint, notices)}


def _private_file(directory, name, flags):
    fd = os.open(name, flags | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    evidence = os.fstat(fd)
    if (not stat.S_ISREG(evidence.st_mode) or evidence.st_uid != os.getuid()
            or evidence.st_mode & OWNER_MODE or evidence.st_nlink != 1):
        os.close(fd)
        raise ValueError("unsafe file")
    return fd


def _load(directory, name, limit):
    with os.fdopen(_private_file(directory, name, os.O_RDONLY), "rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("file limit")
    return data


def _save(directory, state):
    temp = ".alerts-" + os.urandom(16).hex()
    fd = _private_file(directory, temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, allow_nan=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, "alerts-state.json", src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(temp, dir_fd=directory)
        except FileNotFoundError:
            pass


class _PrivateCollectorConfig:
    def __init__(self, path, data):
        self.path = path
        self.data = data

    def read_text(self, encoding):
        return self.data.decode(encoding)

    def absolute(self):
        return self.path


def _local_collect(host):
    from probe import probe
    from sources import apply_plugins, background_rows

    config = dict(host)
    try:
        rows = apply_plugins(probe(config), config)
    except Exception:
        rows = None
    try:
        background = background_rows(config)
    except Exception:
        background = None
    return {"scheduler": rows, "background": background}


def _server_once(path):
    from collect import snapshot
    from settings import load_config
    import fcntl

    path = Path(path).absolute()
    directory = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or info.st_mode & OWNER_MODE:
            raise ValueError("unsafe directory")
        lock = _private_file(directory, "alerts.lock", os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            config = json.loads(_load(directory, "alerts.json", 4096))
            if not isinstance(config, dict) or config.get("enabled") is not True:
                return {"ok": True}
            endpoint = _endpoint(config.get("url"))
            if endpoint is None:
                raise ValueError("invalid destination")
            cfg = load_config(_PrivateCollectorConfig(path / "config.json", _load(directory, "config.json", MAX_INPUT)))
            if len(cfg["hosts"]) > 1 or any(host["target"] != "localhost" for host in cfg["hosts"]):
                raise ValueError("server must collect locally")
            try:
                stored = json.loads(_load(directory, "alerts-state.json", MAX_INPUT))
            except FileNotFoundError:
                stored = {}
            if not isinstance(stored, dict) or not isinstance(stored.get("collector", {}), dict):
                raise ValueError("invalid history")
            db = stored.get("collector", {})
            current = snapshot(cfg, db, fetch=_local_collect)
            result = _observe({"snapshot": current, "previous": stored.get("previous"),
                               "events": config.get("events"), "zh": config.get("zh")})
            _save(directory, {"collector": db, "previous": result["previous"]})
            sent = _send(endpoint, result["notices"])
            return {"ok": sent and not current["errors"]}
        finally:
            os.close(lock)
    finally:
        os.close(directory)


def main():
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--server-once":
            result = _server_once(sys.argv[2])
        elif len(sys.argv) == 1:
            raw = sys.stdin.buffer.read(MAX_INPUT + 1)
            result = handle(json.loads(raw)) if len(raw) <= MAX_INPUT else {"ok": False}
        else:
            result = {"ok": False}
    except Exception:
        result = {"ok": False}
    print(json.dumps(result, ensure_ascii=True, allow_nan=False), flush=True)
    return 1 if result.get("ok") is False else 0


if __name__ == "__main__":
    sys.exit(main())
