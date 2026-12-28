"""Command-line entry point; the demo and cached views never contact a cluster."""
import argparse
import json
import os
from pathlib import Path
from settings import ConfigError
import sys
import tempfile
import time


def create_config(folder, name, target, scheduler):
    from settings import load_config
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / "config.json"
    cfg = dict(hosts=[dict(name=name, target=target, scheduler=scheduler)])
    with tempfile.NamedTemporaryFile(dir=folder, mode="w", encoding="utf-8", delete=False) as f:
        temp = Path(f.name)
        json.dump(cfg, f, indent=2)
    try:
        load_config(temp)
        # A concurrent setup or existing installation must never be overwritten.
        os.link(temp, path)
    finally:
        temp.unlink()


def display(data, now):
    if data.get("demo"):
        print("DEMO | Synthetic jobs · offline")
    stamp = data["updated"]
    age = now - stamp
    print("Snapshot:", time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(stamp)))
    print("HOST / ID            STATE        PROGRESS   ETA         PROJECT / TASK")
    for j in data["jobs"]:
        state = j["state"]
        if state == "failed" and j.get("resolvedBy"):
            state = "resolved"
        elif state == "failed" and j.get("recoveringBy"):
            state = "recovering"
        if not 0 <= age <= 1800 and state not in ("archived", "pending", "review", "ended"):
            state = "stale"
        percent = j.get("progress")
        percent = "{:.0%}".format(percent) if percent is not None else "-"
        remaining = (j.get("eta") or 0) - age
        eta = "-"
        if state == "running" and remaining > 0:
            eta = time.strftime("%m-%d %H:%M", time.localtime(stamp + j["eta"]))
        label = " / ".join(filter(None, [j.get("project"), j.get("purpose") or j["name"]]))
        if j.get("resolvedBy") and not (state == "stale" and j["id"].startswith("bg-") and j["resolvedBy"].startswith("bg-")):
            label += " -> " + j["resolvedBy"]
        if state == "recovering":
            label += " -> " + j["recoveringBy"]
        elif state == "running" and j.get("recoveringFrom"):
            label += " (resumed)"
        key = j["host"] + "/" + j["id"]
        # Never render terminal control characters from scheduler text.
        print("".join(c if c.isprintable() else " " for c in
                      f"{key:<20} {state:<12} {percent:<10} {eta:<11} {label}"))
    if not data["jobs"]:
        print("No visible jobs.")
    if data["errors"]:
        print("Some sources are unavailable. Check the snapshot errors.", file=sys.stderr)


def run(args=None):
    parser = argparse.ArgumentParser(description="ClusterETA · local job status and forecasts")
    commands = parser.add_subparsers(dest="action", required=True)
    init = commands.add_parser("init", help="Create a first host without connecting")
    init.add_argument("--name", required=True)
    init.add_argument("--target", required=True, help="OpenSSH alias or user@host")
    init.add_argument("--scheduler", choices=["lsf","pbs","slurm"], required=True)
    commands.add_parser("check", help="Validate config locally")
    commands.add_parser("plugins", help="List built-in adapters")
    for action, help_text in [("demo","Synthetic snapshot, fully offline"),
                              ("list","Read the last local snapshot"),
                              ("status","Find one job in the last snapshot"),
                              ("refresh","Run a read-only remote collection")]:
        p = commands.add_parser(action, help=help_text)
        p.add_argument("--json", action="store_true", help="Raw snapshot including timestamps")
        if action == "status":
            p.add_argument("id")
            p.add_argument("--host")
    opts = parser.parse_args(args)
    if opts.action == "demo":
        from demo import demo_snapshot
        data = demo_snapshot()
    elif opts.action == "plugins":
        from sources import PLUGINS
        from probe import SCHEDULERS
        print("Schedulers:", ", ".join(SCHEDULERS))
        print("Progress:", ", ".join(PLUGINS))
        return 0
    else:
        from settings import data_dir, load_config
        folder = data_dir()
        if opts.action == "init":
            create_config(folder, opts.name, opts.target, opts.scheduler)
            print("Created config.json. Run check, then refresh.")
            return 0
        if opts.action == "check":
            cfg = load_config(folder / "config.json")
            print("Valid configuration. Hosts:", len(cfg["hosts"]))
            return 0
        if opts.action == "refresh":
            import collect
            data = collect.main()
        else:
            data = json.loads((folder / "snapshot.json").read_text(encoding="utf-8"))
            if opts.action == "status":
                data["jobs"] = [j for j in data["jobs"] if j["id"] == opts.id
                                and (not opts.host or opts.host == j["host"])]
                if not data["jobs"]:
                    print("Job not in snapshot.", file=sys.stderr)
                    return 1
    if opts.json:
        print(json.dumps(data, allow_nan=False))
    else:
        display(data, time.time())
    return 1 if data["errors"] else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    try:
        sys.exit(run())
    except ConfigError as exc:
        sys.exit(str(exc))
    except FileExistsError:
        sys.exit("Configuration exists. No changes made.")
    except FileNotFoundError:
        sys.exit("Missing local file. Use init for first setup, then refresh.")
    except (OSError, RuntimeError, TypeError, ValueError, KeyError) as exc:
        sys.exit("Cannot complete request. Check config, lock and snapshot (" +
                 type(exc).__name__ + ").")
