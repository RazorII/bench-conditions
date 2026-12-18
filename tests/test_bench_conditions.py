#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Tests for bench_conditions.py, on made-up readings. Run: python3 -m unittest discover -s tests"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bench_conditions as b  # noqa: E402

# Written apart, so this file holds no home folder path itself (a vendoring tool may check for them).
USERS, LINUX_HOME = "/" + "Users/", "/" + "home/"

QUIET = {"cpu_pct": 3.0, "gpu_pct": 0.0, "load1": 1.0, "load5": 1.2, "pressure": 0, "tool_rss_gb": 0.1,
         "free_gb": 9.0, "swap_used_gb": 1.0, "mem_pressure": 1, "others_max_cpu": 0.0, "others_pct": 1.0, "busy": []}


@contextmanager
def clean_setup():
    """A clean setup, whatever the machine running the tests is like: CI's runners run at scheduling priority 20,
    where a run is never clean, so a test that needs a clean run's energy or memory on the page pins this."""
    real = b.setup
    b.setup = lambda: {**real(), "power": "AC", "low_power_mode": False, "energy_mode": "automatic",
                       "priority": 31, "other_accounts": 0}
    try:
        yield
    finally:
        b.setup = real


def sampler(**over):
    def f():
        time.sleep(0.005)
        return dict(QUIET, t=time.time(), **over)
    return f


def sensors(**over):
    def f():
        time.sleep(0.01)
        return dict({"die_avg_c": 40.0, "die_max_c": 42.0, "ssd_max_c": 35.0, "fan_max_rpm": 1200.0,
                     "system_w": 6.0}, **over)
    return f


class Parsing(unittest.TestCase):
    def test_sensor_csv_row(self):
        text = ("time,samples,die_avg_c,die_max_c,ssd_max_c,fan_max_rpm,system_w,power\n"
                "2000-01-01T00:00:00,3,40.5,43.5,30.5,1000,5.5,AC\n")
        self.assertEqual(b.parse_sensors(text), {"die_avg_c": 40.5, "die_max_c": 43.5, "ssd_max_c": 30.5,
                                                 "fan_max_rpm": 1000.0, "system_w": 5.5})

    def test_sensor_json_and_junk(self):
        self.assertEqual(b.parse_sensors('{"die_max_c": 50, "system_w": "nan", "other": 1}'), {"die_max_c": 50.0})
        self.assertEqual(b.parse_sensors(""), {})
        self.assertEqual(b.parse_sensors("no reader here"), {})

    def test_load_limit_scales_with_cores(self):
        self.assertEqual(b.load_limit(18), 4.0)
        self.assertEqual(b.load_limit(8), 2.5)
        self.assertEqual(b.load_limit(32), 7.1)

    def test_stats_nearest_rank(self):
        self.assertEqual(b.stats(range(1, 21)), {"avg": 10.5, "max": 20, "p95": 19})
        self.assertEqual(b.stats([None, 5.0]), {"avg": 5.0, "max": 5.0, "p95": 5.0})
        self.assertEqual(b.stats([None]), b.NOT_RECORDED)


class RecorderRuns(unittest.TestCase):
    def rec(self, **kw):
        kw.setdefault("sample", sampler())
        return b.Recorder(interval=0.02, **kw)

    def test_clean_run_with_sensors_and_energy(self):
        r = self.rec(read_sensors=sensors(), sensors_label="test sensors")
        r.wait_until_cool(max_wait=1, window=0.1)
        idle_w = 6.0
        r._read_sensors = sensors(system_w=36.0, die_max_c=70.0)
        with r:
            time.sleep(0.3)
        real = b.setup                            # a clean setup, whatever the machine running the tests is like
        b.setup = lambda: {**real(), "power": "AC", "low_power_mode": False, "energy_mode": "automatic",
                           "priority": 31, "other_accounts": 0}
        try:
            block = r.result(work={"audio_hour": 0.5})
        finally:
            b.setup = real
        self.assertEqual(b.check(block), [])
        self.assertTrue(block["clean"], block["not_clean"])
        self.assertTrue(block["start"]["gate"]["met"])
        self.assertEqual(block["sensors"]["source"], "test sensors")
        self.assertNotIn("ambient", block)                     # 0.1.9 doesn't read the room at all
        self.assertEqual(block["run"]["die_max_c"]["max"], 70.0)
        self.assertEqual(block["idle_before"]["die_max_c"]["max"], 42.0)
        e = block["run"]["energy"]
        dur = r.end - r.start
        self.assertAlmostEqual(e["total_wh"], 36.0 * dur / 3600, places=3)
        self.assertAlmostEqual(e["over_idle_wh"], (36.0 - idle_w) * dur / 3600, places=3)
        # per keeps four significant digits of the unrounded total, so it is checked against the energy, not total_wh
        self.assertAlmostEqual(e["per"]["audio_hour"]["total_wh"] * 0.5, 36.0 * dur / 3600, places=3)

    def test_hot_start_is_not_clean(self):
        r = self.rec(read_sensors=sensors(die_max_c=60.0))
        self.assertFalse(r.wait_until_cool(max_wait=0.15, window=0.1))
        self.assertIn("die above 45 °C", r.gate["why_not"])
        with r:
            time.sleep(0.05)
        block = r.result()
        self.assertFalse(block["clean"])
        self.assertIn("didn't start cool and idle", block["not_clean"])

    def test_low_priority_is_not_clean(self):
        r = self.rec(read_sensors=sensors())
        r.wait_until_cool(max_wait=1, window=0.1)
        with r:
            time.sleep(0.05)
        real = b.setup
        b.setup = lambda: {**real(), "priority": 20}
        try:
            block = r.result()
        finally:
            b.setup = real
        self.assertEqual(b.check(block), [])
        self.assertFalse(block["clean"])
        self.assertTrue(any("scheduling priority 20" in x for x in block["not_clean"]), block["not_clean"])

    def result_with_setup(self, **setup):
        r = self.rec(read_sensors=sensors())
        r.wait_until_cool(max_wait=1, window=0.1)
        with r:
            time.sleep(0.05)
        real = b.setup
        b.setup = lambda: {**real(), **setup}
        try:
            return r.result()
        finally:
            b.setup = real

    def test_another_account_is_not_clean(self):
        for n, words in ((1, "1 other account was logged in"), (2, "2 other accounts were logged in")):
            block = self.result_with_setup(other_accounts=n)
            self.assertEqual(b.check(block), [])
            self.assertFalse(block["clean"])
            self.assertIn(words, block["not_clean"])
        for n in (0, None):                       # none, or who couldn't be run: no reason from this check
            block = self.result_with_setup(other_accounts=n)
            self.assertFalse(any("other account" in x for x in block["not_clean"]), block["not_clean"])

    def test_load_gate_uses_the_core_limit(self):
        r = b.Recorder(interval=0.02, sample=sampler(load1=b.load_limit() - 0.1, load5=b.load_limit() - 0.1))
        self.assertTrue(r.wait_until_cool(max_wait=0.1, window=0.05))
        r = b.Recorder(interval=0.02, sample=sampler(load5=b.load_limit()))
        self.assertFalse(r.wait_until_cool(max_wait=0.05, window=0.05))
        self.assertIn("load at or above %g" % b.load_limit(), r.gate["why_not"])

    def test_busy_machine_named(self):
        busy = sampler(others_max_cpu=95.0, others_pct=40.0, busy=["backupd 95%"], cpu_pct=40.0)
        r = self.rec(sample=busy)
        self.assertFalse(r.wait_until_cool(max_wait=0.1, window=0.05))
        self.assertTrue(any(x.startswith("CPU above 8 % in") for x in r.gate["why_not"]), r.gate["why_not"])
        with r:
            time.sleep(0.1)
        block = r.result()
        self.assertEqual(block["run"]["others"]["busy"], ["backupd"])
        self.assertTrue(any(x.startswith("other processes busy") for x in block["not_clean"]))

    def test_without_a_reader_says_so(self):
        os.environ.pop("BENCH_CONDITIONS_SENSORS", None)
        r = self.rec()
        r.baseline(0.05)
        with r:
            time.sleep(0.05)
        block = r.result()
        self.assertEqual(block["sensors"]["source"], b.NOT_RECORDED)
        for k in ("die_max_c", "fan_rpm", "system_w", "energy"):
            self.assertEqual(block["run"][k], b.NOT_RECORDED)
        self.assertIn("no cool-and-idle check at the start", block["not_clean"])
        self.assertEqual(b.check(block), [])

    def test_broken_reader_does_not_spin(self):
        calls = []
        r = self.rec(read_sensors=lambda: calls.append(1) or {})
        with r:
            time.sleep(0.2)
        self.assertLess(len(calls), 30)
        self.assertEqual(r.result()["run"]["sensor_samples"], 0)

    def test_series_written(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "series.csv")
            r = self.rec(read_sensors=sensors(), series=path)
            with r:
                time.sleep(0.1)
            with open(path) as f:
                lines = f.read().splitlines()
        self.assertTrue(lines[0].startswith("t,kind,cpu_pct"))
        kinds = {ln.split(",")[1] for ln in lines[1:]}
        self.assertEqual(kinds, {"os", "sensors"})

    def test_result_before_run_refused(self):
        with self.assertRaises(RuntimeError):
            self.rec().result()


class Checking(unittest.TestCase):
    def test_catches_gaps_and_disagreement(self):
        block = {"schema": 1, "machine": {"model": "", "chip": "x", "cpu_cores": {"a": 1}, "memory_gb": 8, "os": "m"},
                 "setup": {"power": "AC"}, "start": {}, "run": {"seconds": 1}, "sensors": {"source": ""},
                 "clean": True, "not_clean": ["Low Power Mode"]}
        errs = b.check(block)
        self.assertIn("machine.model empty", errs)
        self.assertIn("setup.low_power_mode missing", errs)
        self.assertIn("setup.priority missing", errs)
        self.assertIn("run.energy missing", errs)
        self.assertIn("clean and not_clean disagree", errs)
        self.assertIn("sensors.source empty", errs)
        self.assertEqual(b.check([]), ["not a JSON object"])

    def test_reads_a_run_file_holding_the_block(self):
        r = b.Recorder(interval=0.02, sample=sampler())
        with r:
            time.sleep(0.05)
        self.assertEqual(b.check({"metrics": {}, "conditions": r.result()}), [])


BLOCK = {"schema": 1,
         "machine": {"model": "Mac00,0", "name": "Test Mac", "chip": "Example chip",
                     "cpu_cores": {"Performance": 4, "Efficiency": 6}, "gpu_cores": 10, "memory_gb": 16,
                     "os": "macOS 99.0 (99A1)"},
         "setup": {"power": "AC", "energy_mode": "automatic", "low_power_mode": False, "lid": "open", "nice": 0,
                   "priority": 31},
         "start": {"gate": {"met": True, "waited_s": 300}},
         "run": {"die_max_c": {"avg": 60.0, "max": 80.0, "p95": 78.0}, "fan_rpm": {"avg": 2000, "max": 3000},
                 "system_w": {"avg": 30.0, "max": 50.0}, "memory": {"tool_peak_rss_gb": 4.0},
                 "energy": {"total_wh": 8.0, "over_idle_wh": 7.0, "per": {"audio_hour": {"total_wh": 5.0}}}},
         "ambient": {"start": {"room": "Room A", "temp_c": 25.0}, "end": {"temp_c": 25.5}},
         "sensors": {"source": "test sensors"}, "clean": True, "not_clean": []}


class PageTable(unittest.TestCase):
    def test_every_row_from_a_full_block(self):
        t = b.table(BLOCK, "audiointake", ("audio_hour", 1, "hour of audio")).splitlines()
        self.assertEqual(t[:2], ["| Condition | |", "|---|---|"])
        rows = dict(line.strip("|").split(" | ", 1) for line in t[2:])
        rows = {k.strip(): v.strip() for k, v in rows.items()}
        self.assertEqual(rows["The Mac"], "Test Mac, Example chip, 10 CPU cores (4 Performance, 6 Efficiency), "
                                          "10 GPU cores, 16 GB, macOS 99.0 (99A1)")
        self.assertEqual(rows["Setup"], "on mains power, Energy Mode automatic, lid open, nice 0, "
                                        "scheduling priority 31")
        self.assertEqual(rows["Started cool and idle"], "yes, after waiting 300 s")
        self.assertNotIn("The room", rows)                      # the room stays local, even its temperature
        self.assertEqual(rows["Chip temperature"], "60 °C on average, 80 at most")
        self.assertEqual(rows["Fans"], "2000 rpm on average, 3000 at most")
        self.assertEqual(rows["System power"], "30 W on average, 50 at most; 5 Wh per hour of audio")
        self.assertEqual(rows["audiointake's peak memory"], "4 GiB resident (RSS, which also counts the files it mapped)")
        self.assertEqual(rows["Sensors"], "test sensors")
        self.assertNotIn("Not clean, so its timings, energy and memory aren't published", rows)

    def test_gaps_say_not_recorded_and_reasons_are_listed(self):
        block = dict(BLOCK, run={"die_max_c": "not recorded", "fan_rpm": "not recorded", "system_w": "not recorded",
                                 "energy": "not recorded", "memory": {"tool_peak_rss_gb": None}},
                     ambient="not recorded", start={"gate": None}, clean=False,
                     not_clean=["didn't start cool and idle", "not on mains power"])
        t = b.table({"metrics": {}, "conditions": block}, "pdfintake", ("pages", 100, "100 pages"))
        self.assertNotIn("The room", t)
        self.assertIn("| Chip temperature | not recorded |", t)
        self.assertIn("| System power | not recorded |", t)
        self.assertIn("| pdfintake's peak memory | not recorded |", t)
        self.assertIn("| Started cool and idle | not checked |", t)
        self.assertTrue(t.endswith("| Not clean, so its timings, energy and memory aren't published | didn't start "
                                   "cool and idle; not on mains power |"))

    def test_a_real_block_renders(self):
        r = b.Recorder(interval=0.02, sample=sampler(), read_sensors=sensors(), sensors_label="test sensors")
        r.wait_until_cool(max_wait=1, window=0.1)
        with r:
            time.sleep(0.1)
        with clean_setup():
            t = b.table(r.result(work={"pages": 4}), "pdfintake", ("pages", 100, "100 pages"))
        self.assertIn("| Sensors | test sensors |", t)
        self.assertIn("Wh per 100 pages", t)

    def test_a_name_ending_in_s_takes_an_apostrophe_alone(self):
        self.assertIn("| Minutes' peak memory | 4 GiB resident", b.table(BLOCK, "Minutes"))
        self.assertIn("| hayfind's peak memory | 4 GiB resident", b.table(BLOCK, "hayfind"))

    def test_energy_per_unit_keeps_its_precision(self):
        # hayfind's sf2, 2026-12-18: 2.501 Wh over 5,183 documents rendered "0.0 Wh per 1,000 documents" under 0.1.8
        r = b.Recorder(interval=0.02, sample=sampler(), read_sensors=sensors(system_w=9.0), sensors_label="t")
        r.wait_until_cool(max_wait=1, window=0.1)
        with r:
            time.sleep(0.2)
        with clean_setup():
            block = r.result(work={"documents": 5183})
        per = block["run"]["energy"]["per"]["documents"]["total_wh"]
        self.assertGreater(per, 0)
        self.assertAlmostEqual(per * 5183, block["run"]["energy"]["total_wh"], delta=0.001)
        self.assertIn("Wh per 1,000 documents", b.table(block, "hayfind", ("documents", 1000, "1,000 documents")))

    def test_a_block_from_before_reads_right_from_its_total(self):
        # hayfind's sf2 record, 2026-12-18, as 0.1.8 wrote it: total 2.501 Wh, per document rounded to 0.0
        old = dict(BLOCK, work={"documents": 5183},
                   run=dict(BLOCK["run"], energy={"total_wh": 2.501, "over_idle_wh": 1.0,
                                                  "per": {"documents": {"total_wh": 0.0}}}))
        t = b.table(old, "hayfind", ("documents", 1000, "1,000 documents"))
        self.assertIn("; 0.483 Wh per 1,000 documents |", t)

    def test_a_run_that_isnt_clean_shows_no_energy_or_memory(self):
        bad = dict(BLOCK, clean=False, not_clean=["Photos analysis ran during the run"])
        rows = {k.strip(): v.strip() for k, v in (l.strip("|").split(" | ", 1)
                                                  for l in b.table(bad, "hayfind", ("audio_hour", 1, "hour")).splitlines()[2:])}
        self.assertEqual(rows["System power"], "30 W on average, 50 at most")
        self.assertEqual(rows["hayfind's peak memory"], "not published: the run wasn't clean")

    def test_the_footprint_is_shown_when_recorded(self):
        fp = dict(BLOCK, run=dict(BLOCK["run"], memory={"tool_peak_rss_gb": 4.0, "tool_peak_footprint_gb": 1.02}))
        self.assertIn("| hayfind's peak memory | 1.02 GiB (memory footprint, as Activity Monitor counts it) |",
                      b.table(fp, "hayfind"))


class CommandLine(unittest.TestCase):
    def test_wrap_runs_the_command_and_writes_the_block(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "c.json")
            rc = b.main(["wrap", "--out", out, "--idle", "0.2", "--interval", "0.1", "--work", "pages=10",
                         "--", sys.executable, "-c", "import sys; sys.exit(3)"])
            with open(out) as f:
                block = json.load(f)
            self.assertEqual(rc, 3)
            self.assertEqual(block["command_rc"], 3)
            self.assertEqual(block["work"], {"pages": 10.0})
            with redirect_stdout(io.StringIO()) as buf:
                self.assertEqual(b.main(["check", out]), 0)
            self.assertIn("conditions: OK", buf.getvalue())

    def test_wrap_refuses_a_broken_reader(self):
        with tempfile.TemporaryDirectory() as d:
            # an unquoted path with spaces is split into two words
            bad = os.path.join(d, "a folder", "reader.py")
            os.makedirs(os.path.dirname(bad))
            with open(bad, "w") as f:
                f.write('import json; print(json.dumps({"die_max_c": 40.0, "system_w": 5.0}))')
            out = os.path.join(d, "c.json")
            err = io.StringIO()
            with redirect_stderr(err):
                rc = b.main(["wrap", "--out", out, "--idle", "0", "--sensors", f"{sys.executable} {bad}", "--", "true"])
            self.assertEqual(rc, 2)
            self.assertIn("sensors:", err.getvalue())
            self.assertFalse(os.path.exists(out))
            rc = b.main(["wrap", "--out", out, "--idle", "0", "--interval", "0.1",
                         "--sensors", f"{sys.executable} '{bad}'", "--", "true"])
            with open(out) as f:
                block = json.load(f)
            self.assertEqual(rc, 0)
            self.assertEqual(block["sensors"]["failed_reads"], 0)
            self.assertNotIn("ambient", block)

    def test_the_room_reader_is_gone(self):
        # Since 0.1.9 the recorder doesn't read the room, so a block can never carry its temperature
        with tempfile.TemporaryDirectory() as d, redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as e:
                b.main(["wrap", "--out", os.path.join(d, "c.json"), "--ambient", "true", "--", "true"])
            self.assertEqual(e.exception.code, 2)
        with self.assertRaises(TypeError):
            b.Recorder(ambient="true")

    def test_failed_reads_are_counted(self):
        r = b.Recorder(interval=0.05, sample=sampler(), sensors="/nonexistent/reader")
        with r:
            time.sleep(0.12)
        block = r.result()
        self.assertGreaterEqual(block["sensors"]["failed_reads"], 1)
        self.assertIn("FileNotFoundError", block["sensors"]["last_failure"])

    def test_wrap_needs_a_command_and_good_work(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            b.main(["wrap", "--out", "x.json", "--"])
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            b.main(["wrap", "--out", "x.json", "--work", "pages=ten", "--", "true"])


# The tool (pid 500) and its child, and the server it started detached (600, adopted by launchd) with its worker.
TOOL_PS = [(500, 400, 100 * 1024, 1.0, "tool"), (501, 500, 50 * 1024, 0.0, "tool-helper"),
           (600, 1, 2 * 1024 * 1024, 140.0, "server"), (601, 600, 1024 * 1024, 60.0, "worker"),
           (700, 1, 10 * 1024, 35.0, "someapp")]


class DetachedServer(unittest.TestCase):
    """A server the tool starts in its own session is nobody's child; also= counts it as the tool's."""

    def test_processes_without_also_misses_the_server(self):
        rss, busy = b.processes(500, TOOL_PS)
        self.assertEqual(rss, 0.15)
        self.assertEqual([n for _, n in busy], ["server", "worker", "someapp"])

    def test_processes_with_also_counts_its_tree(self):
        rss, busy = b.processes(500, TOOL_PS, also=(600,))
        self.assertEqual(rss, 3.15)
        self.assertEqual([n for _, n in busy], ["someapp"])

    def sample_with(self, also):
        r = b.Recorder(interval=0.02, root=500, also=also)
        saved = {k: getattr(b, k) for k in ("_ps_rows", "gpu_pct", "memory", "thermal_pressure")}
        b._ps_rows = lambda: list(TOOL_PS)
        b.gpu_pct = lambda: 0.0
        b.memory = lambda: {"free_gb": 9.0, "swap_used_gb": 1.0, "pressure": 1}
        b.thermal_pressure = lambda: 0
        try:
            return r, r._sample_os()
        finally:
            for k, v in saved.items():
                setattr(b, k, v)

    def test_sample_counts_the_server_and_follows_restarts(self):
        _, s = self.sample_with(lambda: [600, 999])  # 999 isn't running: not counted
        self.assertEqual((s["tool_rss_gb"], s["extra_roots"], s["busy"]), (3.15, 1, ["someapp 35%"]))

    def test_a_failing_function_is_counted_not_fatal(self):
        def broken():
            raise OSError("ps went away")
        _, s = self.sample_with(broken)
        self.assertIsNone(s["extra_roots"])
        self.assertEqual(s["tool_rss_gb"], 0.15)

    def test_no_also_leaves_the_block_as_before(self):
        _, s = self.sample_with(None)
        self.assertNotIn("extra_roots", s)
        r = b.Recorder(interval=0.02, sample=sampler())
        with r:
            time.sleep(0.1)
        self.assertNotIn("extra_roots", r.result()["run"]["memory"])

    def test_block_says_how_many_were_counted(self):
        n = iter([1, 2, None, 2, 1] + [1] * 100)
        r = b.Recorder(interval=0.02, also=lambda: [600],
                       sample=lambda: dict(QUIET, t=time.time(), extra_roots=next(n)))
        r.baseline(0.05)
        with r:
            time.sleep(0.15)
        mem = r.result()["run"]["memory"]
        self.assertGreaterEqual(mem["extra_roots"], 1)
        self.assertIn("extra_roots_failed", mem)
        both = r._summary([dict(QUIET, t=0, extra_roots=1), dict(QUIET, t=1, extra_roots=None),
                           dict(QUIET, t=2, extra_roots=2)], [], 2)["memory"]
        self.assertEqual((both["extra_roots"], both["extra_roots_failed"]), (2, 1))
        self.assertEqual(b.check(r.result()), [])


class NoProcessList(unittest.TestCase):
    """In a sandbox /bin/ps (setuid) can't start, so the process list is empty: that must never read as clean."""

    def setUp(self):
        self.real_out = real = b._out
        b._out = lambda argv, timeout=20: "" if argv[:1] == ["/bin/ps"] else real(argv, timeout)

    def tearDown(self):
        b._out = self.real_out

    def test_a_sample_says_the_list_was_unread(self):
        r = b.Recorder(interval=0.02)
        self.assertIs(r._sample_os()["processes_read"], False)

    def test_the_run_is_not_clean_and_says_why(self):
        r = b.Recorder(interval=0.02, sample=sampler(processes_read=False))
        r.gate = {"rule": "test", "met": True, "waited_s": 0, "why_not": []}
        with r:
            time.sleep(0.1)
        block = r.result()
        self.assertFalse(block["clean"])
        self.assertEqual(block["run"]["others"]["unread_samples"], block["run"]["samples"])
        self.assertTrue(any(x.startswith("the process list couldn't be read") for x in block["not_clean"]))
        self.assertEqual(b.check(block), [])

    def test_a_readable_list_counts_no_unread_samples(self):
        r = b.Recorder(interval=0.02, sample=sampler(processes_read=True))
        with r:
            time.sleep(0.1)
        self.assertEqual(r.result()["run"]["others"]["unread_samples"], 0)

    def test_the_gate_does_not_open(self):
        self.assertIn("process list unreadable",
                      b.Recorder._cool([dict(QUIET, processes_read=False)] * 3, []))
        self.assertNotIn("process list unreadable", b.Recorder._cool([dict(QUIET, processes_read=True)] * 3, []))

    def test_probe_and_the_commands_refuse(self):
        self.assertTrue(any(w.startswith("processes: ") for w in b.Recorder().probe()))
        self.assertEqual(b.Recorder(sample=sampler()).probe(), [])  # an injected sampler reads no list
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as d, redirect_stderr(err):
            self.assertEqual(b.main(["wrap", "--out", os.path.join(d, "c.json"), "--idle", "0", "--", "true"]), 2)
            self.assertFalse(os.path.exists(os.path.join(d, "c.json")))
            self.assertEqual(b.main(["gate", "--wait", "0"]), 2)
            self.assertEqual(b.main(["background", "--window", "0"]), 2)
        self.assertIn("/bin/ps listed no processes", err.getvalue())
        self.assertNotIn("fix the reader command", err.getvalue())


class OnThisMac(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "macOS readers")
    def test_machine_and_setup_have_the_essentials(self):
        m, s = b.machine(), b.setup()
        for k in ("model", "chip", "cpu_cores", "memory_gb", "os"):
            self.assertTrue(m[k], k)
        self.assertIn(s["power"], ("AC", "battery"))
        self.assertGreater(s["priority"], 0)
        self.assertIsInstance(s["other_accounts"], int)
        self.assertIsNotNone(b.memory()["swap_used_gb"])



PS = """  101     1  2000  86.0 /System/Library/Frameworks/CoreServices.framework/Frameworks/Metadata.framework/Support/mds_stores
  102     1  1000   9.5 /System/Library/Frameworks/CoreServices.framework/Frameworks/Metadata.framework/Support/mdworker_shared
  103     1  3000  55.0 /System/Library/PrivateFrameworks/MediaAnalysis.framework/Versions/A/mediaanalysisd
  104     1   500   0.0 /System/Library/PrivateFrameworks/AppleNeuralEngine.framework/XPCServices/ANECompilerService.xpc/Contents/MacOS/ANECompilerService
  105     1   800  30.0 /usr/sbin/backupd
"""


class Background(unittest.TestCase):
    """Apple's heavy background jobs: the gate waits while Photos analyses or Spotlight indexes."""

    def setUp(self):
        self.real_out = real = b._out
        self.ps = PS
        b._out = lambda argv, timeout=20: self.ps if argv[:1] == ["/bin/ps"] else real(argv, timeout)

    def tearDown(self):
        b._out = self.real_out

    def test_families_from_ps(self):
        got = b.background()
        self.assertEqual(got, {"Spotlight indexing": {"mds_stores": 86.0, "mdworker_shared": 9.5},
                               "Photos analysis": {"mediaanalysisd": 55.0}})
        rss, busy = b.processes(999)
        self.assertEqual([n for _, n in busy], ["mds_stores", "mediaanalysisd", "backupd"])

    def test_gate_waits_for_spotlight_and_photos(self):
        r = b.Recorder(interval=0.02, sample=sampler(background={"Spotlight indexing": {"mds_stores": 86.0},
                                                                 "Photos analysis": {"mediaanalysisd": 12.0}}))
        self.assertFalse(r.wait_until_cool(max_wait=0.05, window=0.05))
        self.assertIn("Spotlight indexing running (mds_stores 86 % of a core)", r.gate["why_not"])
        self.assertIn("Photos analysis running (mediaanalysisd 12 % of a core)", r.gate["why_not"])
        self.assertIn("Spotlight indexing", r.gate["rule"])

    def test_a_little_spotlight_passes(self):
        r = b.Recorder(interval=0.02, sample=sampler(background={"Spotlight indexing": {"mdworker_shared": 3.0}}))
        self.assertTrue(r.wait_until_cool(max_wait=0.1, window=0.05), r.gate["why_not"])

    def test_background_during_the_run_is_not_clean(self):
        r = b.Recorder(interval=0.02, sample=sampler())
        r.wait_until_cool(max_wait=0.1, window=0.05)
        r._sample = sampler(background={"Apple Intelligence model work": {"ANECompilerService": 75.0}})
        with r:
            time.sleep(0.1)
        block = r.result()
        self.assertEqual(b.check(block), [])
        self.assertEqual(block["run"]["background"]["Apple Intelligence model work"]["top"], "ANECompilerService")
        self.assertFalse(block["clean"])
        self.assertTrue(any(x.startswith("Apple Intelligence model work ran during the run (ANECompilerService, 75 %")
                            for x in block["not_clean"]), block["not_clean"])

    def test_maintenance_jobs_that_wait_for_an_idle_mac(self):
        # launchd's resource-intensive tasks that wait for mains power and an idle user: what an unattended run is
        self.ps = """  201     1  900 100.2 /usr/libexec/signpost_reporter
  202     1  700  61.0 /usr/libexec/duetexpertd
  203     1  600  40.0 /System/Library/PrivateFrameworks/IntelligencePlatformCore.framework/Versions/A/knowledgeconstructiond
  204     1  300  25.0 /usr/libexec/ValidUpdater
"""
        self.assertEqual(b.background(), {"Apple analytics reporting": {"signpost_reporter": 100.2},
                                          "App suggestions learning": {"duetexpertd": 61.0},
                                          "Apple Intelligence model work": {"knowledgeconstructiond": 40.0}})
        r = b.Recorder(interval=0.02, sample=sampler())
        self.assertTrue(r.wait_until_cool(max_wait=0.1, window=0.05))
        self.assertIn("Apple analytics reporting", r.gate["rule"])
        r._sample = sampler(background={"Apple analytics reporting": {"signpost_reporter": 100.0}})
        with r:
            time.sleep(0.1)
        block = r.result()
        self.assertFalse(block["clean"])
        self.assertTrue(any(x.startswith("Apple analytics reporting ran during the run (signpost_reporter, 100 %")
                            for x in block["not_clean"]), block["not_clean"])
        self.assertEqual(b.public(block)["run"]["background"]["Apple analytics reporting"]["top"], "signpost_reporter")

    def test_old_samples_without_the_field_still_pass(self):
        r = b.Recorder(interval=0.02, sample=sampler())
        self.assertTrue(r.wait_until_cool(max_wait=0.1, window=0.05))
        self.assertEqual(r._summary(r.idle, [], 1)["background"], {})

    def test_command_line_exit_codes(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = b.main(["background", "--window", "0.05", "--interval", "0.02"])
        self.assertEqual(rc, 1)
        self.assertIn("Spotlight indexing running (mds_stores 86 % of a core)", out.getvalue())
        self.ps = "  105     1   800  30.0 /usr/sbin/backupd\n"
        out = io.StringIO()
        with redirect_stdout(out):
            rc = b.main(["background", "--window", "0", "--interval", "0.02"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue().strip(), "none running")


def slow(reading):
    def f():
        time.sleep(0.005)
        return dict(reading)
    return f


class PowerDuringTheRun(unittest.TestCase):
    """A charger pulled for a few minutes mid-run, and plugged back in before the end, must not read as clean
    (2026-12-18: hayfind's indexer paused on battery and carried on; setup() at the end said AC)."""

    def clean_setup(self):
        real = b.setup
        b.setup = lambda: {**real(), "power": "AC", "low_power_mode": False, "energy_mode": "automatic",
                           "priority": 31, "other_accounts": 0}
        self.addCleanup(setattr, b, "setup", real)

    @unittest.skipUnless(sys.platform == "darwin", "pmset")
    def test_every_sample_reads_the_power_source(self):
        self.assertIn(b.Recorder(interval=0.02)._sample_os()["power"], ("AC", "battery"))

    def test_battery_mid_run_is_not_clean(self):
        self.clean_setup()
        r = b.Recorder(interval=0.02, sample=sampler(power="AC"))
        self.assertTrue(r.wait_until_cool(max_wait=0.1, window=0.05))
        n = [0]

        def mid_run():  # on battery for a few samples in the middle, AC again at the end
            n[0] += 1
            return dict(QUIET, t=time.time(), power="battery" if 3 <= n[0] <= 5 else "AC")
        r._sample = mid_run
        with r:
            time.sleep(0.3)
        block = r.result()
        self.assertEqual(b.check(block), [])
        self.assertEqual(block["setup"]["power"], "AC")
        self.assertEqual(block["run"]["power"]["battery_samples"], 3)
        self.assertFalse(block["clean"])
        self.assertTrue(any(x.startswith("on battery during the run (3 of ") for x in block["not_clean"]),
                        block["not_clean"])
        self.assertIn("on battery for about 0 s of the run", b.table(block, "the tool"))

    def test_mains_throughout_stays_clean(self):
        self.clean_setup()
        r = b.Recorder(interval=0.02, sample=sampler(power="AC"))
        r.wait_until_cool(max_wait=0.1, window=0.05)
        with r:
            time.sleep(0.1)
        block = r.result()
        self.assertTrue(block["clean"], block["not_clean"])
        self.assertEqual(block["run"]["power"], {"battery_samples": 0, "battery_s": 0, "unread_samples": 0})
        self.assertIn("on mains power", b.table(block, "the tool"))

    def test_the_gate_waits_on_battery(self):
        self.assertIn("on battery", b.Recorder._cool([dict(QUIET, power="battery")] * 3, []))
        self.assertNotIn("on battery", b.Recorder._cool([dict(QUIET, power="AC")] * 3, []))

    def test_samples_without_the_field_count_nothing(self):
        r = b.Recorder(interval=0.02, sample=sampler())
        self.assertTrue(r.wait_until_cool(max_wait=0.1, window=0.05))
        self.assertEqual(r._summary(r.idle, [], 1)["power"], {"battery_samples": 0, "battery_s": 0,
                                                             "unread_samples": 0})


class GateRule(unittest.TestCase):
    """The gate checks the die temperature it has, and its rule says which (and whether it checked the fans)."""

    def test_a_full_reader_gets_the_full_rule(self):
        self.assertEqual(b.gate_rule([{"die_max_c": 40.0, "fan_max_rpm": 1000.0}]), b.GATE_TEXT)

    def test_an_average_only_reader_is_checked_and_the_rule_says_so(self):
        r = b.Recorder(interval=0.02, sample=sampler(), read_sensors=slow({"die_avg_c": 60.0}))
        self.assertFalse(r.wait_until_cool(max_wait=0.05, window=0.05))
        self.assertIn("die above 45 °C", r.gate["why_not"])
        self.assertTrue(r.gate["rule"].startswith("die average <= 45 °C (the reader gives no hottest-sensor reading), "
                                                  "fans not checked (no reader gave a fan speed), "), r.gate["rule"])
        r = b.Recorder(interval=0.02, sample=sampler(), read_sensors=slow({"die_avg_c": 40.0}))
        self.assertTrue(r.wait_until_cool(max_wait=0.1, window=0.05), r.gate["why_not"])

    def test_the_hottest_sensor_wins_over_the_average(self):
        r = b.Recorder(interval=0.02, sample=sampler(), read_sensors=slow({"die_avg_c": 40.0, "die_max_c": 50.0}))
        self.assertFalse(r.wait_until_cool(max_wait=0.05, window=0.05))
        self.assertIn("die above 45 °C", r.gate["why_not"])

    def test_no_reader_checks_neither_and_says_so(self):
        os.environ.pop("BENCH_CONDITIONS_SENSORS", None)
        r = b.Recorder(interval=0.02, sample=sampler())
        self.assertTrue(r.wait_until_cool(max_wait=0.1, window=0.05))
        self.assertTrue(r.gate["rule"].startswith("die temperature not checked (no reader gave one), fans not checked"))

    def test_the_table_falls_back_to_the_average(self):
        run = dict(BLOCK["run"], die_max_c=b.NOT_RECORDED, die_avg_c={"avg": 40.0, "max": 50.0, "p95": 49.0})
        self.assertIn("| Chip temperature | 40 °C on average, 50 at most (the sensors' average: the reader gives no "
                      "hottest-sensor reading) |", b.table(dict(BLOCK, run=run), "pdfintake"))


MACMON_LINES = [
    {"timestamp": "2000-01-01T00:00:00+00:00", "temp": {"cpu_temp_avg": 40.0, "gpu_temp_avg": 44.0},
     "fans": [{"name": "fan0", "rpm": 0, "max_rpm": 5000}, {"name": "fan1", "rpm": 1100, "max_rpm": 5000}],
     "sys_power": 6.0, "cpu_power": 0.5},
    {"timestamp": "2000-01-01T00:00:01+00:00", "temp": {"cpu_temp_avg": 46.0, "gpu_temp_avg": 42.0},
     "fans": [{"name": "fan0", "rpm": 1200, "max_rpm": 5000}], "sys_power": 8.0},
]
VM_LINE = {"temp": {"cpu_temp_avg": None, "gpu_temp_avg": None}, "fans": [], "sys_power": 0.0}


def fake_macmon(folder: str, lines: list, rc: int = 0) -> str:
    """An executable that prints the given samples the way ``macmon pipe`` does, and records its arguments."""
    path = os.path.join(folder, "macmon")
    with open(path, "w") as f:
        f.write(f"#!{sys.executable}\nimport json, sys\n"
                f"open({os.path.join(folder, 'args.txt')!r}, 'w').write(' '.join(sys.argv[1:]))\n"
                f"for line in {json.dumps([json.dumps(x) for x in lines])}:\n    print(line)\n"
                f"sys.exit({rc})\n")
    os.chmod(path, 0o755)
    return path


class Macmon(unittest.TestCase):
    """The built-in reader for macmon, run against a stand-in that prints made-up samples."""

    def test_reading_maps_the_fields(self):
        text = "\n".join(json.dumps(x) for x in MACMON_LINES)
        # the hotter of CPU and GPU in each sample (44, 46), averaged; the fastest fan; the mean system power
        self.assertEqual(b.macmon_reading(text), {"die_avg_c": 45.0, "fan_max_rpm": 1200.0, "system_w": 7.0})

    def test_what_macmon_has_no_reading_for_is_left_out(self):
        self.assertEqual(b.macmon_reading(json.dumps(VM_LINE)), {})
        fanless = {"temp": {"cpu_temp_avg": 38.0, "gpu_temp_avg": None}, "fans": [], "sys_power": 3.0}
        self.assertEqual(b.macmon_reading(json.dumps(fanless)), {"die_avg_c": 38.0, "system_w": 3.0})
        self.assertEqual(b.macmon_reading("not json\n[1, 2]\n" + json.dumps(MACMON_LINES[1])),
                         {"die_avg_c": 46.0, "fan_max_rpm": 1200.0, "system_w": 8.0})

    def test_command_prints_the_reader_format(self):
        with tempfile.TemporaryDirectory() as d:
            exe = fake_macmon(d, MACMON_LINES)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(b.main(["macmon", "--macmon", exe, "--window", "2"]), 0)
            self.assertEqual(json.loads(out.getvalue()), {"die_avg_c": 45.0, "fan_max_rpm": 1200.0, "system_w": 7.0})
            with open(os.path.join(d, "args.txt")) as f:
                self.assertEqual(f.read(), "pipe -s 2 -i 1000")

    def test_command_without_macmon_or_a_reading(self):
        real = b.macmon_path
        b.macmon_path = lambda: None
        try:
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(b.main(["macmon"]), 2)
            self.assertIn("brew install macmon", err.getvalue())
        finally:
            b.macmon_path = real
        with tempfile.TemporaryDirectory() as d, redirect_stderr(io.StringIO()):
            self.assertEqual(b.main(["macmon", "--macmon", fake_macmon(d, [VM_LINE])]), 1)
            self.assertEqual(b.main(["macmon", "--macmon", fake_macmon(d, MACMON_LINES, rc=1)]), 1)

    def test_wrap_with_the_built_in_reader(self):
        with tempfile.TemporaryDirectory() as d:
            cmd = f"{sys.executable} '{b.__file__}' macmon --macmon '{fake_macmon(d, MACMON_LINES)}' --window 1"
            self.assertEqual(b.Recorder(sensors=cmd).sensors_label, b.MACMON_LABEL)
            out = os.path.join(d, "c.json")
            rc = b.main(["wrap", "--out", out, "--idle", "0.2", "--interval", "0.1", "--sensors", cmd, "--",
                         sys.executable, "-c", "import time; time.sleep(0.3)"])
            with open(out) as f:
                block = json.load(f)
        self.assertEqual(rc, 0)
        self.assertEqual(b.check(block), [])
        self.assertEqual(block["sensors"]["source"], b.MACMON_LABEL)
        self.assertEqual(block["run"]["die_avg_c"]["max"], 45.0)
        self.assertEqual(block["run"]["die_max_c"], b.NOT_RECORDED)
        self.assertEqual(block["run"]["fan_rpm"]["max"], 1200.0)


# who's output as macOS prints it: two accounts logged in at the Mac (fast user switching), one also in Terminal.
WHO = ("alice            console      Jan  1 09:00 \n"
       "bench            console      Jan  1 09:30 \n"
       "bench            ttys000      Jan  1 09:30 \n")


class OtherAccounts(unittest.TestCase):
    """Another account logged in counts against a clean run: a count from who, never a name. Accounts that aren't
    logged in don't count, although macOS keeps a few of their background processes running."""

    def setUp(self):
        self.real_run, self.real_getuid = b._run, b.os.getuid
        self.real_sudo = os.environ.pop("SUDO_USER", None)
        self.who, self.err = WHO, None
        b._run = lambda cmd, timeout=60: (self.who, self.err) if cmd == "/usr/bin/who" else ("", "unexpected")

    def tearDown(self):
        b._run, b.os.getuid = self.real_run, self.real_getuid
        os.environ.pop("SUDO_USER", None)
        if self.real_sudo is not None:
            os.environ["SUDO_USER"] = self.real_sudo

    def test_other_logged_in_accounts_are_counted(self):
        self.assertEqual(b.other_accounts(me="bench"), 1)
        self.assertEqual(b.other_accounts(me="alice"), 1)
        self.assertEqual(b.other_accounts(me="carol"), 2)

    def test_under_sudo_the_account_that_ran_sudo_is_this_one(self):
        b.os.getuid = lambda: 0
        os.environ["SUDO_USER"] = "bench"
        self.assertEqual(b.other_accounts(), 1)

    def test_alone_or_nobody_logged_in(self):
        self.who = "bench            console      Jan  1 09:30 \n"
        self.assertEqual(b.other_accounts(me="bench"), 0)
        self.who = ""
        self.assertEqual(b.other_accounts(me="bench"), 0)

    def test_who_failing_is_none(self):
        self.who, self.err = "", "'/usr/bin/who' exited 1: "
        self.assertIsNone(b.other_accounts(me="bench"))


class Publishing(unittest.TestCase):
    """A published run file shows the date only, a count of busy processes, and nothing of the room (which only a
    block from 0.1.8 or before can hold)."""

    def recorded(self):
        r = b.Recorder(interval=0.02, sample=sampler(others_max_cpu=50.0, busy=["someapp 50%", "otherapp 30%"]))
        r.baseline(0.05)
        with r:
            time.sleep(0.05)
        block = r.result()
        block["sensors"]["last_failure"] = "'%ssomeone/reader' exited 1: no such file" % USERS
        # what 0.1.8 and before wrote when given a room reader
        block["ambient"] = {"start": {"room": "Room A", "temp_c": 25.0, "humidity_pct": 50}, "end": {"temp_c": 25.0}}
        block["ambient_failure"] = "'%ssomeone/room' printed no JSON object" % LINUX_HOME
        return block

    def test_the_private_block_records_everything_and_says_what_cant_be_published(self):
        block = self.recorded()
        self.assertEqual(block["recorder_version"], b.VERSION)
        self.assertRegex(b.VERSION, r"^\d+\.\d+\.\d+$")
        self.assertEqual(b.check(block), [])
        found = [x.split(":")[0] for x in b.private_fields(block)]
        for want in ("start.time", "run.others.busy", "idle_before.others.busy", "ambient",
                     "ambient_failure", "sensors.last_failure"):
            self.assertIn(want, found)
        self.assertTrue(b.check(block, public=True))

    def test_public_reduces_it(self):
        block = self.recorded()
        pub = b.public(block)
        self.assertEqual(pub["start"]["date"], block["start"]["time"][:10])
        self.assertNotIn("time", pub["start"])
        self.assertEqual(pub["run"]["others"]["busy_count"], 2)
        self.assertNotIn("busy", pub["run"]["others"])
        self.assertEqual(pub["run"]["others"]["busy_share"], block["run"]["others"]["busy_share"])
        self.assertNotIn("ambient", pub)                         # a room reading is never published
        self.assertNotIn("ambient_failure", pub)
        self.assertNotIn("last_failure", pub["sensors"])
        self.assertEqual(pub["published"], "reduced")
        self.assertEqual(b.check(pub, public=True), [])
        self.assertEqual(b.public(pub), pub)                      # idempotent
        self.assertIn("time", block["start"])                     # the input is left as it was
        self.assertNotIn("Room A", b.table(pub, "pdfintake"))
        self.assertNotIn("25 °C", b.table(block, "pdfintake"))   # nor the private block's temperature

    def test_an_old_blocks_energy_per_unit_is_worked_out_again(self):
        # hayfind's sf2 record as 0.1.8 wrote it: 2.501 Wh over 5,183 documents, per document rounded to 0.0
        old = dict(self.recorded(), recorder_version="0.1.8", work={"documents": 5183})
        old["run"]["energy"] = {"total_wh": 2.501, "over_idle_wh": 1.2, "per": {"documents": {"total_wh": 0.0,
                                                                                             "over_idle_wh": 0.0}}}
        per = b.public(old)["run"]["energy"]["per"]["documents"]
        self.assertEqual(per, {"total_wh": 0.0004825, "over_idle_wh": 0.0002315})
        self.assertEqual(b.public(b.public(old)), b.public(old))
        self.assertEqual(old["run"]["energy"]["per"]["documents"]["total_wh"], 0.0)   # the input is left as it was
        new = dict(old, recorder_version=b.VERSION)
        self.assertEqual(b.public(new)["run"]["energy"]["per"]["documents"]["total_wh"], 0.0)  # 0.1.9's own: kept

    def test_the_room_is_dropped_in_every_form(self):
        for amb in ({"start": {"room": "Room A"}, "end": None}, {"start": {"temp_c": 25.0}, "end": {}}, b.NOT_RECORDED):
            self.assertNotIn("ambient", b.public(dict(self.recorded(), ambient=amb)))

    def test_check_public_refuses_any_room_reading(self):
        pub = b.public(self.recorded())
        for amb in ({"start": {"temp_c": 25.0}}, b.NOT_RECORDED):
            found = b.check(dict(pub, ambient=amb), public=True)
            self.assertEqual([x.split(":")[0] for x in found], ["ambient"])

    def test_a_home_folder_in_a_label_is_left_for_the_caller(self):
        block = self.recorded()
        block["sensors"]["source"] = "the command '%ssomeone/bin/reader --once'" % USERS
        pub = b.public(block)
        self.assertEqual(b.check(pub, public=True), ["sensors.source: a home folder path"])

    def test_this_code_spells_out_no_home_folder(self):
        for path in (b.__file__, __file__):
            with open(path, encoding="utf-8") as f:
                text = f.read()
            self.assertNotIn(USERS, text, path)
            self.assertNotIn(LINUX_HOME, text, path)

    def test_no_long_run_of_one_character(self):
        # A run of 24 or more dashes is valid URL-safe base64, so a secret scanner decodes it and reports a binary
        # blob it can't read. Section dividers stay short.
        import re
        with open(b.__file__, encoding="utf-8") as f:
            self.assertIsNone(re.search(r"([A-Za-z0-9+/_=-])\1{23,}", f.read()))

    def test_command_line_reduces_a_run_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "run.json")
            with open(path, "w") as f:
                json.dump({"metrics": {"x": 1}, "conditions": self.recorded()}, f)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(b.main(["check", "--public", path]), 1)
                self.assertEqual(b.main(["public", path]), 0)
                self.assertEqual(b.main(["check", "--public", path]), 0)
            self.assertIn("removed start.time", out.getvalue())
            with open(path) as f:
                data = json.load(f)
            self.assertEqual(data["metrics"], {"x": 1})
            self.assertEqual(data["conditions"]["published"], "reduced")
            block = dict(data["conditions"], sensors={"source": "~/reader"})
            with open(path, "w") as f:
                json.dump(block, f)
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                self.assertEqual(b.main(["public", path]), 1)
            self.assertIn("sensors.source: a home folder path", err.getvalue())
            with open(path, "w") as f:
                json.dump({"metrics": {}}, f)
            with redirect_stderr(io.StringIO()):
                self.assertEqual(b.main(["public", path]), 2)


class Interpreters(unittest.TestCase):
    """A busy Python, node or shell is named with its script's file name in the private block, never in a public one."""

    def test_script_name(self):
        for args, want in ((["python3", "-I", "-B", "/a b/c d/build.py", "--flag"], "build.py"),
                           (["Python", "-m", "pkg.mod", "x"], "-m pkg.mod"),
                           (["python3", "-W", "ignore", "s.py"], "s.py"),
                           (["zsh", "-c", "sleep 1"], "-c"),
                           (["node", "-e", "1"], "-e"),
                           (["node", "/srv/app/"], "app"),
                           (["python3"], None), ([], None), (None, None)):
            self.assertEqual(b.script_name(args), want, args)

    def test_a_busy_interpreter_is_named_with_its_script(self):
        rows = TOOL_PS + [(800, 1, 1024, 60.0, "Python"), (801, 1, 1024, 50.0, "zsh"), (802, 1, 1024, 40.0, "Python")]
        argv = {800: ["Python", "/x y/hook.py"], 801: ["zsh", "-c", "loop"], 802: None}
        rss, busy = b.processes(500, rows, also=(600,), argv=argv.get)
        self.assertEqual([n for _, n in busy], ["Python (hook.py)", "zsh (-c)", "Python", "someapp"])

    def test_the_kernel_keeps_an_argument_with_spaces_whole(self):
        import subprocess
        p = subprocess.Popen(["/bin/sh", "-c", "sleep 5; :", "a b/c d.py"])   # ; keeps sh from exec'ing sleep
        try:
            time.sleep(0.2)
            self.assertEqual(b.argv_of(p.pid), ["/bin/sh", "-c", "sleep 5; :", "a b/c d.py"])
        finally:
            p.kill()
            p.wait()
        self.assertIsNone(b.argv_of(p.pid))                    # ended
        self.assertIn("python", b.argv_of(os.getpid())[0].lower())

    def test_a_public_block_never_shows_a_script(self):
        r = b.Recorder(interval=0.02, sample=sampler(others_max_cpu=50.0, busy=["Python (private_tool.py) 50%"]))
        r.baseline(0.05)
        with r:
            time.sleep(0.05)
        block = r.result()
        self.assertEqual(block["run"]["others"]["busy"], ["Python (private_tool.py)"])
        pub = b.public(block)
        self.assertNotIn("private_tool", json.dumps(pub))
        self.assertEqual(pub["run"]["others"]["busy_count"], 1)
        self.assertEqual(b.check(pub, public=True), [])


class Footprint(unittest.TestCase):
    """The tool's memory as Activity Monitor counts it, summed over its processes."""

    def test_this_process_reads_and_another_users_doesnt(self):
        self.assertGreater(b.footprint_gb([os.getpid()]), 0)
        self.assertIsNone(b._footprint_bytes(1))                    # launchd, root's
        self.assertIsNone(b.footprint_gb([1]))

    def test_it_sums_what_it_can_read(self):
        read = {10: 2**30, 11: 2**29, 12: None}.get
        self.assertEqual(b.footprint_gb([10, 11, 12], read=read), 1.5)
        self.assertIsNone(b.footprint_gb([12], read=read))

    def test_the_run_keeps_its_peak(self):
        seq = iter([0.5, 1.25, 0.75])
        r = b.Recorder(interval=0.01, sample=lambda: dict(QUIET, t=time.time(), tool_footprint_gb=next(seq, 0.75)))
        r.idle = []
        with r:
            time.sleep(0.2)
        self.assertEqual(r.result()["run"]["memory"]["tool_peak_footprint_gb"], 1.25)


def window(n, over=None):
    """n quiet samples; over maps a sample index to the fields that differ there."""
    return [dict(QUIET, t=float(i), **(over or {}).get(i, {})) for i in range(n)]


class IdleBursts(unittest.TestCase):
    """A few seconds of daemon work neither holds the start back nor spoils a run; sustained load does both."""

    def test_the_gate_lets_a_short_cpu_burst_through(self):
        # 41 samples, the first ignored (no CPU reading yet): 2 of 40 over 8 % is 5 %, 3 is more
        ok = window(41, {i: {"cpu_pct": 11.2} for i in (10, 11)})
        self.assertEqual(b.Recorder._cool(ok, []), [])
        bad = window(41, {i: {"cpu_pct": 11.2} for i in (10, 11, 12)})
        self.assertEqual(b.Recorder._cool(bad, []), ["CPU above 8 % in 3 of 40 samples (at most 5 % may be)"])

    def test_a_short_burst_still_fails_on_heat(self):
        hot = [{"die_max_c": 40.0}, {"die_max_c": 46.0}]
        self.assertIn("die above 45 °C", b.Recorder._cool(window(41, {10: {"cpu_pct": 30.0}}), hot))

    def test_busy_means_other_processes_together_above_the_idle_limit(self):
        self.assertTrue(b._busy(dict(QUIET, others_pct=b.OTHERS_PCT + 0.1)))
        self.assertFalse(b._busy(dict(QUIET, others_pct=b.OTHERS_PCT, busy=["log 82%"])))   # named, not busy
        self.assertTrue(b._busy({"busy": ["x 30%"]}))                  # a caller's sampler without others_pct
        self.assertFalse(b._busy({"busy": []}))

    def run_with(self, samples):
        it = iter(samples)
        r = b.Recorder(interval=0.01, sample=lambda: dict(next(it, samples[-1]), t=time.time()))
        r.idle = window(5)
        with r:
            time.sleep(0.4)
        return r.result()

    def test_a_named_process_under_the_limit_leaves_the_run_clean(self):
        block = self.run_with(window(30, {i: {"others_max_cpu": 82.0, "busy": ["log 82%"]} for i in range(30)}))
        self.assertEqual(block["run"]["others"]["busy"], ["log"])
        self.assertEqual(block["run"]["others"]["busy_share"], 0.0)
        self.assertFalse(any(x.startswith("other processes busy") for x in block["not_clean"]), block["not_clean"])
        self.assertIn("more than 8 % of the Mac's CPU", block["run"]["others"]["rule"])
        self.assertEqual(block["run"]["others"]["total_pct"]["max"], 1.0)

    def test_other_processes_together_over_the_limit_spoil_the_run(self):
        block = self.run_with([dict(QUIET, t=0.0, others_pct=12.0)])
        self.assertEqual(block["run"]["others"]["busy_share"], 1.0)
        self.assertTrue(any(x.startswith("other processes busy in 100 % of samples (together above 8 %")
                            for x in block["not_clean"]), block["not_clean"])
        self.assertEqual(b.check(b.public(block), public=True), [])

    def test_others_pct_sums_every_other_process_over_the_cores(self):
        self.assertEqual(b.others_pct(500, TOOL_PS, cores=4), 58.8)          # server 140 + worker 60 + someapp 35
        self.assertEqual(b.others_pct(500, TOOL_PS, also=(600,), cores=4), 8.8)
        me = [(os.getpid(), 1, 1024, 90.0, "Python"), (9, 1, 1024, 90.0, "ps")]
        self.assertEqual(b.others_pct(500, TOOL_PS + me, also=(600,), cores=4), 8.8)   # the recorder and its ps
        self.assertIsNone(b.others_pct(500, []))


class Source(unittest.TestCase):
    def test_no_name_is_defined_twice(self):
        # A second def silently replaces the first: 0.1.9's page formatter once took the sensor parser's name.
        import ast
        with open(b.__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        seen, twice = set(), []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name in seen:
                    twice.append(node.name)
                seen.add(node.name)
        self.assertEqual(twice, [])


class Anywhere(unittest.TestCase):
    """What a tool runs where it only reads and draws a block, Windows included: CI runs this class there."""

    def test_the_module_imports_without_the_unix_only_modules(self):
        # 0.1.3 to 0.1.9 imported pwd at the top, so a tool's Windows CI couldn't load the module at all
        code = ("import sys\n"
                "for m in ('pwd', 'grp', 'fcntl', 'termios', 'resource'):\n"
                "    sys.modules[m] = None\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "import bench_conditions as b\n"
                "print(b.other_accounts())\n")
        out = subprocess.run([sys.executable, "-I", "-c", code, os.path.dirname(os.path.abspath(b.__file__))],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "None")

    def test_a_published_block_is_read_and_drawn(self):
        pub = b.public(BLOCK)
        self.assertEqual(b.public(pub), pub)
        self.assertIsInstance(b.check(pub, public=True), list)
        t = b.table(pub, "pdfintake", ("pages", 100, "100 pages"))
        self.assertIn("| The Mac |", t)
        self.assertIn("pdfintake's peak memory", t)


if __name__ == "__main__":
    unittest.main()
