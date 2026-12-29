"""Exercise alert transitions, private server state, and a fake Bark connection."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import alerts


NOW = 1_800_000_000
URL = "https://api.day.app/MockDeviceKey"


def job(identifier="41", state="running", **fields):
    return {"host": "private-host", "id": identifier, "name": "raw-command-or-name",
            "state": state, "submitted": NOW - 7200, **fields}


def observe(jobs, previous=None, updated=NOW, events=None, **flags):
    return alerts.handle({"op": "observe", "snapshot": {"jobs": jobs, "updated": updated, **flags},
                          "previous": previous, "events": events})


class TransitionTests(unittest.TestCase):
    def setUp(self):
        clock = patch("alerts.time.time", return_value=NOW + 500)
        clock.start()
        self.addCleanup(clock.stop)

    def test_restore_after_transient_running_does_not_replay_rounded_failure(self):
        failed = job(state="failed", locallyHandled=True, finished=NOW + 59, start_hint="1")
        before = observe([failed])
        interim = observe([job(start_hint="1")], before["previous"], updated=NOW + 1)
        after = observe([dict(failed, locallyHandled=False)], interim["previous"], updated=NOW + 2)
        self.assertEqual(after["notices"], [])

    def test_same_submission_requeued_and_failed_again(self):
        first = job(state="failed", locallyHandled=True, finished=NOW - 10, start_hint="1")
        baseline = observe([first])
        for running in (True, False):
            prev = baseline["previous"]
            if running:
                prev = observe([job(start_hint="1")], prev, updated=NOW + 1)["previous"]
            again = job(state="failed", finished=NOW + 2, start_hint="1" if running else "2")
            after = observe([again], prev, updated=NOW + 3)
            self.assertEqual(len(after["notices"]), 1)
            self.assertFalse(observe([again], after["previous"], updated=NOW + 4)["notices"])
        self.assertFalse(observe([dict(first, locallyHandled=False)], baseline["previous"],
                                 updated=NOW + 5)["notices"])

    def test_local_disposition_preserves_transition_and_sibling(self):
        first = observe([job(), job("42")])
        hidden = job(state="failed", locallyHandled=True)
        second = observe([hidden, job("42", state="failed")], first["previous"], updated=NOW + 1)
        self.assertEqual(len(second["notices"]), 1)
        restored = observe([job(state="failed")], second["previous"], updated=NOW + 2)
        self.assertEqual(restored["notices"], [])

    def test_confirmed_retry_after_gap_is_not_scientific_acceptance(self):
        first = observe([job(state="failed")])
        gap = observe([], first["previous"], updated=NOW + 1)
        retry = job(state="failed", resolvedBy="42")
        after = observe([retry], gap["previous"], updated=NOW + 2)
        self.assertEqual(after["notices"][0]["body"], "Retry completed")
        self.assertEqual(observe([retry], after["previous"], updated=NOW + 3)["notices"], [])

    def test_baseline_replay_demo_stale_and_reuse(self):
        baseline = observe([job(state="failed"), job("42")])
        self.assertEqual(baseline["notices"], [])
        changed = [job(state="failed"), job("42", state="completed")]
        self.assertEqual(observe(changed, baseline["previous"])["notices"], [])
        self.assertEqual(observe(changed, baseline["previous"], updated=NOW + 1, demo=True), baseline)
        self.assertEqual(observe(changed, {}, updated=NOW - 4000)["notices"], [])
        self.assertEqual(observe([job("42", state="failed", submitted=NOW)], baseline["previous"],
                                 updated=NOW + 1)["notices"], [])
        first_terminal = observe([job("42", state="completed")], {}, updated=NOW + 1)
        self.assertEqual(first_terminal["notices"], [])

    def test_fresh_completion_after_missing_sample_requires_same_submitted_identity(self):
        source = job("42", cwd="/private/path", note="secret log", project="private-host", purpose="raw name")
        baseline = observe([source])
        stale = observe([dict(source, state="stale")], baseline["previous"], updated=NOW + 1)
        completed = dict(source, state="completed", finished=NOW + 2)
        result = observe([completed], stale["previous"], updated=NOW + 2)
        self.assertEqual(result["notices"], [{"title": "ClusterETA · Job", "body": "Completed", "level": "info"}])
        serialized = json.dumps(result)
        for raw in ("private-host", "/private/path", "raw-command-or-name", "secret log"):
            self.assertNotIn(raw, serialized)
        self.assertEqual(observe([completed], result["previous"], updated=NOW + 3)["notices"], [])
        self.assertEqual(observe([dict(completed, finished=NOW - 1)], baseline["previous"],
                                 updated=NOW + 2)["notices"], [])
        self.assertEqual(observe([dict(completed, submitted=None)], baseline["previous"],
                                 updated=NOW + 2)["notices"], [])
        self.assertEqual(observe([completed, completed], baseline["previous"],
                                 updated=NOW + 2)["notices"], [])
        missing = observe([], result["previous"], updated=NOW + 3)
        replay = observe([source], missing["previous"], updated=NOW + 4)
        self.assertEqual(observe([dict(completed, finished=NOW + 5)], replay["previous"],
                                 updated=NOW + 5)["notices"], [])

    def test_short_gap_in_queue_before_fresh_accounting_completion(self):
        started = job(start_hint=str(NOW - 900))
        baseline = observe([started], updated=NOW - 300)
        missing = observe([], baseline["previous"], updated=NOW - 240)
        terminal = dict(started, state="completed", finished=NOW - 230)
        result = observe([terminal], missing["previous"], updated=NOW - 180)
        self.assertEqual([notice["body"] for notice in result["notices"]], ["Completed"])
        self.assertEqual(observe([terminal], result["previous"], updated=NOW)["notices"], [])
        for modified in (dict(terminal, finished=NOW - 301), dict(terminal, start_hint=None),
                         dict(terminal, finished=NOW + 1), dict(terminal, submitted=NOW - 600)):
            self.assertEqual(observe([modified], missing["previous"], updated=NOW - 180)["notices"], [])
        old = observe([started], updated=NOW - 1200)
        old_gap = observe([], old["previous"], updated=NOW - 1100)
        self.assertEqual(observe([terminal], old_gap["previous"], updated=NOW - 180)["notices"], [])

    def test_same_host_group_merges_events_and_child_success_stays_silent(self):
        parent = job("@array:41", role="group", notifyProject="Configured project")
        first = job("41_1", parentId=parent["id"], role="worker")
        second = job("41_2", parentId=parent["id"], role="worker")
        before = observe([parent, first, second, dict(first, host="other"), dict(second, host="other")])
        after = observe([parent, dict(first, state="failed"), dict(second, state="stalled"),
                         dict(first, state="failed", host="other"), dict(second, state="completed", host="other")],
                        before["previous"], updated=NOW + 1)
        self.assertEqual(after["notices"], [
            {"title": "ClusterETA · Configured project", "body": "Failed · Stalled", "level": "warning"},
            {"title": "ClusterETA · Job group", "body": "Failed", "level": "warning"},
        ])
        shrank = observe([dict(second, state="completed", parentId="", role=None)], after["previous"],
                         updated=NOW + 2)
        self.assertEqual(shrank["notices"], [])
        lone = job("53_1")
        before = observe([lone])
        self.assertEqual(observe([dict(lone, state="completed")], before["previous"],
                                 updated=NOW + 1)["notices"], [])

    def test_group_completion_needs_authoritative_terminal_mark(self):
        campaign = job("@campaign", role="group", attempt="current-run")
        baseline = observe([campaign])
        terminal = dict(campaign, state="completed", progress=1.0)
        without_proof = observe([terminal], baseline["previous"], updated=NOW + 1)
        self.assertEqual(without_proof["notices"], [])
        with_proof = observe([dict(terminal, notifyTerminalVerified=True)], without_proof["previous"],
                             updated=NOW + 2)
        self.assertEqual(with_proof["notices"][0]["body"], "Completed · 100%")
        self.assertEqual(observe([dict(terminal, notifyTerminalVerified=True, attempt="different-run")],
                                 baseline["previous"], updated=NOW + 2)["notices"], [])

    def test_timeout_and_optional_queued_notifications_are_once_per_attempt(self):
        long_queue = job("42", state="queued", submitted=NOW - 3599)
        baseline = observe([job(), long_queue])
        risk = job(elapsed=120, eta=90, limit=200, notifyPurpose="WRF 模拟")
        changed = observe([risk, long_queue], baseline["previous"], updated=NOW + 1,
                          events=["queued", "timeout"])
        self.assertEqual([notice["body"] for notice in changed["notices"]],
                         ["May time out", "Queued for at least one hour"])
        self.assertEqual(changed["notices"][0]["title"], "ClusterETA · WRF 模拟")
        self.assertEqual(observe([risk, long_queue], changed["previous"], updated=NOW + 2)["notices"], [])
        disabled = observe([risk, long_queue], baseline["previous"], updated=NOW + 1)
        self.assertEqual([notice["body"] for notice in disabled["notices"]], ["May time out"])

    def test_healthy_retry_hides_only_original_and_refailure_notifies_once(self):
        for prefix in ("", "bg-"):
            first = job(prefix + "a", attempt="a")
            active = job(prefix + "b", retryOf=first["id"], recoveringFrom=first["id"], attempt="b")
            failed = dict(first, state="failed", recoveringBy=active["id"])
            retry = dict(active, state="failed", finished=NOW + 10, stamp=NOW + 10)
            del retry["recoveringFrom"]
            original = dict(first, state="failed")
            before = observe([first])
            live = observe([failed, active], before["previous"], updated=NOW + 1)
            self.assertFalse(live["notices"])
            self.assertFalse(observe([original, retry])["notices"])
            for prior in (before, live, observe([original])):
                after = observe([original, retry], prior["previous"], updated=NOW + 10)
                self.assertEqual(len(after["notices"]), 1)
                self.assertEqual(after["notices"][0]["level"], "warning")
                self.assertFalse(observe([original, retry], after["previous"], updated=NOW + 12)["notices"])
            stale = dict(retry, finished=NOW - 10, stamp=NOW - 10)
            self.assertFalse(observe([original, stale], observe([original])["previous"], updated=NOW + 10)["notices"])

    def test_delayed_nonzero_exit_after_old_heartbeat(self):
        first = job("bg-old", "failed", attempt="first")
        before = observe([first])
        retry = job("bg-new", "failed", attempt="second", retryOf="bg-old",
                    stamp=NOW - 40, retryFailureAt=NOW + 1)
        after = observe([first, retry], before["previous"], updated=NOW + 2)
        self.assertEqual(len(after["notices"]), 1)
        self.assertFalse(observe([first, retry], after["previous"], updated=NOW + 3)["notices"])

    def test_only_latest_of_two_failures_between_polls(self):
        original = job("1", "failed")
        before = observe([original])
        b = job("2", "failed", retryOf="1", finished=NOW+2, notifyPurpose="First")
        c = job("3", "failed", retryOf="2", finished=NOW+3, notifyPurpose="Second")
        after = observe([c, b, original], before["previous"], updated=NOW+4)
        self.assertEqual(len(after["notices"]), 1)
        self.assertIn("Second", after["notices"][0]["title"])

    def test_incident_transition_uses_local_ids_only_once(self):
        previous = observe([job("@a", attempt="run"), job("@b", attempt="run")])
        event = job("@incident:batch", state="failed", attempt="run", notifyProject="Forecast",
                    incidentMembers=["@a", "@b"], failureCode="EXIT", failedJobs=["81243"])
        result = observe([event], previous["previous"], updated=NOW + 1)
        notice, = result["notices"]
        self.assertEqual(notice["title"], "ClusterETA · Forecast")
        self.assertEqual(notice["body"], "Failed")
        self.assertEqual(notice["localBody"], "Failed · #81243 EXIT")
        self.assertEqual(observe([event], result["previous"], updated=NOW + 2)["notices"], [])
        self.assertEqual(observe([event])["notices"], [])

    def test_one_success_notice_for_retry_chain(self):
        a = job("1", "failed", recoveringBy="3")
        b = job("2", "failed", retryOf="1", recoveringBy="3")
        c = job("3", retryOf="2", recoveringFrom="2")
        before = observe([job("1"), job("2")])
        active = observe([a, b, c], before["previous"], updated=NOW + 1)
        self.assertEqual(active["notices"], [])
        success = [job("3", "completed", retryOf="2"), job("1", "failed", resolvedBy="3"),
                   job("2", "failed", retryOf="1", resolvedBy="3")]
        after = observe(success, active["previous"], updated=NOW + 2)
        self.assertEqual([n["body"] for n in after["notices"]], ["Retry completed"])
        only = observe(success, active["previous"], updated=NOW + 2, events=["completed"])
        self.assertEqual([n["body"] for n in only["notices"]], ["Completed"])

    def test_inferred_background_completion_notifies_once(self):
        failed = job("bg-1", "failed", attempt="original")
        active = job("bg-2", attempt="next")
        baseline = observe([failed, active])
        finished = [dict(active, state="completed", retryOf="bg-1"), dict(failed, resolvedBy="bg-2")]
        result = observe(finished, baseline["previous"], updated=NOW + 1)
        self.assertEqual([n["body"] for n in result["notices"]], ["Retry completed"])
        repeat = observe(finished[::-1], result["previous"], updated=NOW + 2)
        self.assertEqual(repeat["notices"], [])

    def test_resolved_background_retry_links_to_original_attempt(self):
        failed = job("bg-work", "failed", attempt="old-attempt")
        before = observe([failed])
        retry = dict(failed, state="resolved", attempt="new-attempt", resolvedBy="private-verifier")
        self.assertEqual(observe([retry], before["previous"], updated=NOW + 1)["notices"], [])
        retry["notifyOriginalAttempt"] = "old-attempt"
        after = observe([retry], before["previous"], updated=NOW + 1)
        self.assertEqual(after["notices"][0]["body"], "Recovery verified")
        self.assertNotIn("private-verifier", json.dumps(after))
        self.assertEqual(observe([retry], after["previous"], updated=NOW + 2)["notices"], [])


class TransportTests(unittest.TestCase):
    def test_validation_offline_and_strict(self):
        rejected = [
            "http://api.day.app/MockDeviceKey", "https://user@api.day.app/MockDeviceKey",
            "https://api.day.app//MockDeviceKey", "https://api.day.app/../MockDeviceKey",
            "https://api.day.app/MockDeviceKey?body=secret", "https://api.day.app/MockDeviceKey#x",
            "https://api.day.app/MockDeviceKey%0a", "https://api.day.app:0/MockDeviceKey",
            "https://[::1]junk/MockDeviceKey", " https://api.day.app/MockDeviceKey",
            "https://example.test:abc/MockDeviceKey", "https://example.test\\extra/MockDeviceKey",
        ]
        with patch("alerts._send", side_effect=AssertionError("validation used network")):
            for value in rejected:
                self.assertEqual(alerts.handle({"op": "validate", "url": value}), {"ok": False}, value)
            for value in (URL, "https://test.example:5443/MockDeviceKey/", "https://[::1]/MockDeviceKey"):
                self.assertEqual(alerts.handle({"op": "validate", "url": value}), {"ok": True})

    def test_post_uses_fixed_path_and_secret_in_json_only(self):
        class FakeResponse(io.BytesIO):
            status = 200

        with patch("alerts.http.client.HTTPSConnection") as factory:
            connection = factory.return_value
            connection.getresponse.return_value = FakeResponse(b"{\"code\": 200}")
            result = alerts.handle({"op": "test", "url": URL, "zh": True})
            self.assertEqual(result, {"ok": True})
            self.assertEqual(factory.call_args.args, ("api.day.app", 443))
            self.assertTrue(factory.call_args.kwargs["context"].check_hostname)
            method, path, payload, headers = connection.request.call_args.args
            self.assertEqual((method, path, headers["Content-Type"]), ("POST", "/push", "application/json"))
            self.assertEqual(json.loads(payload), {"device_key": "MockDeviceKey", "title": "ClusterETA",
                                                    "body": "推送测试"})
            connection.getresponse.return_value = FakeResponse(b'{"code":200}')
            sent = alerts.handle({"op": "send", "url": URL, "notices": [
                dict(title="Study", body="Failed", localBody="#12345 EXIT")]})
            self.assertTrue(sent["ok"])
            self.assertNotIn(b"12345", connection.request.call_args.args[2])
            for status, body in ((302, b"{}"), (200, b"{\"code\": 400}"), (200, b"x" * 4097)):
                response = FakeResponse(body)
                response.status = status
                connection.getresponse.return_value = response
                connection.request.reset_mock()
                self.assertEqual(alerts.handle({"op": "test", "url": URL}), {"ok": False})
                self.assertEqual(connection.request.call_count, 1)


@unittest.skipUnless(os.name == "posix", "Server cron mode is POSIX")
class ServerTests(unittest.TestCase):
    def write_private(self, path, content):
        path.write_text(json.dumps(content), encoding="utf-8")
        path.chmod(0o600)

    def test_server_collects_locally_locks_and_keeps_key_out_of_state(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            self.write_private(directory / "alerts.json", {"url": URL, "enabled": True})
            self.write_private(directory / "config.json",
                               {"hosts": [{"name": "local cluster", "target": "localhost", "scheduler": "slurm"}]})
            submitted = alerts.time.time() - 7200
            samples = [[job(state=state, submitted=submitted)] for state in ("running", "failed", "failed")]
            with patch("probe.probe", side_effect=samples) as probe:
                with patch("alerts._push", return_value=True) as push:
                    self.assertEqual(alerts._server_once(directory), {"ok": True})
                    push.assert_not_called()
                    self.assertEqual(alerts._server_once(directory), {"ok": True})
                    self.assertEqual(alerts._server_once(directory), {"ok": True})
                    push.assert_called_once()
                self.assertEqual(probe.call_count, 3)
            history = directory / "alerts-state.json"
            self.assertNotIn("MockDeviceKey", history.read_text(encoding="utf-8"))
            self.assertEqual(history.stat().st_mode & 0o777, 0o600)
            (directory / "alerts.json").chmod(0o644)
            with self.assertRaises(ValueError):
                alerts._server_once(directory)
            (directory / "alerts.json").unlink()
            (directory / "alerts.json").symlink_to(history)
            with self.assertRaises(OSError):
                alerts._server_once(directory)


if __name__ == "__main__":
    unittest.main()
