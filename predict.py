"""Estimate remaining time from independently timestamped progress observations."""

import json
import math
from statistics import median


FRESH_SECONDS = 30 * 60
STALL_SECONDS = 15 * 60
RATE_WINDOW_SECONDS = 24 * 60 * 60
RUN_RETENTION_SECONDS = 90 * 24 * 60 * 60
MAX_RATE_SAMPLES = 8
MAX_SUCCESS_SAMPLES = 30
TERMINAL_STATES = {"completed", "failed"}


def _number(value):
    if type(value) in (int, float) and math.isfinite(value):
        return value
    return None


def _key(*parts):
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


def _comparison_key(job):
    parts = (job.get("host"), job.get("workload"), job.get("resources"))
    if all(isinstance(part, str) and part.strip() for part in parts):
        return _key(*parts)
    return None


def _reset_progress(run):
    for key in ("samples", "flat_since", "flat_count", "prediction"):
        run.pop(key, None)


def _record_progress(run, stamp, done, total):
    samples = run.get("samples", [])
    if samples:
        last_stamp, last_done, last_total = samples[-1]
        if stamp < last_stamp or (stamp == last_stamp and (done, total) != (last_done, last_total)):
            return "进度记录的时间或数值不一致"
        if stamp == last_stamp:
            return None
        if total != last_total or done < last_done:
            _reset_progress(run)
            samples = []

    if samples and done == last_done and stamp - last_stamp <= FRESH_SECONDS:
        run["flat_count"] += 1
    else:
        run["flat_since"] = stamp
        run["flat_count"] = 1

    samples.append([stamp, done, total])
    run["samples"] = [sample for sample in samples[-MAX_RATE_SAMPLES:]
                      if stamp - sample[0] <= RATE_WINDOW_SECONDS]
    return None


def _estimate_rate(samples, now, done, total):
    if len(samples) < 3:
        return None

    rates = [(end[1] - start[1]) / (end[0] - start[0])
             for start, end in zip(samples, samples[1:])]
    rate = median(rates)
    if rate <= 0:
        return None
    remaining = (total - done) / rate - (now - samples[-1][0])
    if math.isfinite(remaining) and remaining > 0:
        return max(1, round(remaining))
    return None


def _estimate_from_history(job, successful, elapsed):
    key = _comparison_key(job)
    if key is None or elapsed is None:
        return None
    remaining = [duration - elapsed for duration in successful.get(key, [])
                 if duration > elapsed]
    if len(remaining) < 3:
        return None
    job["eta_samples"] = len(remaining)
    job["eta_spread"] = [max(1, round(min(remaining))), max(1, round(max(remaining)))]
    return max(1, round(median(remaining)))


def _record_completion(run, job, successful, elapsed, stamp, now):
    key = _comparison_key(job)
    if key is not None and elapsed is not None and elapsed > 0:
        durations = successful.setdefault(key, [])
        durations.append(elapsed)
        del durations[:-MAX_SUCCESS_SAMPLES]

    prediction = run.get("prediction")
    if prediction is None:
        return
    previous_elapsed = prediction["elapsed"]
    if elapsed is not None and previous_elapsed is not None and elapsed >= previous_elapsed:
        actual_remaining = elapsed - previous_elapsed
    elif stamp is not None and prediction["at"] <= stamp <= now:
        actual_remaining = stamp - prediction["at"]
    else:
        return
    run["prediction_error"] = {
        "seconds": prediction["eta"] - actual_remaining,
        "source": prediction["source"],
    }


def _enrich_job(job, run, successful, now):
    for key in ("progress", "eta", "eta_samples", "eta_spread", "note"):
        job.pop(key, None)

    state = job["state"]
    basis = job.get("progressBasis")
    wrf = basis == "wrf"
    if state == "stalled":
        state = job["state"] = "running"
    attempt = job.get("attempt") or None
    elapsed = _number(job.get("elapsed"))
    if elapsed is not None and elapsed < 0:
        elapsed = None
    previous_state = run.get("state")
    previous_attempt = run.get("attempt")
    previous_elapsed = run.get("elapsed")
    if (((wrf or run.get("basis") == "wrf") and (
            basis != run.get("basis") or attempt != previous_attempt))
            or (attempt is not None and previous_attempt is not None and attempt != previous_attempt)
            or (state in {"running", "queued"} and previous_state in TERMINAL_STATES)
            or (state == "queued" and previous_state in {"running", "paused"})
            or (state == "running" and elapsed is not None and previous_elapsed is not None
                and elapsed < previous_elapsed)):
        run.clear()
        previous_state = None
    if attempt is not None:
        run["attempt"] = attempt
    run["basis"] = basis
    if elapsed is not None:
        run["elapsed"] = elapsed
    if state != "unknown":
        run["state"] = state
    run["seen_at"] = now

    done = _number(job.get("done"))
    total = _number(job.get("total"))
    stamp = _number(job.get("stamp"))
    has_progress = done is not None and total is not None and 0 <= done <= total and total > 0
    if has_progress:
        job["progress"] = done / total

    if state == "completed" and previous_state != "completed" and not wrf:
        _record_completion(run, job, successful, elapsed, stamp, now)
    if state == "paused" or (wrf and state != "running"):
        _reset_progress(run)
    if state != "running":
        return

    note = None
    eta = None
    source = "progress"
    if has_progress and stamp is None:
        note = "进度记录缺少时间"
    elif has_progress and stamp > now:
        note = "进度记录晚于当前时间"
    elif has_progress and now - stamp > FRESH_SECONDS:
        note = "进度记录已过期"
    elif has_progress:
        if wrf and run.get("samples") and stamp - run["samples"][-1][0] > FRESH_SECONDS:
            _reset_progress(run)
        note = _record_progress(run, stamp, done, total)
        if note is None and done < total:
            flat_seconds = stamp - run["flat_since"]
            if run["flat_count"] >= 3 and flat_seconds >= STALL_SECONDS:
                job["state"] = "stalled"
                job["note"] = f"已连续 {flat_seconds // 60:.0f} 分钟观察到进度未变"
                return
            samples = run["samples"]
            if wrf:
                samples = [sample for sample in samples if now - sample[0] <= FRESH_SECONDS]
            eta = _estimate_rate(samples, now, done, total)

    if wrf and (note or not has_progress):
        _reset_progress(run)

    if eta is None and not wrf and (not has_progress or done < total):
        source = "history"
        eta = _estimate_from_history(job, successful, elapsed)
        if eta is not None:
            history_note = f"按 {job['eta_samples']} 次同类成功记录估计"
            note = f"{note}。{history_note}" if note else history_note

    if note:
        job["note"] = note
    if eta is not None:
        job["eta"] = eta
        run["prediction"] = {"at": now, "eta": eta, "elapsed": elapsed, "source": source}


def reset_wrf_samples(history):
    for run in history.get("runs", {}).values():
        if run.get("basis") == "wrf":
            _reset_progress(run)


def enrich(jobs, history, now):
    """Update job forecasts and retain bounded sampling data in the given history.

    ETA and its range are in seconds. A progress stamp is the observation time
    of the counters, so polling an unchanged record cannot confirm stagnation.
    Prediction error is positive when the forecast took longer than the work.
    """
    runs = history.setdefault("runs", {})
    successful = history.setdefault("successful", {})
    for key, run in list(runs.items()):
        if now - run["seen_at"] > RUN_RETENTION_SECONDS:
            del runs[key]

    # Make successes observed in the current poll available to all active jobs.
    for job in sorted(jobs, key=lambda row: row["state"] != "completed"):
        run = runs.setdefault(_key(job["host"], job["id"]), {})
        _enrich_job(job, run, successful, now)
