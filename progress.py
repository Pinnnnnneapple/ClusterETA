"""Optional job-side reporting. Copy this file beside your job script."""
import json
import math
import os
import re
import tempfile
import time
from pathlib import Path


def job_id():
    env = os.environ
    if env.get("SLURM_ARRAY_TASK_ID"):
        return env["SLURM_ARRAY_JOB_ID"] + "_" + env["SLURM_ARRAY_TASK_ID"]
    if env.get("LSB_JOBID"):
        idx = env.get("LSB_JOBINDEX", "0")
        return env["LSB_JOBID"] + ("[" + idx + "]" if idx != "0" else "")
    return env.get("SLURM_JOB_ID") or env.get("PBS_JOBID")


def report(done, total, workload="", identifier=None, folder=None):
    """Call from one rank after work is committed, at most once a minute."""
    key = identifier or job_id()
    if not key or not re.fullmatch(r"[0-9][a-zA-Z0-9_.\[\]-]{0,127}", key):
        raise ValueError("missing or invalid scheduler ID")
    if not (0 <= done <= total and total > 0 and math.isfinite(total)):
        raise ValueError("invalid progress")
    root = Path(folder or Path.home() / ".hpc-progress")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = time.time()
    target = root / (key + ".json")
    payload = dict(id=key, done=done, total=total, stamp=now, workload=str(workload)[:100])
    with tempfile.NamedTemporaryFile(mode="w", dir=root, delete=False) as fp:
        try:
            json.dump(payload, fp, allow_nan=False)
            fp.flush()
            os.replace(fp.name, target)
        finally:
            if os.path.exists(fp.name):
                os.unlink(fp.name)


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("done", type=float)
    p.add_argument("total", type=float)
    p.add_argument("--workload", default="")
    p.add_argument("--identifier")
    report(**vars(p.parse_args()))
