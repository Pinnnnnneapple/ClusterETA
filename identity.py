"""Display labels are hints. Only verified retry links may retire a failure."""
import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import PurePosixPath

PURPOSES = {
    "pre": "预检", "preflight": "预检", "gate": "前置检查", "join": "数据合并",
    "prepare": "数据准备", "audit": "数据审查", "verify": "结果核验",
    "wrf": "WRF 模拟", "score": "评分", "download": "数据下载",
    "train": "模型训练", "eval": "结果评估", "post": "后处理",
}
RETRY = re.compile(r"(?i)^(.+?)[_.-](?:retry|rerun)[_.-]?[1-9]\d*$")
WINDOW = 24 * 3600
RETENTION = 30 * 86400
SINGLE_JOB_IDS = {
    "slurm": re.compile(r"[0-9]+"),
    "lsf": re.compile(r"[0-9]+(?:@[\w.-]+)?", re.ASCII),
    "pbs": re.compile(r"[0-9]+(?:\.[\w.-]+)?(?:@[\w.-]+)?", re.ASCII),
}
LSF_ARRAY_NAME = re.compile(r"\s*\[[0-9,:%-]+\](?:%[0-9]+)?$")
ARRAY_IDS = {
    "slurm": re.compile(r"([0-9]+)_([0-9]+)()"),
    "lsf": re.compile(r"([0-9]+)\[([0-9]+)\](@[\w.-]+)?", re.ASCII),
    "pbs": re.compile(r"([0-9]+)\[([0-9]+)\]((?:\.[\w.-]+)?(?:@[\w.-]+)?)", re.ASCII),
}


def _prefix_matches(name, prefix):
    return re.match(re.escape(prefix) + r"(?:[_.-]|\Z)", name, re.I) is not None


def _project_rules(name, host):
    matches = [r for r in host.get("projects", []) if r.get("prefix") and
               _prefix_matches(name, r["prefix"])]
    longest = max((len(r["prefix"]) for r in matches), default=0)
    return [r for r in matches if len(r["prefix"]) == longest]


def label(row, host):
    for key in ("notifyProject", "notifyPurpose", "notifyTerminalVerified", "notifyOriginalAttempt"):
        row.pop(key, None)
    name = row["name"]
    if row["id"].startswith("@"):
        row["project"] = row["host"] if "简报" in row.get("note", "") else name
        row["purpose"] = name if row["project"] != name else "实验总进度"
        configured = [campaign["name"] for campaign in host.get("campaigns", [])
                      if row["id"] == "@" + campaign["name"] and name == campaign["name"]]
        if len(configured) == 1:
            row["notifyProject"] = configured[0]
        return
    rules = _project_rules(name, host)
    tokens = re.split(r"[_.-]+", name)
    if rules:
        if len(rules) != 1:
            return
        rule = rules[0]
        row["project"] = rule["project"]
        row["notifyProject"] = rule["project"]
        purposes = rule.get("purposes", {})
        names = (name,)
        if host.get("scheduler") == "lsf" and rule.get("normalizeLsfArrays") is True:
            names += (re.sub(r"\s*\[[0-9,:%-]+\](?:%[1-9][0-9]*)?$", "", name),)
        for candidate in names:
            for key, value in purposes.items():
                if candidate.lower() == key.lower():
                    row["purpose"] = value
                    row["notifyPurpose"] = value
                    return
        if rule.get("defaultPurpose") and rule.get("purposePattern"):
            if re.fullmatch(rule["purposePattern"], name):
                row["purpose"] = rule["defaultPurpose"]
                row["notifyPurpose"] = rule["defaultPurpose"]
                return
    else:
        cwd = PurePosixPath(row.get("cwd") or "/")
        if len(cwd.parts) >= 4 and cwd.name.lower() not in {
                "work", "home", "tmp", "run", "runs", "scripts", "scratch", "output"}:
            row["project"] = cwd.name
        elif len(tokens) > 1 and tokens[0].lower() not in PURPOSES and tokens[0].isalpha():
            row["project"] = tokens[0]
        cycle = host.get("cycles", {}).get(row["id"])
        if cycle and name == cycle["name"]:
            row["notifyProject"] = cycle["group"]
    for t in tokens:
        if t.lower() in PURPOSES:
            row["purpose"] = PURPOSES[t.lower()]
            break


def fingerprint(row, unit):
    fields = [row.get(k) for k in ("host", "id", "name", "submitted", "cwd")]
    if not all(fields) or not re.fullmatch(r"\d+(?:\.[a-zA-Z0-9.-]+)?", row["id"]):
        return None
    fields.extend([row.get("commandKey"), unit, row.get("finished")])
    if not unit and not row.get("commandKey"):
        return None
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def single_job_id(identifier, scheduler):
    pattern = SINGLE_JOB_IDS.get(scheduler)
    return pattern is not None and pattern.fullmatch(identifier) is not None


def job_number(identifier):
    match = re.match(r"[0-9]+", identifier)
    return (match[0].lstrip("0") or "0") if match else None


def _proof_key(link):
    return hashlib.sha256(json.dumps(link, sort_keys=True).encode()).hexdigest()


def _current_proof(saved, now):
    return saved and 0 <= now - saved["seen"] < RETENTION


def invalidate_explicit_retry_cache(host, cache, now):
    """Remove stale explicit links if configuration changed during an outage."""
    configured = {_proof_key(link) for link in host.get("retryLinks", [])}
    proofs = cache.get("explicitResolutions", {})
    retired = set()
    for key, saved in tuple(proofs.items()):
        if key not in configured or not _current_proof(saved, now):
            retired.update((saved["failedId"], saved["retryId"]))
            del proofs[key]
    for row in cache.get("rows", []):
        if row["id"] in retired:
            row.pop("resolvedBy", None)
            row.pop("retryOf", None)


def _explicit_attempt(row, attempt, host, cwd, state, counts):
    if (row["host"] != host["name"] or row["state"] != state or row.get("cwd") != cwd
            or counts[job_number(row["id"])] != 1
            or not single_job_id(row["id"], host["scheduler"])
            or (host["scheduler"] == "lsf" and LSF_ARRAY_NAME.search(row["name"]))
            or any(row.get(field) != attempt[field] for field in ("id", "name", "submitted"))):
        return False
    submitted, finished = row.get("submitted"), row.get("finished")
    return (type(submitted) is int and type(finished) is int
            and 0 < submitted <= finished)


def _explicit_order(old, new, failed, retry, now):
    earliest_finish = old.get("_finish_lower", old["finished"])
    latest_submit = new.get("_submit_upper", new["submitted"])
    for row in (old, new):
        start = row.get("start_hint")
        if start is None:
            continue
        if not isinstance(start, str) or not re.fullmatch(r"[0-9]{1,16}", start):
            return False
        start = int(start)
        upper = row.get("_start_upper", start)
        if start > row["finished"] or upper < row["submitted"]:
            return False
        if row is old:
            earliest_finish = max(earliest_finish, start)
        else:
            latest_submit = min(latest_submit, upper)
    if (not old["finished"] <= now + 60 or not new["finished"] <= now + 60
            or not new["submitted"] <= now):
        return False
    if "finishedExact" in failed and "submittedExact" in retry:
        end, submit = failed["finishedExact"], retry["submittedExact"]
        return (max(old["submitted"], earliest_finish) <= end <= old["finished"]
                and new["submitted"] <= submit <= min(latest_submit, new["finished"], now)
                and end < submit <= end + WINDOW)
    return ("finishedExact" not in failed and "submittedExact" not in retry
            and old["finished"] < new["submitted"] <= latest_submit <= earliest_finish + WINDOW)


def _row_proof(row):
    fields = ("id", "name", "submitted", "_submit_upper", "finished", "_finish_lower", "start_hint", "_start_upper", "commandKey")
    return hashlib.sha256(json.dumps([row.get(field) for field in fields]).encode()).hexdigest()


def _link_explicit_retries(rows, host, cache, now):
    links = host.get("retryLinks", [])
    if not links:
        if "explicitResolutions" in cache:
            cache["explicitResolutions"] = {}
        return {}
    claims = Counter(job_number(link[side]["id"]) for link in links for side in ("failed", "retry"))
    scopes = Counter((link["cwd"], link["unit"]) for link in links)
    counts = Counter(job_number(row["id"]) for row in rows)
    by_id = {row["id"]: row for row in rows}
    previous = cache.get("explicitResolutions", {})
    proofs = {}
    rules = host.get("retryUnits", {})
    units, submissions = defaultdict(set), defaultdict(set)
    for row in rows:
        if row["host"] == host.get("name"):
            match = RETRY.fullmatch(row["name"])
            unit = rules.get(row["name"]) or (rules.get(match[1]) if match else None)
            if unit:
                units[row.get("cwd"), unit].add(row["id"])
            if type(row.get("submitted")) is int:
                submissions[row.get("cwd"), row["name"], row["submitted"]].add(row["id"])
    for link in links:
        failed, retry = link["failed"], link["retry"]
        failed_id, retry_id = failed["id"], retry["id"]
        attempts = {failed_id, retry_id}
        scope = (link["cwd"], link["unit"])
        if (scopes[scope] != 1 or any(claims[job_number(i)] != 1 for i in (failed_id, retry_id))
                or units[scope] - attempts
                or any(submissions[link["cwd"], side["name"], side["submitted"]] - attempts
                       for side in (failed, retry))):
            continue
        old, new = by_id.get(failed_id), by_id.get(retry_id)
        if old is None or not _explicit_attempt(old, failed, host, link["cwd"], "failed", counts):
            continue
        key = _proof_key(link)
        saved = previous.get(key)
        old_proof = _row_proof(old)
        if new is None:
            if (_current_proof(saved, now) and saved["old"] == old_proof
                    and not counts[job_number(retry_id)] and old["finished"] <= now + 60):
                old["resolvedBy"] = retry_id
                proofs[key] = saved
            continue
        if (not _explicit_attempt(new, retry, host, link["cwd"], "completed", counts)
                or not _explicit_order(old, new, failed, retry, now)):
            continue
        old["resolvedBy"] = retry_id
        new["retryOf"] = failed_id
        proofs[key] = {"failedId": failed_id, "retryId": retry_id, "old": old_proof, "seen": now}
    cache["explicitResolutions"] = proofs
    return claims


def identify(rows, host, cache, now):
    """Operate within one scheduler response; preserve raw scheduler states."""
    groups = defaultdict(list)
    ids = Counter(r["id"] for r in rows)
    rules = host.get("retryUnits", {})
    for row in rows:
        label(row, host)
        for key in ("retryOf", "resolvedBy"):
            row.pop(key, None)
        name = row["name"]
        match = RETRY.fullmatch(name)
        base = match[1] if match else name
        unit = rules.get(name) or rules.get(base)
        if fingerprint(row, unit):
            key = (row["host"], row["cwd"], row.get("commandKey"),
                   ("unit", unit) if unit else ("base", base))
            groups[key].append(row)

    explicit = _link_explicit_retries(rows, host, cache, now)
    previous = cache.get("resolutions", {})
    retained = {}
    for key, members in groups.items():
        if any(ids[r["id"]] != 1 or (explicit and job_number(r["id"]) in explicit)
               for r in members):
            continue
        failures = [r for r in members if r["state"] == "failed"]
        if len(failures) != 1:
            continue
        old = failures[0]
        end = old.get("finished")
        if not end or not old["submitted"] <= end <= now + 60:
            continue
        unit = key[-1][1] if key[-1][0] == "unit" else None
        token = fingerprint(old, unit)
        saved = previous.get(token)
        others = [r for r in members if r is not old]
        if (not others and _current_proof(saved, now) and not ids[saved["id"]]
                and job_number(saved["id"]) not in explicit):
            old["resolvedBy"] = saved["id"]
            retained[token] = saved
            continue
        if len(others) != 1:
            continue
        new = others[0]
        if (new["state"] != "completed" or not end < new["submitted"] <= end + WINDOW
                or not new["submitted"] <= now or not new.get("finished")
                or not new["submitted"] <= new["finished"] <= now + 60):
            continue
        if (not unit or not new.get("commandKey")) and (
                not RETRY.fullmatch(new["name"]) or new["name"] == old["name"]):
            continue
        old["resolvedBy"] = new["id"]
        new["retryOf"] = old["id"]
        retained[token] = {"id": new["id"], "seen": now}
    cache["resolutions"] = retained
    for row in rows:
        row.pop("commandKey", None)
        row.pop("cwd", None)
        row.pop("_finish_lower", None)
        row.pop("_submit_upper", None)
        row.pop("_start_upper", None)


def _array_member(row, scheduler):
    pattern = ARRAY_IDS.get(scheduler)
    match = pattern.fullmatch(row["id"]) if pattern else None
    if match:
        base, index, suffix = match.groups()
        if len(index) <= 15:  # Safely representable by all desktop clients.
            return base + (suffix or ""), int(index)
    return None, None


def _group_name(row, scheduler, index):
    name = row["name"]
    if scheduler == "lsf" and index is not None:
        return re.sub(r"\s*\[0*" + str(index) + r"\]\Z", "", name)
    return name


def _child_roles(row, rules, name):
    for rule in rules:
        parent_id = "@" + rule["campaign"] if "campaign" in rule else "@group:" + rule["name"]
        for role, prefixes, exact in (("worker", "members", "jobIds"),
                                      ("controller", "controllers", "controllerIds")):
            if row["id"] in rule.get(exact, []) or any(
                    _prefix_matches(name, prefix) for prefix in rule.get(prefixes, [])):
                yield parent_id, rule["name"], role


def link_groups(rows, host):
    """Link only unique rows within this scheduler response and host."""
    scheduler = host["scheduler"]
    rules = host.get("groups", [])
    ids = Counter(row["id"] for row in rows)
    campaign_ids = {"@" + campaign["name"] for campaign in host.get("campaigns", [])}
    parents, linked, arrays, candidates = {}, defaultdict(list), defaultdict(list), defaultdict(list)
    claimed_arrays = set()
    for row in rows:
        identifier = row["id"]
        if identifier.startswith("@"):
            if identifier in campaign_ids or row.get("role") == "group":
                row["role"] = "group"
                parents[identifier] = row
            continue
        base, index = _array_member(row, scheduler)
        if base is not None:
            arrays[base].append((row, "worker", index))
        if row.get("parentId"):
            linked[row["parentId"]].append(row)
            if base is not None:
                claimed_arrays.add(base)
            continue
        matches = list(_child_roles(row, rules, _group_name(row, scheduler, index)))
        if matches and base is not None:
            claimed_arrays.add(base)
        if len(matches) == 1 and ids[identifier] == 1:
            parent_id, name, role = matches[0]
            candidates[(parent_id, name)].append((row, role, index))

    auto_parents = set()
    for base, members in arrays.items():
        parent_id = "@array:" + base
        if (len(members) > 1 and parent_id not in campaign_ids and not ids[parent_id] and base not in claimed_arrays
                and len({i for _, _, i in members}) == len(members)
                and all(ids[row["id"]] == 1 for row, _, _ in members)):
            first, _, index = members[0]
            candidates[(parent_id, _group_name(first, scheduler, index))].extend(members)
            auto_parents.add(parent_id)

    candidate_ids = Counter(parent_id for parent_id, _ in candidates)
    for (parent_id, name), members in candidates.items():
        parent = parents.get(parent_id)
        children = [(row, index) for row, _, index in members]
        children += [(row, _array_member(row, scheduler)[1]) for row in linked[parent_id]]
        inferred = {row["project"] for row, _ in children if row.get("project")}
        explicit = {r["project"] for row, index in children
                    for r in _project_rules(_group_name(row, scheduler, index), host)}
        if (candidate_ids[parent_id] > 1 or ids[parent_id] > (1 if parent else 0) or len(explicit) > 1
                or (parent_id in auto_parents and len(inferred) > 1)):
            continue
        if parent is None:
            states = {row["state"] for row, _, _ in members}
            state = next((s for s in ("running", "queued", "paused") if s in states), "unknown")
            projects = explicit or inferred
            parent = dict(id=parent_id, host=host["name"], name=name, state=state, role="group",
                          project=next(iter(projects)) if len(projects) == 1 else name, purpose="作业组")
            if parent_id not in auto_parents:
                parent["notifyProject"] = next(iter(explicit)) if explicit else name
            rows.append(parent)
        for row, role, index in members:
            row.update(parentId=parent_id, role=role)
            if index is not None and role == "worker":
                row["unitIndex"] = index
