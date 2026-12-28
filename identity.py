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
HANDOFF_FRESHNESS = 2 * 3600
LINKED_STATES = frozenset({"running", "failed", "completed"})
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
    configured = {_proof_key(link): [link["failed"]["id"], link["retry"]["id"]]
                  for link in host.get("retryLinks", [])}
    previous = cache.get("explicitLinkIds", configured)
    proofs = cache.get("explicitResolutions", {})
    retired = {tuple(previous[key]) for key in previous.keys() - configured.keys()}
    for key, saved in tuple(proofs.items()):
        if key not in configured or not _current_proof(saved, now):
            retired.add((saved["failedId"], saved["retryId"]))
            del proofs[key]
    index = {row["id"]: row for row in cache.get("rows", [])}
    parents = {new_id: old_id for old_id, new_id in previous.values()}
    ancestors = set()
    for old_id, new_id in retired:
        current = old_id
        while current is not None and current not in ancestors:
            ancestors.add(current)
            current = parents.get(current)
        if new_id in index and index[new_id].get("retryOf") == old_id:
            index[new_id].pop("retryOf")
    for identifier in ancestors & index.keys():
        index[identifier].pop("resolvedBy", None)
    if configured or "explicitLinkIds" in cache:
        cache["explicitLinkIds"] = configured


def _explicit_attempt(row, attempt, host, cwd, states, counts):
    if (row["host"] != host["name"] or row["state"] not in states or row.get("cwd") != cwd
            or counts[job_number(row["id"])] != 1
            or not single_job_id(row["id"], host["scheduler"])
            or (host["scheduler"] == "lsf" and LSF_ARRAY_NAME.search(row["name"]))
            or any(row.get(field) != attempt[field] for field in ("id", "name", "submitted"))):
        return False
    submitted, finished = row.get("submitted"), row.get("finished")
    return (type(submitted) is int and submitted > 0
            and (row["state"] == "running" or (type(finished) is int and submitted <= finished)))


def _explicit_order(old, new, failed, retry, now):
    earliest_finish = old.get("_finish_lower", old["finished"])
    latest_submit = new.get("_submit_upper", new["submitted"])
    new_end = new.get("finished") if new["state"] != "running" else now
    for row, end in ((old, old["finished"]), (new, new_end)):
        start = row.get("start_hint")
        if start is None:
            continue
        if not isinstance(start, str) or not re.fullmatch(r"[0-9]{1,16}", start):
            return False
        start = int(start)
        upper = row.get("_start_upper", start)
        if start > end or upper < row["submitted"]:
            return False
        if row is old:
            earliest_finish = max(earliest_finish, start)
        else:
            latest_submit = min(latest_submit, upper)
    if old["finished"] > now + 60 or new_end > now + 60 or new["submitted"] > now:
        return False
    if "finishedExact" in failed and "submittedExact" in retry:
        end, submit = failed["finishedExact"], retry["submittedExact"]
        return (max(old["submitted"], earliest_finish) <= end <= old["finished"]
                and new["submitted"] <= submit <= min(latest_submit, new_end, now)
                and end < submit <= end + WINDOW)
    return ("finishedExact" not in failed and "submittedExact" not in retry
            and old["finished"] < new["submitted"] <= latest_submit <= earliest_finish + WINDOW)


def _scheduler_start(row, end):
    raw = row.get("start_hint")
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,16}", raw):
        return None
    lower = int(raw)
    upper = row.get("_start_upper", lower)
    if type(upper) is int and 0 < lower <= min(upper, end) and row["submitted"] <= min(upper, end):
        return lower, upper
    return None


def _handoff_progress(row, now, retry):
    """Require progress attributable to this scheduler allocation."""
    if row["state"] == "failed":
        return True  # A failed intermediate may establish ancestry, never recovery.
    end = now if row["state"] == "running" else min(now, row.get("_finish_lower", row["finished"]))
    start = _scheduler_start(row, end)
    done, total, stamp = (row.get(field) for field in ("done", "total", "stamp"))
    cycle = row.get("cycleEvidence", {})
    began = retry.get("startedExact", start[1] if start else None)
    if (not start or type(began) is not int or not start[0] <= began <= start[1]
            or type(done) not in (int, float) or type(total) not in (int, float)
            or not 0 < done <= total <= 1 << 53
            or type(stamp) not in (int, float) or not began < stamp <= end
            or row.get("cycleReadInvalid") or row.get("_unhealthyRetry")
            or (isinstance(cycle, dict) and (cycle.get("invalid") or cycle.get("ambiguousWriter")))
            or row.get("etaReason") in {"invalid_progress", "stale_progress"}):
        return False
    return done == total if row["state"] == "completed" else now - stamp <= HANDOFF_FRESHNESS


def _handoff_order(old, new, failed, retry, now):
    """For a pre-submitted successor, compare failure with scheduler start."""
    finish = old["finished"]
    finish_lower = old.get("_finish_lower", finish)
    new_end = now if new["state"] == "running" else min(now, new["finished"])
    start = _scheduler_start(new, new_end)
    old_start = _scheduler_start(old, finish)
    if (not start or ("start_hint" in old and not old_start)
            or type(finish_lower) is not int or not 0 < finish_lower <= finish <= now + 60
            or (new["state"] != "running" and new["finished"] > now + 60)
            or "submittedExact" in retry):
        return False
    earliest_finish = max(old["submitted"], finish_lower, old_start[0] if old_start else 0)
    earliest_start = max(new["submitted"], start[0])
    latest_start = min(new_end, start[1])
    if "finishedExact" in failed or "startedExact" in retry:
        end, began = failed.get("finishedExact"), retry.get("startedExact")
        return (type(end) is type(began) is int and earliest_finish <= end <= finish
                and earliest_start <= began <= latest_start and end <= began <= end + WINDOW)
    return finish < earliest_start <= latest_start <= earliest_finish + WINDOW


def _row_proof(row):
    fields = ("id", "name", "submitted", "_submit_upper", "finished", "_finish_lower", "start_hint", "_start_upper", "commandKey")
    return hashlib.sha256(json.dumps([row.get(field) for field in fields]).encode()).hexdigest()


def _ordered_retry_links(links):
    previous, following, bindings = {}, {}, {}
    for link in links:
        failed, retry = (link[side] for side in ("failed", "retry"))
        old_id, new_id = (job_number(attempt["id"]) for attempt in (failed, retry))
        if old_id in following or new_id in previous or old_id == new_id:
            return []
        for identifier, attempt in ((old_id, failed), (new_id, retry)):
            binding = (attempt["id"], attempt["name"], attempt["submitted"])
            if identifier in bindings and bindings[identifier] != binding:
                return []
            bindings[identifier] = binding
        previous[new_id] = old_id
        following[old_id] = link, new_id
    roots = following.keys() - previous.keys()
    if len(roots) != 1:
        return []
    identifier = next(iter(roots))
    ordered = []
    for _ in links:
        if identifier not in following:
            return []
        link, identifier = following[identifier]
        ordered.append(link)
    return ordered if identifier not in following else []


def retry_scope_is_path(links):
    """One attested chain per work unit, with the same identity at shared endpoints."""
    return bool(_ordered_retry_links(links))


def apply_retry_links(pairs):
    """Describe validated adjacent attempts and propagate a healthy terminal state."""
    parents = {}
    for old, new in pairs:
        parents[new["id"]] = old
        new["retryOf"] = old["id"]
    for old, new in pairs:
        if new["state"] == "running":
            new["recoveringFrom"] = old["id"]
            field, target = "recoveringBy", new["id"]
        elif new["state"] == "completed" or new.get("resolvedBy"):
            field, target = "resolvedBy", new.get("resolvedBy", new["id"])
        else:
            continue
        while old is not None:
            old[field] = target
            old = parents.get(old["id"])


def _retained_explicit_resolution(saved, old, new, retry_id, downstream, now):
    if not _current_proof(saved, now):
        return None
    if old is not None and saved["old"] != _row_proof(old):
        return None
    if new is not None and (saved.get("newState") != new["state"] or saved.get("new") != _row_proof(new)):
        return None
    target = saved.get("target", retry_id)
    if target != retry_id and (not downstream or downstream["target"] != target):
        return None
    return {**saved, "target": target}


def _link_explicit_retries(rows, host, cache, now):
    links = host.get("retryLinks", [])
    scopes, claims = defaultdict(list), defaultdict(set)
    for link in links:
        scope = (link["cwd"], link["unit"])
        scopes[scope].append(link)
        for side in ("failed", "retry"):
            claims[job_number(link[side]["id"])].add(scope)
    counts = Counter(job_number(row["id"]) for row in rows)
    by_id = {row["id"]: row for row in rows}
    previous = cache.get("explicitResolutions", {})
    proofs, pairs = {}, []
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
    for scope, path in scopes.items():
        attempts = {link[side]["id"] for link in path for side in ("failed", "retry")}
        ordered = _ordered_retry_links(path)
        if (not ordered or units[scope] - attempts
                or any(len(claims[job_number(i)]) != 1 for i in attempts)):
            continue
        resolved = {}
        for link in reversed(ordered):
            failed, retry = link["failed"], link["retry"]
            failed_id, retry_id = failed["id"], retry["id"]
            dependency = "dependency" in link
            if dependency and link["dependency"] != failed_id:
                continue
            if any(submissions[link["cwd"], side["name"], side["submitted"]] - {side["id"]}
                   for side in (failed, retry)):
                continue
            old, new = by_id.get(failed_id), by_id.get(retry_id)
            if ((old is None and counts[job_number(failed_id)])
                    or (old is not None and not _explicit_attempt(old, failed, host, link["cwd"], {"failed"}, counts))
                    or (old is not None and old["finished"] > now + 60)
                    or (new is None and counts[job_number(retry_id)])
                    or (new is not None and not _explicit_attempt(new, retry, host, link["cwd"], LINKED_STATES, counts))
                    or (new is not None and dependency and (new.get("_cycleParent", failed_id) != failed_id
                                                            or not _handoff_progress(new, now, retry)))):
                continue
            key = _proof_key(link)
            downstream = resolved.get(retry_id)
            if old is None or new is None:
                proof = _retained_explicit_resolution(previous.get(key), old, new, retry_id, downstream, now)
            else:
                verify_order = _handoff_order if dependency else _explicit_order
                if not verify_order(old, new, failed, retry, now):
                    continue
                pairs.append((old, new))
                if new["state"] == "completed":
                    downstream = {"target": retry_id, "seen": now}
                if not downstream:
                    continue
                proof = dict(downstream, failedId=failed_id, retryId=retry_id,
                             old=_row_proof(old), new=_row_proof(new), newState=new["state"])
            if proof:
                resolved[failed_id] = proofs[key] = proof
                if old is not None:
                    old["resolvedBy"] = proof["target"]
    if proofs or "explicitResolutions" in cache:
        cache["explicitResolutions"] = proofs
    if links or "explicitLinkIds" in cache:
        cache["explicitLinkIds"] = {_proof_key(link): [link["failed"]["id"], link["retry"]["id"]] for link in links}
    apply_retry_links(pairs)
    return claims


def _inferred_retry(old, new, unit, now):
    if old["state"] != "failed" or new["state"] not in LINKED_STATES:
        return False
    end = old.get("finished")
    earliest_end = old.get("_finish_lower", end)
    latest_submit = new.get("_submit_upper", new["submitted"])
    new_end = now if new["state"] == "running" else new.get("finished")
    if (type(end) is not int or type(new_end) not in (int, float)
            or not 0 < old["submitted"] <= end <= now + 60
            or not end < new["submitted"] <= latest_submit <= earliest_end + WINDOW
            or not new["submitted"] <= min(now, new_end) or new_end > now + 60):
        return False
    start = new.get("start_hint")
    if start is not None:
        if not isinstance(start, str) or not re.fullmatch(r"[0-9]{1,16}", start):
            return False
        start = int(start)
        if start > new_end or new.get("_start_upper", start) < new["submitted"]:
            return False
    return ((unit and new.get("commandKey"))
            or (RETRY.fullmatch(new["name"]) and new["name"] != old["name"]))


def identify(rows, host, cache, now):
    """Operate within one scheduler response; preserve raw scheduler states."""
    groups = defaultdict(list)
    counts = Counter(job_number(row["id"]) for row in rows)
    rules = host.get("retryUnits", {})
    for row in rows:
        label(row, host)
        for key in ("retryOf", "resolvedBy", "recoveringBy", "recoveringFrom"):
            row.pop(key, None)
        name = row["name"]
        match = RETRY.fullmatch(name)
        base = match[1] if match else name
        unit = rules.get(name) or rules.get(base)
        if (type(row.get("submitted")) is int and fingerprint(row, unit)
                and row["host"] == host["name"]
                and not (host["scheduler"] == "lsf" and LSF_ARRAY_NAME.search(name))):
            key = (row["host"], row["cwd"], row.get("commandKey"),
                   ("unit", unit) if unit else ("base", base))
            groups[key].append(row)

    explicit = _link_explicit_retries(rows, host, cache, now)
    previous = cache.get("resolutions", {})
    retained = {}
    for key, members in groups.items():
        if any(counts[job_number(r["id"])] != 1 or job_number(r["id"]) in explicit for r in members):
            continue
        unit = key[-1][1] if key[-1][0] == "unit" else None
        members.sort(key=lambda r: r["submitted"])
        pairs = list(zip(members, members[1:]))
        if not all(_inferred_retry(old, new, unit, now) for old, new in pairs):
            continue
        final = members[-1]
        token = fingerprint(final, unit)
        saved = previous.get(token)
        if (final["state"] == "failed" and _current_proof(saved, now)
                and not counts[job_number(saved["id"])] and job_number(saved["id"]) not in explicit):
            final["resolvedBy"] = saved["id"]
            retained[token] = saved
        apply_retry_links(pairs)
        for old, _ in pairs:
            if old.get("resolvedBy"):
                retained[fingerprint(old, unit)] = {"id": old["resolvedBy"],
                                                      "seen": saved["seen"] if final.get("resolvedBy") else now}
    cache["resolutions"] = retained
    for row in rows:
        row.pop("commandKey", None)
        row.pop("cwd", None)
        row.pop("_finish_lower", None)
        row.pop("_submit_upper", None)
        row.pop("_start_upper", None)
        row.pop("_cycleParent", None)


def clear_unhealthy_recovery(rows):
    """A current scheduler RUNNING state can be downgraded by progress checks."""
    unhealthy = {row["id"] for row in rows if row.pop("_unhealthyRetry", False)}
    healthy = {row["id"] for row in rows if row["state"] == "running" and row["id"] not in unhealthy
               and row.get("etaReason") not in {"stale_progress", "invalid_progress"}}
    failed = {row["id"] for row in rows if row["state"] == "failed"}
    for row in rows:
        if row.get("recoveringBy") not in healthy or row["id"] not in failed:
            row.pop("recoveringBy", None)
        if "recoveringFrom" in row and (row["id"] not in healthy or row["recoveringFrom"] not in failed):
            row.pop("recoveringFrom")
            row.pop("retryOf", None)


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

    expected_ids = {"@group:" + rule["name"]: set(rule.get("jobIds", [])) | set(rule.get("controllerIds", []))
                    for rule in rules if "name" in rule}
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
            # This describes observed members only. Accounting can omit older
            # children, so never declare the workload accepted or notify twice.
            states = {row["state"] for row, _ in children}
            missing = expected_ids.get(parent_id, set()) - {row["id"] for row, _ in children}
            fallback = "ended" if not missing and states <= {"completed", "failed", "resolved"} else "unknown"
            state = next((s for s in ("running", "queued", "paused", "stalled") if s in states), fallback)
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
