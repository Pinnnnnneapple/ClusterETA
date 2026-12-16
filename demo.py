"""Offline sample data. No configuration, network, subprocesses or storage."""
import json
import time
from predict import enrich


def demo_snapshot(now=None):
    now = time.time() if now is None else now
    def row(host, key, name, project, purpose, state="running", **fields):
        return dict(host=host, id=key, name=name, project=project, purpose=purpose,
                    state=state, **fields)

    jobs = [
        row("Aurora", "1042", "wrf_d01", "Coastal winds", "WRF forecast"),
        row("Orion", "820_3", "ensemble_3", "River basin", "Ensemble member 3"),
        row("Aurora", "1046", "verify", "Coastal winds", "Validation", "queued"),
        row("Orion", "816", "tiles", "Land cover", "Raster export", "stalled",
            progress=0.42, note="未检测到新进度 · Check the latest log"),
        row("Aurora", "1039", "stage", "Coastal winds", "Prepare inputs", "failed",
            resolvedBy="1040"),
        row("Aurora", "1040", "stage_retry1", "Coastal winds", "Prepare inputs",
            "completed", progress=1, retryOf="1039"),
    ]
    history = {}
    for tick in range(3):
        stamp = now - (2-tick)*600
        for job, done, step in zip(jobs, (78, 46), (4, 2)):
            job.update(done=done-(2-tick)*step, total=100, stamp=stamp,
                       elapsed=int((done-(2-tick)*step)*600/step))
        enrich(jobs[:2], history, stamp)
    return dict(updated=now, jobs=jobs, errors=[], demo=True)


if __name__ == "__main__":
    print(json.dumps(demo_snapshot(), allow_nan=False))
