import json
import unittest
from copy import deepcopy

from collect import snapshot
from identity import identify

HOST = dict(name="lab", target="login", scheduler="lsf",
            projects=[dict(prefix="sim", project="区域模拟"),
                      dict(prefix="sim_x", project="实验 X", purposes={"sim_x_gate":"资料检查"})],
            retryUnits={"sim_x_gate":"gate", "sim_x_check":"gate"})


def pair():
    row = dict(host="lab", id="11", name="sim_x_gate", state="failed", submitted=100,
               finished=159, cwd="/lab/work/model", commandKey="key")
    return [row, dict(row, id="12", name="sim_x_check", state="completed",
                      submitted=160, finished=219)]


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
