import json
import unittest
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from collect import snapshot
from identity import identify
from probe import _lsf_jobs
from settings import ConfigError, load_config

HOST = dict(name="lab", target="login", scheduler="lsf",
            projects=[dict(prefix="sim", project="区域模拟"),
                      dict(prefix="sim_x", project="实验 X", purposes={"sim_x_gate":"资料检查"})],
            retryUnits={"sim_x_gate":"gate", "sim_x_check":"gate"})


def pair():
    row = dict(host="lab", id="11", name="sim_x_gate", state="failed", submitted=100,
               finished=159, cwd="/lab/work/model", commandKey="key")
    return [row, dict(row, id="12", name="sim_x_check", state="completed",
                      submitted=160, finished=219)]


def explicit_pair():
    rows = _lsf_jobs(
        "11|-|EXIT|Dec 15 09:30 2024|Dec 15 09:32 2024|42|8|/lab/work/model|"
        "sim_x_gate|Dec 15 09:36 2024|worker --threads 8\n"
        "12|-|DONE|Dec 15 09:36 2024|Dec 15 09:37 2024|42|1|/lab/work/model|"
        "sim_x_check|Dec 15 09:39 2024|worker --threads 1", extended=True)
    for row in rows:
        row["host"] = HOST["name"]
    minute = rows[1]["submitted"]
    host = dict(HOST, retryLinks=[{
        "unit": "gate-batch-a",
        "cwd": rows[0]["cwd"],
        "failed": dict(id="11", name="sim_x_gate", submitted=rows[0]["submitted"],
                       finishedExact=minute + 16),
        "retry": dict(id="12", name="sim_x_check", submitted=minute,
                      submittedExact=minute + 34),
    }])
    return rows, host, int(datetime(2024, 12, 15, 10).timestamp())


def handoff_pair():
    rows = _lsf_jobs(
        "11|-|EXIT|Dec 15 09:30 2024|Dec 15 09:32 2024|42|8|/lab/work/model|"
        "sim_x_gate|Dec 15 09:36 2024|worker --threads 8\n"
        "12|-|DONE|Dec 15 09:33 2024|Dec 15 09:36 2024|42|1|/lab/work/model|"
        "sim_x_check|Dec 15 09:39 2024|worker --threads 1", extended=True)
    for row in rows:
        row["host"] = HOST["name"]
    start = int(rows[1]["start_hint"])
    rows[1].update(done=4, total=4, stamp=start + 100)
    host = dict(HOST, retryLinks=[dict(
        unit="gate-batch-a", cwd=rows[0]["cwd"], dependency="11",
        failed=dict(id="11", name=rows[0]["name"], submitted=rows[0]["submitted"], finishedExact=start + 12),
        retry=dict(id="12", name=rows[1]["name"], submitted=rows[1]["submitted"], startedExact=start + 12),
    )])
    return rows, host, int(datetime(2024, 12, 15, 10).timestamp())


class IdentityTests(unittest.TestCase):
    def test_renamed(self):
        a, b = pair()
        identify([a,b], HOST, {}, 250)
        self.assertEqual((a["project"],a["purpose"]), ("实验 X","资料检查"))
        self.assertEqual((a["resolvedBy"], b["retryOf"], a["state"]), ("12","11","failed"))
        self.assertNotIn("cwd", a)
        self.assertNotIn("commandKey", b)

    def test_ambiguous(self):
        for change in [dict(submitted=159), dict(submitted=90000), dict(id="11"),
                       dict(state="failed"), dict(state="running"),dict(state="stale"),
                       dict(host="other"), dict(cwd="/another"), dict(commandKey="other"),
                       dict(finished=None), dict(id="12[2]"),dict(name="sim_x_other")]:
            with self.subTest(change=change):
                a,b = pair()
                b.update(change)
                identify([a,b],HOST,{},100000)
                self.assertNotIn("resolvedBy",a)
        a,b = pair()
        identify([a,b,dict(b,id="13")],HOST,{},250)
        self.assertNotIn("resolvedBy",a)

    def test_same_name_and_explicit_suffix(self):
        for name, accept in (("model",False), ("model_retry1",True), ("model2",False)):
            a,b=pair()
            a.update(name="model",workload="forecast")
            b.update(name=name,workload="forecast")
            identify([a,b],HOST,{},250)
            self.assertEqual("resolvedBy" in a, accept)
        a,b=pair()
        b["name"]=a["name"]
        identify([a,b],HOST,{},250)
        self.assertEqual(a["resolvedBy"],"12")

    def test_retention(self):
        cache={}
        identify(pair(), HOST,cache,250)
        row=pair()[0]
        identify([row],HOST,deepcopy(cache),300)
        self.assertEqual(row["resolvedBy"],"12")
        for change in [dict(submitted=90),dict(commandKey="new"),dict(name="sim_x_verify")]:
            row=dict(pair()[0],**change)
            identify([row],HOST,deepcopy(cache),300)
            self.assertNotIn("resolvedBy",row)
        a,b=pair()
        b["state"]="failed"
        identify([a,b],HOST,cache,300)
        self.assertNotIn("resolvedBy",a)

    def test_snapshot(self):
        db={}
        result=snapshot(dict(hosts=[HOST]),db,lambda _:pair())
        self.assertEqual(result["jobs"][0]["resolvedBy"],"12")
        self.assertNotIn("/lab/work",json.dumps(db))
        self.assertNotIn("commandKey",json.dumps(db))
        a,b=pair()
        a["name"]="simulator_verify"
        identify([a], HOST,{},250)
        self.assertEqual(a["project"],"model")
        self.assertEqual(a["purpose"],"结果核验")

    def test_explicit_unit_without_command(self):
        for name, expected in [("sim_x_gate_retry1",True),("sim_x_gate",False)]:
            a,b=pair()
            del a["commandKey"], b["commandKey"]
            a["id"]="11.server"
            b.update(id="12.server",name=name)
            identify([a,b],HOST,{},250)
            self.assertEqual("resolvedBy" in a,expected)

    def test_refresh_and_expiry(self):
        db = {}
        config = dict(hosts=[HOST])
        snapshot(config, db, lambda h: pair())
        def disconnected(_):
            raise RuntimeError("SSH")
        stale = snapshot(config, db, disconnected)
        self.assertEqual(stale["jobs"][0]["state"],"stale")
        self.assertEqual(stale["jobs"][0]["resolvedBy"],"12")
        self.assertTrue(stale["errors"])
        def retry_failed(_):
            a,b = pair()
            b["state"]="failed"
            return [a,b]
        live = snapshot(config, db, retry_failed)
        self.assertFalse(any(j.get("resolvedBy") for j in live["jobs"]))
        cache = {}
        identify(pair(),HOST,cache,250)
        a = pair()[0]
        identify([a],HOST,cache,250+31*86400)
        self.assertNotIn("resolvedBy",a)


    def test_inferred_running_chain_and_again_failed(self):
        a, b = pair()
        b["state"] = "failed"
        c = dict(b, id="13", name="sim_x_gate", submitted=220, state="running", start_hint="224")
        del c["finished"]
        chain = [a, b, c]
        rows = deepcopy(chain)
        identify(rows, HOST, {}, 250)
        self.assertEqual([r.get("recoveringBy") for r in rows], ["13", "13", None])
        self.assertEqual([r.get("retryOf") for r in rows], [None, "11", "12"])
        self.assertEqual(rows[-1]["recoveringFrom"], "12")
        self.assertEqual([r["state"] for r in rows], ["failed", "failed", "running"])
        for state in ("failed", "completed", "queued", "stale", "stalled"):
            with self.subTest(state=state):
                rows = deepcopy(chain)
                rows[-1].update(state=state, finished=249)
                cache = {}
                identify(rows, HOST, cache, 250)
                self.assertFalse(any("recoveringBy" in row for row in rows))
                if state == "completed":
                    self.assertEqual(rows[0]["resolvedBy"], "13")
                    self.assertEqual(rows[-1]["retryOf"], "12")
                    scrolled = deepcopy(chain[:2])
                    identify(scrolled, HOST, cache, 300)
                    self.assertEqual([r["resolvedBy"] for r in scrolled], ["13", "13"])
                elif state == "failed":
                    self.assertEqual(rows[-1]["retryOf"], "12")
                    self.assertNotIn("resolvedBy", rows[0])
                else:
                    self.assertNotIn("retryOf", rows[-1])

    def test_snapshot_suspends_recovery_for_stale_progress_stagnation_and_outage(self):
        def running(stamp):
            a, b = pair()
            b.update(state="running", done=1, total=10, stamp=stamp)
            del b["finished"]
            return [a, b]

        db = {}
        with patch("collect.time.time", return_value=2000):
            self.assertEqual(snapshot(dict(hosts=[HOST]), db, lambda _: running(1999))["jobs"][0]["recoveringBy"], "12")
            aged = snapshot(dict(hosts=[HOST]), db, lambda _: running(500))["jobs"]
            self.assertNotIn("recoveringBy", aged[0])
            self.assertNotIn("retryOf", aged[1])
        with patch("collect.time.time", return_value=2001):
            snapshot(dict(hosts=[HOST]), db, lambda _: running(2000))
            stale = snapshot(dict(hosts=[HOST]), db, lambda _: None)["jobs"]
            self.assertTrue(stale[0]["_staleFailure"])
            self.assertNotIn("recoveringBy", stale[0])
            self.assertNotIn("recoveringFrom", stale[1])
        stall_db = {}
        for stamp in (2500, 3000, 3500):
            with patch("collect.time.time", return_value=stamp + 1):
                rows = snapshot(dict(hosts=[HOST]), stall_db, lambda _: running(stamp))["jobs"]
        self.assertEqual(rows[1]["state"], "stalled")
        self.assertNotIn("recoveringBy", rows[0])
        self.assertNotIn("recoveringFrom", rows[1])


class ExplicitRetryTests(unittest.TestCase):
    def test_attested_same_minute_renamed_retry_with_changed_command(self):
        rows, host, now = explicit_pair()
        self.assertNotEqual(rows[0]["commandKey"], rows[1]["commandKey"])
        self.assertGreater(rows[0]["finished"], rows[1]["submitted"])
        identify(rows, HOST, {}, now)
        self.assertNotIn("resolvedBy", rows[0])

        rows, host, now = explicit_pair()
        cache = {}
        identify(rows, host, cache, now)
        self.assertEqual((rows[0]["state"], rows[0]["resolvedBy"], rows[1]["retryOf"]),
                         ("failed", "12", "11"))
        for private in ("/lab/work/model", "gate-batch-a", "commandKey", "_finish_lower", "_submit_upper"):
            self.assertNotIn(private, json.dumps([rows, cache]))

    def test_active_attested_retry_requires_current_evidence_and_attested_order(self):
        rows, host, now = explicit_pair()
        rows[1]["state"] = "running"
        del rows[1]["finished"], rows[1]["_finish_lower"]
        healthy = deepcopy(rows)
        identify(healthy, host, {}, now)
        self.assertEqual(healthy[0]["recoveringBy"], "12")
        self.assertEqual((healthy[1]["recoveringFrom"], healthy[1]["retryOf"]), ("11", "11"))
        for change in (dict(state="paused"), dict(state="queued"), dict(state="stalled"),
                       dict(start_hint=str(now + 1)), dict(submitted=now + 1)):
            with self.subTest(change=change):
                other = deepcopy(rows)
                other[1].update(change)
                identify(other, host, {}, now)
                self.assertNotIn("recoveringBy", other[0])
                self.assertNotIn("retryOf", other[1])

    def test_attested_attempt_chain(self):
        rows, host, _ = explicit_pair()
        now = rows[1]["finished"] + 70
        rows[1]["state"] = "failed"
        rows.append(dict(rows[1], id="13", name="renamed_again", commandKey="third",
                         submitted=now - 60, state="running"))
        for key in ("finished", "_finish_lower", "_submit_upper", "_start_upper", "start_hint"):
            rows[2].pop(key, None)
        original = host["retryLinks"][0]
        extra = dict(cwd=original["cwd"], unit=original["unit"],
                     failed={k: original["retry"][k] for k in ("id", "name", "submitted")},
                     retry={k: rows[2][k] for k in ("id", "name", "submitted")})
        host["retryLinks"].append(extra)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(dict(hosts=[host])), encoding="utf-8")
            self.assertEqual(load_config(path)["hosts"][0]["retryLinks"], host["retryLinks"])
        active = deepcopy(rows)
        identify(active, host, {}, now)
        self.assertEqual([r.get("recoveringBy") for r in active], ["13", "13", None])
        for removed, middle_stays_resolved in ((0, True), (1, False)):
            with self.subTest(removed=removed), patch("collect.time.time", return_value=now):
                terminal = deepcopy(rows)
                terminal[2].update(state="completed", finished=now)
                db = {}
                live = snapshot(dict(hosts=[host]), db, lambda _: terminal)["jobs"]
                self.assertEqual([row.get("resolvedBy") for row in live], ["13", "13", None])
                modified = dict(host, retryLinks=[host["retryLinks"][1 - removed]])
                stale = snapshot(dict(hosts=[modified]), db, lambda _: None)["jobs"]
                self.assertNotIn("resolvedBy", stale[0])
                self.assertEqual("resolvedBy" in stale[1], middle_stays_resolved)
        rows[2].update(state="failed", finished=now)
        identify(rows, host, {}, now)
        self.assertEqual([r.get("retryOf") for r in rows], [None, "11", "12"])
        self.assertTrue(all("recoveringBy" not in r and "resolvedBy" not in r for r in rows))

    def test_missing_or_conflicting_time_proof_preserves_failure(self):
        def no_exact(link, rows):
            del link["failed"]["finishedExact"], link["retry"]["submittedExact"]

        def exact_overlap(link, rows):
            del rows[0]["_finish_lower"], rows[1]["_submit_upper"]
            rows[0]["finished"] -= 21

        def wrong_exact_minute(link, rows):
            link["retry"]["submittedExact"] += 60

        def exact_out_of_order(link, rows):
            link["failed"]["finishedExact"] += 19

        for mutate in (no_exact, exact_overlap, wrong_exact_minute, exact_out_of_order):
            with self.subTest(mutate=mutate.__name__):
                rows, host, now = explicit_pair()
                mutate(host["retryLinks"][0], rows)
                identify(rows, host, {}, now)
                self.assertNotIn("resolvedBy", rows[0])

    def test_attestation_cannot_contradict_start(self):
        for index in (0, 1):
            rows, host, now = explicit_pair()
            rows[index]["start_hint"] = str(rows[1]["submitted"] + 24)
            rows[index].pop("_start_upper", None)
            identify(rows, host, {}, now)
            self.assertNotIn("resolvedBy", rows[0])

    def test_attempt_must_be_unique_and_match_the_scheduler(self):
        for change in (dict(id="12[2]"), dict(id="12@another"), dict(name="wrong"), dict(submitted=30),
                       dict(cwd="/elsewhere"), dict(state="stale"), dict(state="running"),
                       dict(state="failed"), dict(finished=None), dict(host="other")):
            with self.subTest(change=change):
                rows, host, now = explicit_pair()
                rows[1].update(change)
                identify(rows, host, {}, now)
                self.assertNotIn("resolvedBy", rows[0])
        for competing_id in ("12", "0012", "12[2]", "13"):
            with self.subTest(competing_id=competing_id):
                rows, host, now = explicit_pair()
                rows.append(dict(rows[1], id=competing_id))
                identify(rows, host, {}, now)
                self.assertNotIn("resolvedBy", rows[0])

    def test_retention_requires_same_original_and_configuration(self):
        rows, host, now = explicit_pair()
        cache = {}
        identify(rows, host, cache, now)
        current = explicit_pair()[0][0]
        identify([current], host, deepcopy(cache), now + 1)
        self.assertEqual(current["resolvedBy"], "12")
        for change in (dict(commandKey="changed"), dict(cwd="/elsewhere"), dict(finished=now)):
            with self.subTest(change=change):
                current = dict(explicit_pair()[0][0], **change)
                identify([current], host, deepcopy(cache), now + 1)
                self.assertNotIn("resolvedBy", current)
        current = explicit_pair()[0][0]
        changed_host = deepcopy(host)
        changed_host["retryLinks"][0]["unit"] = "another"
        identify([current], changed_host, deepcopy(cache), now + 1)
        self.assertNotIn("resolvedBy", current)
        current = explicit_pair()[0][0]
        identify([current], host, cache, now + 31 * 86400)
        self.assertNotIn("resolvedBy", current)

    def test_reused_retry_id_invalidates_retained_proof(self):
        rows, host, now = explicit_pair()
        cache = {}
        identify(rows, host, cache, now)
        rows = explicit_pair()[0]
        rows[1].update(name="another-batch", submitted=now - 20)
        identify(rows, host, cache, now)
        self.assertNotIn("resolvedBy", rows[0])
        current = explicit_pair()[0][0]
        identify([current], host, cache, now + 1)
        self.assertNotIn("resolvedBy", current)

    def test_stale_rows_lose_removed_explicit_links(self):
        rows, host, _ = explicit_pair()
        cache = {}
        first = snapshot(dict(hosts=[host]), cache, lambda _: rows)
        self.assertEqual(first["jobs"][0]["resolvedBy"], "12")

        def disconnected(_):
            raise RuntimeError("SSH")

        stale = snapshot(dict(hosts=[host]), cache, disconnected)
        self.assertEqual(stale["jobs"][0]["resolvedBy"], "12")
        removed = snapshot(dict(hosts=[HOST]), cache, disconnected)
        self.assertEqual(removed["jobs"][0]["state"], "stale")
        self.assertNotIn("resolvedBy", removed["jobs"][0])
        self.assertTrue(removed["jobs"][0]["_staleFailure"])
        self.assertNotIn("_staleFailure", removed["jobs"][1])
        self.assertNotIn("retryOf", removed["jobs"][1])

    def test_config_rejects_colliding_work_units_ids_and_invalid_times(self):
        _, host, _ = explicit_pair()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"

            def read(candidate):
                path.write_text(json.dumps(dict(hosts=[candidate])), encoding="utf-8")
                return load_config(path)

            self.assertEqual(read(host)["hosts"][0]["retryLinks"], host["retryLinks"])
            original = host["retryLinks"][0]
            other = deepcopy(original)
            other["failed"]["id"], other["retry"]["id"] = "13", "14"
            with self.assertRaisesRegex(ConfigError, "unit must be unique"):
                read(dict(host, retryLinks=[original, other]))
            other["unit"], other["failed"]["id"] = "gate-batch-b", "011@cluster"
            with self.assertRaisesRegex(ConfigError, "id must be unique"):
                read(dict(host, retryLinks=[original, other]))
            for change, message in (({"id": "12[1]"}, "nonarray"), ({"submitted": True}, "Unix seconds")):
                invalid = deepcopy(host)
                invalid["retryLinks"][0]["retry"].update(change)
                with self.assertRaisesRegex(ConfigError, message):
                    read(invalid)
            invalid = deepcopy(host)
            del invalid["retryLinks"][0]["retry"]["submittedExact"]
            with self.assertRaisesRegex(ConfigError, "matching exact times"):
                read(invalid)


class HandoffRetryTests(unittest.TestCase):
    def test_pre_submitted_handoff_uses_actual_start_and_exact_equality(self):
        rows, host, now = handoff_pair()
        self.assertLess(rows[1]["submitted"], rows[0]["finished"])
        without_link = deepcopy(rows)
        identify(without_link, HOST, {}, now)
        self.assertNotIn("resolvedBy", without_link[0])
        proven = deepcopy(rows)
        identify(proven, host, {}, now)
        self.assertEqual((proven[0]["resolvedBy"], proven[1]["retryOf"]), ("12", "11"))

        link = host["retryLinks"][0]
        del link["failed"]["finishedExact"], link["retry"]["startedExact"]
        overlapping = deepcopy(rows)
        identify(overlapping, host, {}, now)
        self.assertNotIn("resolvedBy", overlapping[0])
        rows[1]["start_hint"] = str(rows[0]["finished"] + 1)
        rows[1]["_start_upper"] = rows[0]["finished"] + 60
        rows[1]["stamp"] = rows[1]["_start_upper"] + 1
        identify(rows, host, {}, now)
        self.assertEqual(rows[0]["resolvedBy"], "12")

    def test_handoff_rejects_mismatched_dependency_and_scheduler_bounds(self):
        for field, value in (("dependency", "011"), ("startedExact", "before"), ("startedExact", "later"),
                             ("finishedExact", "later"), ("start_hint", None), ("_start_upper", 1),
                             ("_cycleParent", ""), ("_cycleParent", "13")):
            with self.subTest(field=field, value=value):
                rows, host, now = handoff_pair()
                link = host["retryLinks"][0]
                start = int(rows[1]["start_hint"])
                if field == "dependency":
                    link[field] = value
                elif field == "startedExact":
                    link["retry"][field] = start - 1 if value == "before" else start + 60
                elif field == "finishedExact":
                    link["failed"][field] = start + 13
                else:
                    rows[1][field] = value
                identify(rows, host, {}, now)
                self.assertNotIn("resolvedBy", rows[0])
                self.assertNotIn("retryOf", rows[1])
                self.assertNotIn("_cycleParent", rows[1])

    def test_handoff_requires_progress_within_the_allocation(self):
        changes = (dict(done=0), dict(done=True), dict(total=0), dict(total=2), dict(stamp=None),
                   dict(stamp=float("nan")), dict(cycleReadInvalid=True), dict(_unhealthyRetry=True),
                   dict(cycleEvidence={"invalid": True}), dict(etaReason="invalid_progress"),
                   dict(etaReason="stale_progress"))
        for state in ("running", "completed"):
            rows, host, now = handoff_pair()
            if state == "running":
                rows[1].update(state=state, done=3)
                rows[1].pop("finished")
                rows[1].pop("_finish_lower")
            live = deepcopy(rows)
            label = "recoveringBy" if state == "running" else "resolvedBy"
            identify(live, host, {}, now)
            self.assertEqual(live[0][label], "12")

            limit = now if state == "running" else rows[1]["finished"]
            invalid_counts = (dict(total=5),) if state == "completed" else ()
            for change in (*changes, *invalid_counts, dict(stamp=host["retryLinks"][0]["retry"]["startedExact"]), dict(stamp=limit + 1)):
                with self.subTest(state=state, change=change):
                    invalid = deepcopy(rows)
                    invalid[1].update(change)
                    identify(invalid, host, {}, now)
                    self.assertNotIn(label, invalid[0])
                    self.assertNotIn("retryOf", invalid[1])

            aged = deepcopy(rows)
            identify(aged, host, {}, rows[1]["stamp"] + 7201)
            self.assertEqual(aged[0].get(label), "12" if state == "completed" else None)

    def test_terminal_handoff_chain_retains_and_invalidates_ancestral_resolution(self):
        rows, host, now = handoff_pair()
        rows[1].update(state="failed", done=None, total=None, stamp=None)
        start = rows[1]["finished"] + 1
        last = dict(host=HOST["name"], id="13", name="another", cwd=rows[0]["cwd"],
                    submitted=rows[1]["submitted"] + 60, start_hint=str(start),
                    finished=start + 75, state="completed", done=4, total=4, stamp=start + 60)
        rows.append(last)
        original = host["retryLinks"][0]
        extra = dict(cwd=original["cwd"], unit=original["unit"], dependency="12",
                     failed={k: rows[1][k] for k in ("id", "name", "submitted")},
                     retry={k: last[k] for k in ("id", "name", "submitted")})
        host["retryLinks"].insert(0, extra)
        config = dict(hosts=[host])
        with patch("collect.time.time", return_value=now):
            cache = {}
            live = snapshot(config, cache, lambda _: deepcopy(rows))["jobs"]
            self.assertEqual([r.get("resolvedBy") for r in live], ["13", "13", None])
            failed = dict(last, state="failed")
            reused = snapshot(config, deepcopy(cache), lambda _: [deepcopy(rows[0]), failed])["jobs"]
            self.assertNotIn("resolvedBy", reused[0])
            retained = snapshot(config, cache, lambda _: [deepcopy(rows[0])])["jobs"]
            self.assertEqual(retained[0]["resolvedBy"], "13")
            shortened = dict(hosts=[dict(host, retryLinks=[original])])
            stale = snapshot(shortened, cache, lambda _: None)["jobs"]
            self.assertEqual(stale[0]["state"], "stale")
            self.assertNotIn("resolvedBy", stale[0])

    def test_handoff_config_accepts_exact_equality_and_requires_the_correct_pair(self):
        _, host, _ = handoff_pair()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"

            def read(candidate):
                path.write_text(json.dumps(dict(hosts=[candidate])), encoding="utf-8")
                return load_config(path)

            self.assertEqual(read(host)["hosts"][0]["retryLinks"], host["retryLinks"])
            original = host["retryLinks"][0]
            for change, message in ((dict(dependency="011"), "must match failed.id"),
                                    (dict(dependency=True), "nonempty text"),
                                    (dict(retry={**original["retry"], "submittedExact": 1}), "scheduler attempt"),
                                    (dict(retry={k: v for k, v in original["retry"].items() if k != "startedExact"}),
                                     "matching exact times")):
                with self.subTest(change=change), self.assertRaisesRegex(ConfigError, message):
                    read(dict(host, retryLinks=[{**original, **change}]))
