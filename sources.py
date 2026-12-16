"""Read bounded, user-owned progress files in the same connection as the queue."""
import json
import math
import os
import re
import time
from pathlib import Path


def small(path):
    st = path.lstat()
    if (path.is_symlink() or not path.is_file() or st.st_uid != os.getuid()
            or st.st_size > 1024 * 1024):
        raise ValueError("invalid file")
    with path.open("rb") as f:
        return json.loads(f.read(1024 * 1024)), st.st_mtime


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
