"""Synthetic scheduler and WRF probe fixtures. No SSH or real scheduler calls."""

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import probe


class SchedulerTests(unittest.TestCase):
    def test_same_minute_running_retry_start_bounds(self):
        from identity import identify
        rows = probe._lsf_jobs(
            "11|-|EXIT|Dec 15 09:30 2024|Dec 15 09:32 2024|42|8|/lab/work|sim|Dec 15 09:36 2024|model 1\n"
            "12|-|RUN|Dec 15 09:36 2024|Dec 15 09:36 2024|42|1|/lab/work|sim2|-|model 2", extended=True)
        old, new = rows
        for row in rows:
            row["host"] = "lab"
        minute = new["submitted"]
        link = dict(unit="example", cwd="/lab/work",
                    failed=dict(id="11", name="sim", submitted=old["submitted"], finishedExact=minute + 16),
                    retry=dict(id="12", name="sim2", submitted=minute, submittedExact=minute + 34))
        identify(rows, dict(name="lab", scheduler="lsf", retryLinks=[link]), {}, minute + 45)
        self.assertEqual(old["recoveringBy"], "12")
        self.assertEqual(new["recoveringFrom"], "11")
        self.assertNotIn("_start_upper", new)

    def test_lsf_arrays_elapsed_and_terminal(self):
        output = """\
123|1|RUN|Dec 15 09:00|Dec 15 11:00|420|16|/work/example|wrf member [1]
123[2]|2|PEND|Dec 15 09:00|-|-|-|-|wrf member [2]
124|-|EXIT|Dec 15 09:00|Dec 15 11:00|20|8|/work/example|model
125|-|DONE|Dec 15 09:00|Dec 15 11:00|40|8|/work/other|model
"""
        jobs = probe._lsf_jobs(output)
        self.assertEqual([job["id"] for job in jobs], ["123[1]", "123[2]", "124", "125"])
        self.assertEqual([job["state"] for job in jobs], ["running", "queued", "failed", "completed"])
        self.assertEqual(jobs[2]["failureCode"], "EXIT")
        self.assertEqual(jobs[0]["elapsed"], 420)
        self.assertEqual(jobs[0]["resources"], "slots=16")
        self.assertEqual(jobs[0]["cwd"], "/work/example")
        self.assertEqual(jobs[0]["name"], "wrf member [1]")
        self.assertTrue(jobs[0]["start_hint"])
        self.assertNotEqual(jobs[0]["attempt"], jobs[1]["attempt"])
        self.assertNotIn("start_hint", jobs[1])

    def test_lsf_retry_evidence_uses_actual_finish_and_full_command(self):
        command = "worker --token=sample | grep x || cat"
        prefix = "{}|-|{}|Dec 16 10:02|Dec 16 10:03|42|8|/work/example|model|"
        output = "\n".join(prefix.format(jid, state) + finish + "|" + cmd for
                           jid, state, finish, cmd in (
            (124, "EXIT", "Dec 16 10:56 L", command),
            (125, "DONE", "Dec 16 10:56:20", command + " "),
            (126, "RUN", "Dec 16 11:56 L", command),
            (127, "ZOMBI", "Dec 16 10:56", command),
        ))
        year = 2026
        now = datetime(year, 12, 16, 11)
        with patch.object(probe, "datetime", wraps=datetime) as local_clock, \
                patch.object(probe.time, "time", return_value=now.timestamp()):
            local_clock.now.return_value = now
            first, second, running, zombie = probe._lsf_jobs(output, extended=True)
        self.assertEqual(first["submitted"], int(datetime(year, 12, 16, 10, 2).timestamp()))
        self.assertEqual(first["finished"], int(datetime(year, 12, 16, 10, 56, 59).timestamp()))
        self.assertEqual(second["finished"], int(datetime(year, 12, 16, 10, 56, 20).timestamp()))
        self.assertEqual(first["elapsed"], 42)
        self.assertEqual(first["commandKey"], hashlib.sha256(command.encode()).hexdigest())
        self.assertEqual(running["commandKey"], first["commandKey"])
        self.assertNotEqual(second["commandKey"], first["commandKey"])
        self.assertNotIn("finished", running)
        self.assertNotIn("finished", zombie)
        self.assertNotIn("--token", json.dumps([first, second, running, zombie]))

    def test_lsf_rejects_incomplete_commands_and_hides_default_job_name(self):
        prefix = "124|2|PEND|Dec 16 10:02|-|-|-|-|"
        for command in ("worker --token=sample", "worker --token=sample | head -1"):
            with self.subTest(command=command):
                job, = probe._lsf_jobs(prefix + command + " [2]|-|" + command, extended=True)
                self.assertEqual(job["id"], "124[2]")
                self.assertEqual(job["commandKey"], hashlib.sha256(command.encode()).hexdigest())
                self.assertNotIn("--token", json.dumps(job))
        for missing in ("", "-", "worker ...", "…worker", "worker\ufffd", "x" * 4094):
            with self.subTest(missing=missing[:20]):
                job, = probe._lsf_jobs(prefix + "model|-|" + missing)
                self.assertNotIn("commandKey", job)

    def test_lsf_legacy_format_fallback_keeps_details(self):
        legacy = "123|1|RUN|Dec 15 09:00|Dec 15 11:00|420|16|/work/example|wrf member [1]"
        with patch.object(probe, "_query", side_effect=[
            probe.CommandExit("bjobs", 1, "unknown field"), legacy,
        ]) as query:
            job, = probe._lsf()
        self.assertEqual(query.call_count, 2)
        self.assertEqual(query.call_args_list[0][0][0][-1], probe.LSF_FORMAT)
        self.assertEqual(query.call_args_list[1][0][0][-1], probe.LSF_LEGACY_FORMAT)
        self.assertEqual(job["cwd"], "/work/example")
        self.assertEqual(job["elapsed"], 420)
        self.assertNotIn("commandKey", job)
        self.assertNotIn("finished", job)

    def test_lsf_falls_back_on_bounded_or_malformed_extended_output(self):
        legacy = "123|-|RUN|Dec 15 09:00|Dec 15 11:00|420|16|/work/example|worker --token=sample"
        partial = "123|-|RUN|Dec 15 09:00|Dec 15 11:00|420|16|/work/example|model|-|worker"
        for extended in (probe.ProbeError("bjobs output exceeded the limit"),
                         partial + "\n42 RUN continuation",
                         partial + "\n\n"):
            with self.subTest(extended=extended), patch.object(probe, "_query", side_effect=[
                extended, legacy,
            ]) as query:
                job, = probe._lsf()
                self.assertEqual(query.call_count, 2)
                self.assertEqual(job["name"], "Job 123")
                self.assertEqual(job["elapsed"], 420)
                self.assertNotIn("commandKey", job)

    def test_lsf_wide_fallback(self):
        wide = """\
JOBID USER STAT QUEUE FROM_HOST EXEC_HOST JOB_NAME SUBMIT_TIME
555 demo USUSP compute login host sample model[9] Dec 16 09:00
"""
        with patch.object(probe, "_query", side_effect=[
            probe.CommandExit("bjobs", 1, "unknown field"),
            probe.CommandExit("bjobs", 1, "unknown option"), wide,
        ]) as query:
            job, = probe.probe({"scheduler": "lsf"})
        self.assertEqual(query.call_args[0][0], ["bjobs", "-a", "-w"])
        self.assertEqual((job["id"], job["name"], job["state"]),
                         ("555[9]", "sample model[9]", "paused"))

    def test_pbs_full_fields_wrap_and_tracking(self):
        sample = """\
Job Id: 12[4].server
    Job_Name = test WRF
    Job_Owner = demo@login
    job_state = R
    ctime = Tue Dec 15 13:01:02 2026
    stime = Tue Dec 15 13:11:02 2026
    obittime = Tue Dec 15 13:21:02 2026
    run_count = 3
    resources_used.walltime = 02:03:04
    Resource_List.walltime = 240:00:00
    Resource_List.ncpus = 24
    Variable_List = PBS_O_HOME=/home/demo,PBS_O_WORKDIR=/scratch/
        demo/experiment,PBS_O_PATH=/usr/bin
Job Id: 13.server
    Job_Name = finished
    job_state = F
    Exit_status = 0
    obittime = Tue Dec 15 13:21:02 2026
Job Id: 14.server
    Job_Name = crashed
    job_state = C
    exit_status = -11
    qtime = Tue Dec 15 13:01:02 2026
    mtime = Tue Dec 15 13:21:02 2026
Job Id: 15.server
    Job_Name = inaccessible
    job_state = F
Job Id: 16.server
    Job_Name = unrelated
    Job_Owner = other@login
    job_state = R
"""
        jobs = probe._pbs_jobs(sample, "demo")
        self.assertEqual([job["state"] for job in jobs], ["running", "completed", "failed", "unknown"])
        self.assertEqual(jobs[0]["id"], "12[4].server")
        self.assertEqual(jobs[0]["cwd"], "/scratch/demo/experiment")
        self.assertEqual(jobs[0]["elapsed"], 7384)
        self.assertEqual(jobs[0]["limit"], 864000)
        self.assertEqual(jobs[0]["resources"], "ncpus=24")
        self.assertTrue(jobs[0]["attempt"].endswith("|3"))
        self.assertEqual(jobs[0]["submitted"], int(datetime(2026, 12, 15, 13, 1, 2).timestamp()))
        self.assertNotIn("finished", jobs[0])
        self.assertEqual(jobs[1]["finished"], int(datetime(2026, 12, 15, 13, 21, 2).timestamp()))
        self.assertNotIn("submitted", jobs[2])
        self.assertNotIn("finished", jobs[2])

    def test_pbs_table_with_history(self):
        table = """\
server.example:
                                           Req'd  Req'd   Elap
Job ID Username Queue Jobname SessID NDS TSK Memory Time S Time
------ -------- ----- ------- ------ --- --- ------ ---- - ----
12.server demo work run 8178 2 32 -- 24:00:00 R 01:34
"""
        history = """\
Job Id: 12.server
    Job_Name = run
    Job_Owner = demo@server
    job_state = R
    stime = Tue Dec 15 13:11:02 2026
Job Id: 13.server
    Job_Name = finished
    job_state = F
    Exit_status = 0
"""
        with patch.object(probe, "_query", side_effect=[table, history]):
            jobs = probe._pbs("demo")
        self.assertEqual([job["state"] for job in jobs], ["running", "completed"])
        self.assertIn("start_hint", jobs[0])
        with patch.object(probe, "_query", side_effect=[table, probe.ProbeError("no history")]):
            job, = probe._pbs("demo")
        self.assertNotIn("elapsed", job)
        self.assertNotIn("limit", job)

    def test_slurm_terminal_live_precedence_and_allocations(self):
        current = ("42_1|SUSPENDED|2026-12-15T00:00:00|2026-12-15T00:00:03"
                   "|1-01:23:45|32|2|2-00:00:00|/work/a|array task\n")
        history = """\
42_1|TIMEOUT|2026-12-14T01:02:03|2026-12-14T01:02:04|12|32|2|01:00:00|/work/a|array task|2026-12-14T01:02:16
42_2|CANCELLED by 1234|2026-12-15T01:02:03|2026-12-15T01:02:04|12|32|2|01:00:00|/work/b|array task|2026-12-15T01:02:16
42_2.batch|FAILED|2026-12-15T01:02:03|2026-12-15T01:02:04|12|32|2|01:00:00|/work/b|array task
"""
        with patch.object(probe, "_query", side_effect=[current, history]):
            jobs = probe._slurm("demo")
        self.assertEqual([job["id"] for job in jobs], ["42_1", "42_2"])
        self.assertEqual([job["state"] for job in jobs], ["paused", "failed"])
        self.assertEqual(jobs[0]["elapsed"], 91425)
        self.assertEqual(jobs[0]["limit"], 172800)
        self.assertEqual(jobs[0]["resources"], "nodes=2,cpus=32")
        self.assertEqual(jobs[1]["cwd"], "/work/b")
        self.assertEqual(jobs[0]["submitted"], int(datetime(2026, 12, 15, 0, 0).timestamp()))
        self.assertNotIn("finished", jobs[0])
        self.assertEqual(jobs[1]["finished"], int(datetime(2026, 12, 15, 1, 2, 16).timestamp()))

    def test_empty_snapshots_and_failed_snapshots(self):
        self.assertEqual(probe._lsf_jobs(""), [])
        self.assertEqual(probe._pbs_jobs("", "demo"), [])
        self.assertEqual(probe._slurm_jobs(""), [])
        with patch.object(probe, "_query", side_effect=probe.ProbeError("unavailable")):
            with self.assertRaisesRegex(probe.ProbeError, "unavailable"):
                probe.probe({"scheduler": "pbs"})
        with self.assertRaisesRegex(probe.ProbeError, "unexpected"):
            probe._pbs_jobs("bad scheduler output", "demo")

    def test_command_is_bounded(self):
        with patch.object(probe, "COMMAND_LIMIT", 512):
            with self.assertRaisesRegex(probe.ProbeError, "exceeded the limit"):
                probe._query([sys.executable, "-c", "print('z' * 4096)"])
        with patch.object(probe, "COMMAND_TIMEOUT", 0.1):
            with self.assertRaisesRegex(probe.ProbeError, "timed out"):
                probe._query([sys.executable, "-c", "import time; time.sleep(10)"])
        with self.assertRaisesRegex(probe.ProbeError, "diagnostics without a snapshot"):
            probe._query([sys.executable, "-c", "import sys; print('bad', file=sys.stderr)"])

    def test_lsf_empty_diagnostic_with_nonzero_status(self):
        with tempfile.TemporaryDirectory() as bin_dir:
            bjobs = Path(bin_dir) / "bjobs"
            bjobs.write_text("#!/bin/sh\nprintf 'No unfinished job found\\n' >&2\nexit 255\n")
            bjobs.chmod(0o700)
            with patch.dict(os.environ, {"PATH": bin_dir}):
                self.assertEqual(probe.probe({"scheduler": "lsf"}), [])

    def test_source_can_run_via_stdin(self):
        source = Path(probe.__file__).read_bytes()
        completed = subprocess.run(
            [sys.executable, "-B", "-"],
            input=source + b"\nprint('HPC_RESULT=' + json.dumps([]))\n",
            stdout=subprocess.PIPE, check=True,
        )
        self.assertEqual(completed.stdout, b"HPC_RESULT=[]\n")


class WRFTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name).resolve()
        self.log = self.path / "rsl.error.0000"
        self.namelist = self.path / "namelist.input"
        self.namelist.write_text("""\
&time_control
 run_days=0, run_hours=2, run_minutes=0,
 start_year=2*2026, start_month=12,12, start_day=31,31, start_hour=23,23,
 end_year=2027, end_month=1, end_day=1, end_hour=3,
/
""")
        self.now = int(time.time())
        self.log.write_text("""\
Timing for main: time 2027-01-01_00:30:00 on domain  1: 0.2 elapsed seconds
Timing for main: time 2027-01-01_00:40:00 on domain  2: 0.1 elapsed seconds
""")
        os.utime(str(self.log), (self.now, self.now))

    def test_wrf_reads_domain_one(self):
        self.assertEqual(
            probe._wrf(str(self.path), self.now - 10),
            {"done": 5400, "total": 7200, "stamp": self.now},
        )

    def test_wrf_end_time_fallback(self):
        self.namelist.write_text(self.namelist.read_text().replace("run_hours=2", "run_hours=0"))
        self.assertEqual(probe._wrf(str(self.path), self.now - 10)["total"], 14400)

    def test_wrf_rejects_stale_logs_and_unsafe_paths(self):
        self.assertEqual(probe._wrf(str(self.path), self.now + 1), {})
        external = self.path / "other"
        self.log.rename(external)
        self.log.symlink_to(external)
        self.assertEqual(probe._wrf(str(self.path), self.now - 10), {})
        with self.assertRaises(ValueError):
            probe._wrf(str(self.path / ".."), self.now - 10)

    def test_wrf_read_is_bounded_and_ignores_fifo(self):
        os.mkfifo(str(self.path / "rsl.out.0000"))
        log = self.log.read_text()
        self.log.write_text("x" * 10000 + "\n" + log)
        with patch.object(probe, "LOG_TAIL", 256):
            self.assertEqual(probe._wrf(str(self.path), self.now - 10)["done"], 5400)

    def test_probe_uses_wrf_override_only_for_unambiguous_started_job(self):
        running = {"id": "1", "name": "wrf", "state": "running", "_fresh_after": self.now - 10}
        sibling = {"id": "2", "name": "wrf", "state": "paused", "cwd": str(self.path)}
        config = {"scheduler": "lsf", "wrf": {"1": str(self.path)}}
        with patch.object(probe, "_lsf", return_value=[dict(running)]):
            job, = probe.probe(config)
        self.assertEqual(job["done"], 5400)
        self.assertNotIn("_fresh_after", job)
        with patch.object(probe, "_lsf", return_value=[dict(running), sibling]):
            job, _ = probe.probe(config)
        self.assertNotIn("done", job)


if __name__ == "__main__":
    unittest.main()
