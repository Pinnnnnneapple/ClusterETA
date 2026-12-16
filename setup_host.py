"""One-page onboarding bridge. JSON on stdin and stdout, never raw diagnostics."""
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

from collect import (CollectionBusyError, SSHClientMissingError, collection_lock,
                     ssh_background_options, ssh_command)
from settings import SCHEDULERS, ConfigError, data_dir, load_config, valid_target, validate_log_rule

FIELDS = ("pattern", "file", "marker")


def aliases():
    """Read literal OpenSSH aliases only. Never execute Match or Include."""
    names = set()
    try:
        with (Path.home()/".ssh/config").open(encoding="utf-8", errors="replace") as f:
            for line in f.read(256 * 1024).splitlines():
                match = re.match(r"(?i)^\s*host(?:\s*=\s*|\s+)(.+)$", line)
                if match:
                    try:
                        names.update(t for t in shlex.split(match[1], comments=True) if valid_target(t))
                    except ValueError:
                        continue
    except OSError:
        pass
    return sorted(names)[:200]


def usable_target(target):
    return (valid_target(target) and len(target) <= 255 and target.count("@") <= 1
            and not target.endswith("@"))


def identity_path(value):
    if not value:
        return None
    if not value.isprintable() or "%" in value or "${" in value:
        raise ValueError("invalid identity path")
    try:
        path = Path(value).expanduser()
        if (path.is_absolute() and not (os.name == "nt" and path.drive.startswith("\\\\"))
                and path.is_file()):
            return str(path)
    except (OSError, RuntimeError):
        pass
    raise ValueError("invalid identity path")


def launch_fingerprint_terminal(target, identity=None):
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", None)
    if flags is None:
        raise OSError("Windows console unavailable")
    cmd = ssh_command(target, identity, interactive=True)
    return subprocess.Popen(cmd + ["exit"], creationflags=flags, shell=False)


def check_host(host):
    # Only send scheduler choice. Never include project rules or return the queue.
    script = Path(__file__).with_name("probe.py").read_text(encoding="utf-8")
    script += """
try:
    cfg = dict(scheduler=%r, plugins=[])
    probe(cfg)
    outcome = cfg["detected"]
except ProbeError as exc:
    outcome = str(exc) if str(exc) in ("ambiguous", "unsupported") else "queue"
except Exception:
    outcome = "queue"
print("CLUSTERETA_CHECK=" + outcome)
""" % host["scheduler"]
    try:
        cmd = ssh_command(host["target"], host.get("identity"))
        proc = subprocess.run(cmd + ["python3 -B -"], input=script.encode(),
                              capture_output=True, timeout=45, **ssh_background_options())
    except SSHClientMissingError:
        return "missingSSH" if os.name == "nt" else "ssh"
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return "ssh"
    if proc.returncode:
        return "ssh" if proc.returncode == 255 else "queue"
    lines = [x.split(b"=", 1)[1] for x in proc.stdout.splitlines()
             if x.startswith(b"CLUSTERETA_CHECK=")]
    if len(lines) != 1:
        return "queue"
    result = lines[0].decode("ascii", errors="replace")
    if result in ("ambiguous", "unsupported"):
        return result
    return result if result in SCHEDULERS and host["scheduler"] in ("auto", result) else "queue"


def read_current(path):
    if path.is_symlink():
        raise ConfigError("config")
    if not path.exists():
        return None, {"hosts":[]}, {}
    if not path.is_file():
        raise ConfigError("config")
    original = path.read_bytes()
    validated = load_config(path)
    raw = json.loads(original.decode("utf-8-sig"))
    return original, raw, {h["name"]:h for h in validated["hosts"]}


def store(path, original, raw):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
    try:
        temp.write_text(json.dumps(raw, ensure_ascii=False, indent=2, allow_nan=False)+"\n",
                        encoding="utf-8")
        load_config(temp)
        if original is None:
            os.link(temp, path)
        else:
            if path.is_symlink() or path.read_bytes() != original:
                return "busy"
            os.replace(temp, path)
        return "ok"
    finally:
        temp.unlink(missing_ok=True)


def handle(req):
    if not isinstance(req,dict) or not all(isinstance(v,str) for v in req.values()):
        return dict(status="invalid")
    path = data_dir()/"config.json"
    original, raw, hosts = read_current(path)
    if req.get("action") == "list":
        public = []
        for h in hosts.values():
            row = {k:h[k] for k in ("name","target","scheduler")}
            row.update({k:h.get("logRule",{}).get(k,"") for k in FIELDS})
            public.append(row)
        return dict(status="ok",hosts=public,aliases=aliases())
    if req.get("action") != "save":
        return dict(status="invalid")
    existing = req.get("existing","")
    if existing:
        if existing not in hosts:
            return dict(status="config")
        host = hosts[existing].copy()
        record = next(h for h in raw["hosts"] if h["name"] == existing)
    else:
        target = req.get("target","").strip()
        scheduler = req.get("scheduler","auto") or "auto"
        name = req.get("name","").strip() or target.split("@")[-1]
        if (not usable_target(target) or not name.isprintable() or len(name)>128
                or scheduler not in SCHEDULERS | {"auto"}):
            return dict(status="invalid")
        if name in hosts or any(h["target"] == target for h in hosts.values()):
            return dict(status="exists")
        record = host = dict(name=name,target=target,scheduler=scheduler)
        try:
            identity = identity_path(req.get("identity", ""))
        except ValueError:
            return dict(status="identity")
        if identity is not None:
            host["identity"] = identity
        raw["hosts"].append(record)
    rule = {k:req.get(k,"").strip() for k in FIELDS}
    if rule["file"] or rule["marker"] or rule["pattern"]:
        try:
            validate_log_rule(rule)
        except ValueError:
            return dict(status="invalid")
        record["logRule"] = rule
    else:
        record.pop("logRule",None)
    selected = host["scheduler"] if existing else check_host(host)
    if selected not in SCHEDULERS:
        return dict(status=selected)
    record["scheduler"] = selected
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with collection_lock(path.parent/"lock"):
        status = store(path,original,raw)
    return dict(status=status,scheduler=selected)


def request(req):
    try:
        return handle(req)
    except (FileExistsError, CollectionBusyError):
        return dict(status="busy")
    except Exception:
        return dict(status="config")


def main():
    try:
        result = request(json.loads(sys.stdin.buffer.read(65536)))
    except (ValueError, RecursionError):
        result = dict(status="config")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
