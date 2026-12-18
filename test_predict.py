import json
import unittest

from predict import FRESH_SECONDS, STALL_SECONDS, enrich


class PredictTest(unittest.TestCase):
    def setUp(self):
        self.start = 10_000
        self.history = {}

    def poll(self, offset, **fields):
        job = {
            "host": "alpha", "id": "123", "name": "model", "state": "running",
        }
        job.update(fields)
        enrich([job], self.history, self.start + offset)
        self.history = json.loads(json.dumps(self.history, allow_nan=False))
        return job

    def test_group_rate_and_completion_error(self):
        for offset, done in [(0, 10), (120, 20), (240, 40)]:
            job = self.poll(offset, id="@group", done=done, total=100,
                            stamp=self.start + offset, elapsed=offset)
            if offset < 240:
                self.assertNotIn("eta", job)
        self.assertEqual(job["progress"], 0.4)
        self.assertEqual(job["eta"], 480)

        job = self.poll(700, id="@group", state="completed", done=100, total=100, elapsed=700)
        self.assertNotIn("eta", job)
        self.assertEqual(job["progress"], 1.0)
        run, = self.history["runs"].values()
        self.assertEqual(run["prediction_error"], {"seconds": 20, "source": "progress"})

    def test_stagnation_requires_independent_fresh_observations(self):
        self.poll(0, done=5, total=20, stamp=self.start)
        duplicate = self.poll(STALL_SECONDS, done=5, total=20, stamp=self.start)
        self.assertEqual(duplicate["state"], "running")
        second = self.poll(STALL_SECONDS + 1, done=5, total=20,
                           stamp=self.start + STALL_SECONDS + 1)
        self.assertEqual(second["state"], "running")
        third_stamp = self.start + STALL_SECONDS + 2
        stalled = self.poll(STALL_SECONDS + 2, done=5, total=20, stamp=third_stamp)
        self.assertEqual(stalled["state"], "stalled")
        self.assertNotIn("eta", stalled)

        stale = self.poll(STALL_SECONDS + 3 + FRESH_SECONDS, done=5, total=20,
                          stamp=third_stamp)
        self.assertEqual(stale["state"], "running")
        self.assertEqual(stale["progress"], 0.25)
        self.assertIn("过期", stale["note"])
        self.assertNotIn("eta", stale)

    def test_frequent_sampling_does_not_hide_stall(self):
        for offset in range(0, STALL_SECONDS + 1, 60):
            job = self.poll(offset, done=2, total=10, stamp=self.start + offset)
        self.assertEqual(job["state"], "stalled")
        recovered = self.poll(STALL_SECONDS + 1, done=3, total=10,
                              stamp=self.start + STALL_SECONDS + 1)
        self.assertEqual(recovered["state"], "running")

    def test_attempt_elapsed_and_counter_resets(self):
        for offset in (0, 100, 200):
            job = self.poll(offset, attempt="a", elapsed=offset, done=1 + offset // 100,
                            total=20, stamp=self.start + offset)
        self.assertIn("eta", job)

        restarted = self.poll(300, attempt="b", elapsed=300, done=4, total=20,
                              stamp=self.start + 300)
        self.assertNotIn("eta", restarted)
        for offset in (400, 500):
            job = self.poll(offset, attempt="b", elapsed=offset, done=1 + offset // 100,
                            total=20, stamp=self.start + offset)
        self.assertIn("eta", job)

        job = self.poll(600, attempt="b", elapsed=5, done=7, total=20, stamp=self.start + 600)
        self.assertNotIn("eta", job)
        for offset in (700, 800):
            job = self.poll(offset, attempt="b", elapsed=offset - 595, done=2 + offset // 100,
                            total=20, stamp=self.start + offset)
        self.assertIn("eta", job)
        self.assertNotIn("eta", self.poll(900, attempt="b", elapsed=305, done=1, total=20,
                                          stamp=self.start + 900))

    def test_workload_history_is_explicit_and_deduplicated(self):
        comparable = {"workload": "sweep-A", "resources": "16 cores"}
        for index, duration in enumerate((900, 1000, 1300)):
            completion = {"state": "completed", "id": f"finished-{index}", "elapsed": duration}
            self.poll(index, **completion, **comparable)
            self.poll(index + 1, **completion, **comparable)
        self.poll(4, state="failed", id="failed-1", elapsed=4000, **comparable)

        job = self.poll(5, elapsed=100, **comparable)
        self.assertEqual(job["eta"], 900)
        self.assertEqual(job["eta_samples"], 3)
        self.assertEqual(job["eta_spread"], [800, 1200])
        self.assertNotIn("eta", self.poll(6, state="queued", elapsed=0, **comparable))
        self.assertNotIn("eta", self.poll(7, elapsed=100))
        self.assertNotIn("eta", self.poll(8, elapsed=100, host="beta", **comparable))
        self.assertNotIn("eta", self.poll(9, elapsed=100, workload="sweep-A", resources="4 cores"))
        self.assertNotIn("eta", self.poll(10, elapsed=900, **comparable))

    def test_eta_history_does_not_prove_retry_health(self):
        from identity import clear_unhealthy_recovery
        common = dict(workload="model", resources="small")
        for index in range(3):
            self.poll(index, id=str(index), state="completed", elapsed=1000, **common)
        for stamp in (None, self.start - FRESH_SECONDS):
            new = self.poll(10, done=1, total=2, stamp=stamp, elapsed=20,
                            retryOf="9", recoveringFrom="9", **common)
            old = dict(id="9", state="failed", recoveringBy=new["id"])
            self.assertEqual(new["etaSource"], "history")
            clear_unhealthy_recovery([old, new])
            self.assertNotIn("recoveringBy", old)
            self.assertNotIn("recoveringFrom", new)
            self.assertNotIn("_unhealthyRetry", new)

    def test_unverified_counters_do_not_create_rate_or_stall(self):
        for offset in (0, STALL_SECONDS, 2 * STALL_SECONDS):
            job = self.poll(offset, done=8, total=20)
            self.assertNotIn("eta", job)
            self.assertEqual(job["state"], "running")
            self.assertIn("缺少时间", job["note"])
        future = self.poll(2000, done=8, total=20, stamp=self.start + 2001)
        self.assertIn("晚于", future["note"])
        invalid = self.poll(2001, done=21, total=20, stamp=self.start + 2001)
        self.assertNotIn("progress", invalid)


if __name__ == "__main__":
    unittest.main()
