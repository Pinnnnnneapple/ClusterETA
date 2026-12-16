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


def label(row, host):
    name = row["name"]
    if row["id"].startswith("@"):
        row["project"] = row["host"] if "简报" in row.get("note", "") else name
        row["purpose"] = name if row["project"] != name else "实验总进度"
        return
    matches = [r for r in host.get("projects", []) if r.get("prefix") and
               re.match(re.escape(r["prefix"]) + r"(?:[_.-]|$)", name, re.I)]
    tokens = re.split(r"[_.-]+", name)
    if matches:
        longest = max(len(r["prefix"]) for r in matches)
        rules = [r for r in matches if len(r["prefix"]) == longest]
        if len(rules) != 1:
            return
        rule = rules[0]
        row["project"] = rule["project"]
        purposes = rule.get("purposes", {})
        names = (name,)
        if host.get("scheduler") == "lsf" and rule.get("normalizeLsfArrays") is True:
            names += (re.sub(r"\s*\[[0-9,:%-]+\](?:%[1-9][0-9]*)?$", "", name),)
        for candidate in names:
            for key, value in purposes.items():
                if candidate.lower() == key.lower():
                    row["purpose"] = value
                    return
        if rule.get("defaultPurpose") and rule.get("purposePattern"):
            if re.fullmatch(rule["purposePattern"], name):
                row["purpose"] = rule["defaultPurpose"]
                return
    else:
        cwd = PurePosixPath(row.get("cwd") or "/")
        if len(cwd.parts) >= 4 and cwd.name.lower() not in {
                "work", "home", "tmp", "run", "runs", "scripts", "scratch", "output"}:
            row["project"] = cwd.name
        elif len(tokens) > 1 and tokens[0].lower() not in PURPOSES and tokens[0].isalpha():
            row["project"] = tokens[0]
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

    previous = cache.get("resolutions", {})
    retained = {}
    for key, members in groups.items():
        if any(ids[r["id"]] != 1 for r in members):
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
        if not others and saved and not ids[saved["id"]] and 0 <= now-saved["seen"] < 30*86400:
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
