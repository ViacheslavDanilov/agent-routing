"""Tests for the quota-routing plugin. Run: python3 -I -m unittest discover -s tests -v

The vendor CLIs are replaced by tests/fakes/{codex,agy}; nothing here spends real quota.
"""

import importlib.util
import io
import json
import shutil
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

from quota_routing import cli, delegate, policy, sensors, store  # noqa: E402

REAL_SPAWN = cli._spawn_refresh
FIX = ROOT / "tests" / "fixtures"
FAKES = ROOT / "tests" / "fakes"
DAY = 86400


class Isolated(unittest.TestCase):
    """Each test gets its own state dir and config, and only the fake CLIs on PATH."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        env = {
            "AGENT_QUOTA_HOME": str(self.dir / "state"),
            "AGENT_QUOTA_CONFIG": str(self.dir / "config.json"),
            "PATH": f"{FAKES}:/usr/bin:/bin",
            "CODEX_HOME": str(self.dir / "codex-home"),
        }
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        os.environ.pop("AGENT_QUOTA_HINT", None)
        for k in [k for k in os.environ if k.startswith("AGENT_QUOTA_FAKE_")]:
            del os.environ[k]
        self.cfg = policy.load_config()
        spawn = mock.patch.object(cli, "_spawn_refresh")
        self.spawned = spawn.start()
        self.addCleanup(spawn.stop)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def window(self, name, used, resets_in, length=None):
        length = length or (sensors.FIVE_HOURS if name == "5h" else sensors.SEVEN_DAYS)
        return {"name": name, "used": used, "resets_at": time.time() + resets_in, "length": length}

    def reading(self, pool, windows, status="ok", flags=None):
        return {"pool": pool, "status": status, "observed_at": int(time.time()), "reason": None,
                "flags": flags or {}, "windows": windows}


# --- parsing the vendors' reports ----------------------------------------------------------------


class ParseAgy(Isolated):
    def test_real_output(self):
        data = json.loads((FIX / "agy_usage.json").read_text())
        now = 1797200000  # 2026-12-13, before every reset in the fixture
        out = sensors.parse_agy(data, now)
        self.assertEqual(set(out), {"agy-gemini", "agy-claude"})
        week = {w["name"]: w for w in out["agy-claude"]["windows"]}["7d"]
        self.assertAlmostEqual(week["used"], 4.3, delta=0.5)
        self.assertEqual(week["length"], sensors.SEVEN_DAYS)

    def test_missing_reset_on_a_used_bucket_is_unknown(self):
        data = json.loads((FIX / "agy_usage.json").read_text())
        b = data["command"]["data"]["groups"][0]["buckets"][0]
        b["remaining_fraction"] = 0.5
        b.pop("reset_time")
        with self.assertRaises(ValueError):
            sensors.parse_agy(data, 1797200000)

    def test_missing_reset_on_an_idle_bucket_is_fine(self):
        data = json.loads((FIX / "agy_usage.json").read_text())
        b = data["command"]["data"]["groups"][0]["buckets"][1]
        b["remaining_fraction"] = 0.99
        b.pop("reset_time")
        out = sensors.parse_agy(data, 1797200000)
        self.assertIsNone({w["name"]: w for w in out["agy-gemini"]["windows"]}["5h"]["resets_at"])

    def test_missing_bucket_is_unknown(self):
        data = json.loads((FIX / "agy_usage.json").read_text())
        data["command"]["data"]["groups"][0]["buckets"].pop()
        with self.assertRaises(ValueError):
            sensors.parse_agy(data, 1797200000)

    def test_wrong_types_fail_closed(self):
        for bad in ({}, {"command": None}, {"command": {"data": {"groups": ["x"]}}},
                    {"command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [1]}]}}}):
            bad = dict(bad, status="SUCCESS") if isinstance(bad, dict) else bad
            with mock.patch.object(sensors, "run_cmd", return_value=(0, json.dumps(bad), "")):
                out = sensors.read_agy()
            self.assertEqual({r["status"] for r in out.values()}, {"unknown"}, bad)

    def test_cli_failure_makes_both_pools_unknown(self):
        os.environ["AGENT_QUOTA_FAKE_AGY_USAGE"] = "fail"
        out = sensors.read_agy()
        self.assertEqual({r["status"] for r in out.values()}, {"unknown"})

    def test_missing_cli(self):
        os.environ["PATH"] = "/usr/bin:/bin"
        out = sensors.read_agy()
        self.assertEqual({r["status"] for r in out.values()}, {"missing"})


class ParseCodex(Isolated):
    def test_real_output(self):
        result = json.loads((FIX / "codex_ratelimits.json").read_text())["result"]
        windows, flags = sensors.parse_codex(result, now=1797160000)
        names = {w["name"] for w in windows}
        self.assertEqual(names, {"5h", "7d"})
        self.assertEqual(flags["plan"], "plus")
        self.assertTrue(flags["ordinary_usage_allowed"])

    def test_usage_without_reset_is_rejected(self):
        result = json.loads((FIX / "codex_ratelimits.json").read_text())["result"]
        result["rateLimits"]["secondary"]["resetsAt"] = None
        with self.assertRaises(ValueError):
            sensors.parse_codex(result, now=1797160000)

    def test_rolled_over_window_reads_zero(self):
        result = json.loads((FIX / "codex_ratelimits.json").read_text())["result"]
        later = result["rateLimits"]["secondary"]["resetsAt"] + 10
        windows, _ = sensors.parse_codex(result, now=later)
        self.assertTrue(all(w["used"] == 0 for w in windows))

    def test_fake_app_server(self):
        os.environ["AGENT_QUOTA_FAKE_CODEX_USED"] = "40,20"
        r = sensors.read_codex(timeout=10)
        self.assertEqual(r["status"], "ok", r)
        self.assertEqual({w["name"]: w["used"] for w in r["windows"]}, {"5h": 40, "7d": 20})

    def test_signed_out_is_unknown(self):
        os.environ["AGENT_QUOTA_FAKE_CODEX_RPC"] = "error"
        r = sensors.read_codex(timeout=10)
        self.assertEqual(r["status"], "unknown")
        self.assertIn("not logged in", r["reason"])

    def test_null_result_and_server_requests_are_unknown_not_a_crash(self):
        os.environ["AGENT_QUOTA_FAKE_CODEX_RPC"] = "null"
        self.assertEqual(sensors.read_codex(timeout=10)["status"], "unknown")
        os.environ["AGENT_QUOTA_FAKE_CODEX_RPC"] = "error_string"
        r = sensors.read_codex(timeout=10)
        self.assertEqual(r["status"], "unknown")
        self.assertIn("boom", r["reason"])

    def test_wrong_types_fail_closed(self):
        for bad in (None, [], {"rateLimits": []}, {"rateLimits": {"primary": "x"}}):
            with mock.patch.object(sensors, "_codex_exchange", return_value=bad):
                self.assertEqual(sensors.read_codex()["status"], "unknown", bad)

    def test_hang_times_out(self):
        os.environ["AGENT_QUOTA_FAKE_CODEX_RPC"] = "hang"
        started = time.monotonic()
        r = sensors.read_codex(timeout=2)
        self.assertEqual(r["status"], "unknown")
        self.assertLess(time.monotonic() - started, 8)


class ClaudeSnapshot(Isolated):
    def statusline(self, five, week, resets_in=3 * DAY):
        now = int(time.time())
        return json.dumps({"rate_limits": {
            "five_hour": {"used_percentage": five, "resets_at": now + 3600},
            "seven_day": {"used_percentage": week, "resets_at": now + resets_in},
        }})

    def test_no_snapshot_is_unknown(self):
        self.assertEqual(sensors.read_claude(1800)["status"], "unknown")

    def test_record_and_read(self):
        self.assertTrue(sensors.record_claude(self.statusline(12, 55)))
        r = sensors.read_claude(1800)
        self.assertEqual(r["status"], "ok")
        self.assertEqual({w["name"]: w["used"] for w in r["windows"]}, {"5h": 12, "7d": 55})

    def read_weekly_snapshot(self, used, resets_at, now):
        payload = {"rate_limits": {"seven_day": {"used_percentage": used, "resets_at": resets_at}}}
        self.assertTrue(sensors.record_claude(json.dumps(payload), now=now))
        reading = sensors.read_claude(1800, now=now)
        self.assertEqual(reading["status"], "ok")
        window, = reading["windows"]
        return window["used"], window["resets_at"]

    def test_lower_usage_in_the_same_window_keeps_the_higher_value(self):
        now = int(time.time())
        reset = now + 3 * DAY
        self.read_weekly_snapshot(61, reset, now)
        memory_path = store.state_dir() / "claude-windows.json"
        remembered = store.read_json(memory_path)

        self.assertEqual(self.read_weekly_snapshot(50, reset, now + 60), (61, reset))
        self.assertEqual(store.read_json(memory_path), remembered)

    def test_snapshot_from_an_earlier_window_keeps_the_active_later_window(self):
        now = int(time.time())
        reset = now + 3 * DAY
        self.read_weekly_snapshot(20, reset, now)

        self.assertEqual(self.read_weekly_snapshot(80, reset - 7 * DAY, now + 60), (20, reset))

    def test_real_reset_accepts_lower_usage(self):
        now = int(time.time())
        reset = now + 60
        self.read_weekly_snapshot(61, reset, now)

        next_reset = reset + 7 * DAY
        self.assertEqual(self.read_weekly_snapshot(5, next_reset, reset + 10), (5, next_reset))

    def test_expired_memory_accepts_a_nearby_later_reset(self):
        memory_path = store.state_dir() / "claude-windows.json"
        store.write_json(memory_path, {"5h": {"used": 80, "resets_at": 10000, "at": 9900}})
        entry = {"used_percentage": 50, "resets_at": 10200}
        sensors.record_claude(json.dumps({"rate_limits": {"five_hour": entry}}), now=10010)

        window, = sensors.read_claude(1800, now=10010)["windows"]
        self.assertEqual((window["used"], window["resets_at"]), (50, 10200))
        self.assertEqual(store.read_json(memory_path), {"5h": {"used": 50, "resets_at": 10200, "at": 10010}})

    def test_lower_usage_without_a_reset_keeps_the_live_window(self):
        now = 10000
        reset = now + 3 * DAY
        self.read_weekly_snapshot(61, reset, now)
        memory_path = store.state_dir() / "claude-windows.json"
        remembered = store.read_json(memory_path)

        for reset_field in ({}, {"resets_at": None}):
            with self.subTest(reset_field=reset_field):
                entry = {"used_percentage": 50, **reset_field}
                sensors.record_claude(json.dumps({"rate_limits": {"seven_day": entry}}), now=now + 60)

                window, = sensors.read_claude(1800, now=now + 60)["windows"]
                self.assertEqual((window["used"], window["resets_at"]), (61, reset))
                self.assertEqual(store.read_json(memory_path), remembered)

    def test_out_of_range_usage_is_never_saved(self):
        now = 10000
        memory_path = store.state_dir() / "claude-windows.json"
        valid = {"used_percentage": 55, "resets_at": now + 3 * DAY}
        for used in (-1, 101):
            with self.subTest(used=used):
                full = {"rate_limits": {"five_hour": {"used_percentage": used, "resets_at": now + 3600},
                                        "seven_day": valid}}
                sensors.record_claude(json.dumps(full), now=now)
                sensors.read_claude(1800, now=now)

                self.assertEqual(store.read_json(memory_path),
                                 {"7d": {"used": 55, "resets_at": now + 3 * DAY, "at": now}})

    def test_invalid_remembered_entry_leaves_the_other_window_usable(self):
        now = 10000
        memory_path = store.state_dir() / "claude-windows.json"
        weekly = {"used": 80, "resets_at": now + 3 * DAY, "at": now + 120}
        invalid_entries = (
            {**weekly, "used": 101},
            {**weekly, "used": "x"},
            {**weekly, "resets_at": "x"},
            {**weekly, "at": "x"},
            *({key: value for key, value in weekly.items() if key != missing} for missing in weekly),
        )
        five_hour = {"used_percentage": 40, "resets_at": now + 3600}
        full = {"rate_limits": {"five_hour": five_hour,
                                "seven_day": {"used_percentage": 55, "resets_at": now + 3 * DAY}}}
        stale = {"rate_limits": {"five_hour": {**five_hour, "used_percentage": 10}}}
        for entry in invalid_entries:
            with self.subTest(entry=entry):
                store.write_json(memory_path, {"7d": entry})
                sensors.record_claude(json.dumps(full), now=now)
                sensors.read_claude(1800, now=now)
                sensors.record_claude(json.dumps(stale), now=now + 60)

                reading = sensors.read_claude(1800, now=now + 60)
                self.assertEqual({w["name"]: w["used"] for w in reading["windows"]}, {"5h": 40, "7d": 55})

    def test_an_older_timestamp_can_still_replace_memory_with_fresher_usage(self):
        now = 10000
        reset = now + 3 * DAY
        memory_path = store.state_dir() / "claude-windows.json"
        for used, next_reset in ((5, reset + 7 * DAY), (70, reset + 600), (65, reset - 600)):
            with self.subTest(used=used, next_reset=next_reset):
                store.write_json(memory_path, {"7d": {"used": 61, "resets_at": reset, "at": now}})
                self.assertEqual(self.read_weekly_snapshot(used, next_reset, now - 60), (used, next_reset))
                self.assertEqual(store.read_json(memory_path),
                                 {"7d": {"used": used, "resets_at": next_reset, "at": now - 60}})

        store.write_json(memory_path, {"7d": {"used": 61, "resets_at": reset, "at": now}})
        remembered = store.read_json(memory_path)
        self.assertEqual(self.read_weekly_snapshot(50, reset, now - 60), (61, reset))
        self.assertEqual(store.read_json(memory_path), remembered)

    def test_reset_time_jitter_counts_as_the_same_window(self):
        now = int(time.time())
        reset = now + 3 * DAY
        self.read_weekly_snapshot(61, reset, now)

        for jitter in (599, 600):
            with self.subTest(jitter=jitter):
                self.assertEqual(self.read_weekly_snapshot(50, reset + jitter, now + 60), (61, reset))

    def test_input_without_rate_limits_keeps_the_old_snapshot(self):
        sensors.record_claude(self.statusline(12, 55))
        self.assertFalse(sensors.record_claude('{"model": {}}'))
        self.assertFalse(sensors.record_claude("not json"))
        self.assertEqual(sensors.read_claude(1800)["status"], "ok")

    def test_old_snapshot_is_stale_but_keeps_numbers(self):
        sensors.record_claude(self.statusline(12, 55), now=time.time() - 7200)
        r = sensors.read_claude(1800)
        self.assertEqual(r["status"], "stale")
        self.assertEqual(len(r["windows"]), 2)

    def test_statusline_snippet_in_record_claude_cli(self):
        proc = subprocess.run([sys.executable, "-I", str(ROOT / "bin" / "agent-quota"), "record-claude"],
                              input=self.statusline(1, 2), text=True, capture_output=True, env=os.environ)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sensors.read_claude(1800)["status"], "ok")


# --- states ------------------------------------------------------------------------------------


    def test_an_unwritable_state_dir_still_gives_a_reading(self):
        now = time.time()
        full = {"rate_limits": {"five_hour": {"used_percentage": 26, "resets_at": now + 3600}}}
        sensors.record_claude(json.dumps(full), now=now)
        with mock.patch.object(store, "write_json", side_effect=OSError("read-only")):
            self.assertEqual(sensors.read_claude(1800, now=now)["status"], "ok")

    def test_a_failed_memory_write_still_rejects_a_stale_value(self):
        now = int(time.time())
        reset = now + 3 * DAY
        self.read_weekly_snapshot(61, reset, now)
        full = {"rate_limits": {"five_hour": {"used_percentage": 26, "resets_at": now + 3600},
                                "seven_day": {"used_percentage": 50, "resets_at": reset}}}
        sensors.record_claude(json.dumps(full), now=now + 60)

        with mock.patch.object(store, "write_json", side_effect=OSError("read-only")) as write:
            reading = sensors.read_claude(1800, now=now + 60)
        write.assert_called_once()
        self.assertEqual(reading["status"], "ok")
        self.assertEqual({w["name"]: w["used"] for w in reading["windows"]}, {"5h": 26, "7d": 61})

    def test_a_higher_value_without_a_reset_keeps_the_remembered_reset(self):
        now = int(time.time())
        reset = now + 3 * DAY
        self.read_weekly_snapshot(61, reset, now)
        nulled = {"rate_limits": {"seven_day": {"used_percentage": 65, "resets_at": None}}}
        sensors.record_claude(json.dumps(nulled), now=now + 30)
        sensors.read_claude(1800, now=now + 30)
        self.read_weekly_snapshot(50, reset, now + 60)
        reading = sensors.read_claude(1800, now=now + 60)
        week = {w["name"]: w for w in reading["windows"]}["7d"]
        self.assertEqual((week["used"], week["resets_at"]), (65, reset))

    def test_an_older_equal_reading_does_not_age_the_memory(self):
        now = 10000
        reset = now + 3 * DAY
        memory_path = store.state_dir() / "claude-windows.json"
        store.write_json(memory_path, {"7d": {"used": 61, "resets_at": reset, "at": now}})
        self.read_weekly_snapshot(61, reset, now - 600)
        self.assertEqual(store.read_json(memory_path)["7d"]["at"], now)

    def test_a_jittered_past_reset_does_not_roll_a_live_window_over(self):
        now = 10000
        memory_path = store.state_dir() / "claude-windows.json"
        store.write_json(memory_path, {"5h": {"used": 80, "resets_at": now + 200, "at": now - 10}})
        payload = {"rate_limits": {"five_hour": {"used_percentage": 85, "resets_at": now - 10}}}
        sensors.record_claude(json.dumps(payload), now=now)
        window, = sensors.read_claude(1800, now=now)["windows"]
        self.assertEqual((window["used"], window["resets_at"]), (85, now + 200))

    def test_a_partial_snapshot_keeps_the_window_seen_earlier(self):
        now = time.time()
        full = {"rate_limits": {"five_hour": {"used_percentage": 26, "resets_at": now + 3600},
                                "seven_day": {"used_percentage": 56, "resets_at": now + 86400}}}
        self.assertTrue(sensors.record_claude(json.dumps(full), now=now))
        names = [w["name"] for w in sensors.read_claude(1800, now=now)["windows"]]
        self.assertEqual(names, ["5h", "7d"])
        partial = {"rate_limits": {"seven_day": {"used_percentage": 57, "resets_at": now + 86400}}}
        self.assertTrue(sensors.record_claude(json.dumps(partial), now=now + 60))
        windows = {w["name"]: w for w in sensors.read_claude(1800, now=now + 60)["windows"]}
        self.assertEqual(windows["5h"]["used"], 26)
        self.assertEqual(windows["7d"]["used"], 57)
        # A higher value with no reset updates the live window and keeps its reset, so the older
        # value never comes back.
        nulled = {"rate_limits": {"five_hour": {"used_percentage": 70, "resets_at": None},
                                  "seven_day": {"used_percentage": 57, "resets_at": now + 86400}}}
        sensors.record_claude(json.dumps(nulled), now=now + 90)
        sensors.read_claude(1800, now=now + 90)
        sensors.record_claude(json.dumps(partial), now=now + 100)
        windows = {w["name"]: w for w in sensors.read_claude(1800, now=now + 100)["windows"]}
        self.assertEqual((windows["5h"]["used"], windows["5h"]["resets_at"]), (70, now + 3600))
        # Memory older than max_age is not used.
        windows = {w["name"] for w in sensors.read_claude(30, now=now + 140)["windows"]}
        self.assertNotIn("5h", windows)
        # Once the remembered window has reset, it is no longer reported.
        windows = {w["name"] for w in sensors.read_claude(10 ** 6, now=now + 7200)["windows"]}
        self.assertNotIn("5h", windows)

class States(Isolated):
    def state(self, pool, windows, **kw):
        return policy.pool_state(self.reading(pool, windows, **kw), self.cfg, {})[0]

    def test_owner_example_claude_55_percent_after_two_days_is_economy(self):
        # 2 of 7 days gone, 55% used: on pace for ~190% by the reset.
        self.assertEqual(self.state("claude", [self.window("5h", 10, 3600), self.window("7d", 55, 5 * DAY)]),
                         "economy")

    def test_fresh_reset_with_little_use_is_surplus(self):
        self.assertEqual(self.state("codex", [self.window("5h", 1, 3600), self.window("7d", 8, 5.5 * DAY)]),
                         "surplus")

    def test_early_spike_is_not_treated_as_runaway(self):
        # 6 hours into the week, 10% used: raw pace says 280%, the floor keeps it at 40%.
        self.assertEqual(self.state("codex", [self.window("7d", 10, 7 * DAY - 6 * 3600)]), "surplus")

    def test_on_pace_is_normal(self):
        self.assertEqual(self.state("codex", [self.window("5h", 20, 3600), self.window("7d", 45, 3.5 * DAY)]),
                         "normal")

    def test_orchestrator_turns_economy_earlier(self):
        w = [self.window("5h", 72, 3600), self.window("7d", 30, 4 * DAY)]
        self.assertEqual(self.state("claude", w), "economy")
        self.assertEqual(self.state("codex", w), "normal")

    def test_orchestrator_critical(self):
        self.assertEqual(self.state("claude", [self.window("5h", 91, 3600), self.window("7d", 50, 4 * DAY)]),
                         "critical")

    def test_exhausted_by_numbers_and_by_vendor_flag(self):
        self.assertEqual(self.state("codex", [self.window("5h", 99, 3600)]), "exhausted")
        self.assertEqual(self.state("codex", [self.window("5h", 10, 3600)], flags={"ordinary_usage_allowed": False}),
                         "exhausted")

    def test_mark_wins(self):
        r = self.reading("codex", [self.window("7d", 1, 5 * DAY)])
        marks = {"codex": {"until": time.time() + 600, "reason": "test", "set_at": time.time() + 1}}
        self.assertEqual(policy.pool_state(r, self.cfg, marks)[0], "exhausted")

    def test_unknown_and_missing_are_unavailable(self):
        self.assertEqual(self.state("codex", [], status="unknown"), "unavailable")
        self.assertEqual(self.state("codex", [], status="missing"), "unavailable")

    def test_fresh_reading_after_a_mark_clears_it(self):
        r = self.reading("codex", [self.window("5h", 5, 3600), self.window("7d", 10, 5 * DAY)])
        mark = {"until": time.time() + 3600, "reason": "x", "set_at": r["observed_at"] - 60}
        self.assertEqual(policy.pool_state(r, self.cfg, {"codex": mark})[0], "surplus")
        mark["set_at"] = r["observed_at"] + 1  # the reading predates the mark
        self.assertEqual(policy.pool_state(r, self.cfg, {"codex": mark})[0], "exhausted")
        r["status"] = "stale"
        mark["set_at"] = 0
        self.assertEqual(policy.pool_state(r, self.cfg, {"codex": mark})[0], "exhausted")

    def test_error_marks_are_not_cleared_by_a_clean_reading(self):
        r = self.reading("codex", [self.window("5h", 5, 3600), self.window("7d", 10, 5 * DAY)])
        mark = {"until": time.time() + 1800, "reason": "x", "set_at": r["observed_at"] - 60, "source": "error"}
        self.assertEqual(policy.pool_state(r, self.cfg, {"codex": mark})[0], "exhausted")

    def test_one_rolled_window_keeps_the_limit_flags(self):
        past = time.time() - 60
        r = self.reading("codex", [{"name": "5h", "used": 50, "resets_at": past, "length": sensors.FIVE_HOURS},
                                   self.window("7d", 96, 3 * DAY)],
                         flags={"limit_reached": "secondary", "spend_control_reached": True})
        store.write_json(sensors.readings_path(), {"at": int(time.time()), "readings": {"codex": r}})
        got = sensors.collect(1800, cached_only=True)["codex"]
        self.assertEqual(policy.pool_state(got, self.cfg, {})[0], "exhausted")

    def test_usage_without_reset_has_no_pace(self):
        w = {"name": "7d", "used": 30, "resets_at": None, "length": sensors.SEVEN_DAYS}
        self.assertIsNone(policy.projected(w, time.time(), 0.25))
        self.assertEqual(self.state("claude", [w]), "normal")

    def test_rolled_over_cache_drops_stale_limit_flags(self):
        past = time.time() - 60
        r = self.reading("codex", [{"name": "5h", "used": 100, "resets_at": past, "length": sensors.FIVE_HOURS}],
                         flags={"ordinary_usage_allowed": False, "limit_reached": "primary"})
        store.write_json(sensors.readings_path(), {"at": int(time.time()), "readings": {"codex": r}})
        got = sensors.collect(1800, cached_only=True)["codex"]
        self.assertNotEqual(policy.pool_state(got, self.cfg, {})[0], "exhausted")

    def test_disabled_in_config(self):
        cfg = dict(self.cfg, disabled=["codex"])
        r = self.reading("codex", [self.window("7d", 1, 5 * DAY)])
        self.assertEqual(policy.pool_state(r, cfg, {})[0], "unavailable")

    def test_stale_reading_never_reads_as_surplus(self):
        self.assertEqual(self.state("codex", [self.window("7d", 1, 5 * DAY)], status="stale"), "normal")

    def test_pool_state_reasons_have_plain_twins(self):
        readings = [self.window("5h", 16, 3600), self.window("7d", 80, 1.75 * DAY)]
        economy = self.reading("claude", readings)
        surplus = self.reading("claude", [self.window("7d", 16, 1.75 * DAY)])
        normal = self.reading("claude", [self.window("7d", 65, 1.75 * DAY)])
        critical = self.reading("claude", [self.window("5h", 91, 3600)])
        full = self.reading("claude", [self.window("5h", 98, 3600)])
        flagged = dict(normal, flags={"limit_reached": True})
        mark = {"claude": {"until": time.time() + 42 * 60, "source": "error", "reason": "limit at 100%"}}
        stale = dict(normal, status="stale", reason="snapshot 42 min old")
        unknown = self.reading("claude", [], status="unknown")
        disabled = dict(self.cfg, disabled=["claude"])
        cases = [
            ("surplus", surplus, self.cfg, {}, "surplus", ["weekly use is behind pace"]),
            ("normal", normal, self.cfg, {}, "normal", []),
            ("economy", economy, self.cfg, {}, "economy", ["weekly use is ahead of pace"]),
            ("critical", critical, self.cfg, {}, "critical", ["the orchestrator is close to its limit"]),
            ("number", full, self.cfg, {}, "exhausted", ["a window is full"]),
            ("flag", flagged, self.cfg, {}, "exhausted", ["vendor reports the limit reached"]),
            ("mark", normal, self.cfg, mark, "exhausted", ["hit its limit, retry after the reset"]),
            ("stale", stale, self.cfg, {}, "normal", ["stale"]),
            ("unavailable", unknown, self.cfg, {}, "unavailable", ["unknown"]),
            ("sensor percent", dict(unknown, reason="vendor reports 98% usage"), self.cfg, {},
             "unavailable", ["vendor reports usage"]),
            ("sensor text", dict(unknown, reason="signed out"), self.cfg, {}, "unavailable", ["signed out"]),
            ("disabled", normal, disabled, {}, "unavailable", ["disabled in config"]),
        ]
        for label, reading, cfg, marks, expected_state, expected_reasons in cases:
            with self.subTest(case=label):
                state, reasons = policy.pool_state(reading, cfg, marks)
                self.assertEqual(state, expected_state)
                self.assertEqual([r.plain for r in reasons], expected_reasons)
                for reason in reasons:
                    self.assertIsInstance(reason, str)
                    self.assertNotIn("%", reason.plain)
                    self.assertNotRegex(reason.plain, r"\d+\s*min")

    def test_user_config_merges_over_defaults(self):
        Path(os.environ["AGENT_QUOTA_CONFIG"]).write_text(json.dumps(
            {"thresholds": {"surplus": {"weekly_projected": 10}}}))
        cfg = policy.load_config()
        self.assertEqual(cfg["thresholds"]["surplus"]["weekly_projected"], 10)
        self.assertEqual(cfg["thresholds"]["surplus"]["five_hour_used"], 50)

    def test_marks_expire(self):
        store.set_mark("codex", time.time() + 60, "x")
        self.assertIn("codex", store.active_marks())
        self.assertNotIn("codex", store.active_marks(now=time.time() + 120))
        self.assertTrue(store.clear_mark("codex"))


class Routes(Isolated):
    def st(self, claude, codex="normal", gemini="normal", agy_claude="normal"):
        return {"claude": (claude, []), "codex": (codex, []), "agy-gemini": (gemini, []),
                "agy-claude": (agy_claude, [])}

    def test_economy_sends_implementation_to_the_pool_with_most_headroom(self):
        r = policy.route(self.st("economy", codex="normal", gemini="surplus"), self.cfg)
        self.assertIn("delegate agy implement", r["implement"])
        r = policy.route(self.st("economy", codex="surplus", gemini="surplus"), self.cfg)
        self.assertIn("delegate codex implement", r["implement"])

    def test_lapsed_codex_falls_to_gemini(self):
        r = policy.route(self.st("economy", codex="unavailable"), self.cfg)
        self.assertIn("agy implement", r["implement"])
        self.assertIn("agy review", r["bug_hunt"])

    def test_nothing_usable_keeps_work_in_the_session(self):
        r = policy.route(self.st("economy", codex="unavailable", gemini="exhausted"), self.cfg)
        self.assertIn("the session", r["implement"])
        self.assertIn("/code-review", r["bug_hunt"])
        self.assertIn("not run", r["second_opinion"])

    def test_surplus_raises_effort(self):
        r = policy.route(self.st("surplus"), self.cfg)
        self.assertIn("xhigh", r["review"])

    def test_critical_uses_the_claude_reserve_for_taste(self):
        r = policy.route(self.st("critical"), self.cfg)
        self.assertIn("claude-sonnet", r["taste"])
        r = policy.route(self.st("critical", agy_claude="exhausted"), self.cfg)
        self.assertIn("pause", r["taste"])

    def test_critical_without_codex_plans_and_reviews_elsewhere(self):
        r = policy.route(self.st("critical", codex="unavailable"), self.cfg)
        self.assertNotIn("codex", r["plan"])
        self.assertIn("agy review", r["review"])
        r = policy.route(self.st("critical", codex="unavailable", gemini="exhausted"), self.cfg)
        self.assertIn("reviewer on Sonnet", r["review"])

    def test_corrupt_cache_reads_unknown(self):
        store.write_json(sensors.readings_path(), {"at": int(time.time()), "readings": {
            "codex": {"pool": "codex", "status": "ok", "observed_at": int(time.time()),
                      "windows": [{"name": "5h", "used": "lots"}]}}})
        self.assertEqual(sensors.collect(1800, cached_only=True)["codex"]["status"], "unknown")

    def test_review_commands_are_runnable_as_printed(self):
        for orch in ("economy", "critical"):
            r = policy.route(self.st(orch, codex="surplus"), self.cfg)
            for kind in ("review", "bug_hunt", "second_opinion"):
                self.assertNotIn("codex review <base>", r[kind])
            self.assertIn("codex review --base <base>", r["bug_hunt"])

    def test_external_review_never_replaces_a_high_risk_claude_review(self):
        r = policy.route(self.st("critical", codex="surplus"), self.cfg)
        self.assertIn("high-risk path", r["review"])
        self.assertIn("hold the merge", r["review"])

    def test_routes_list_the_fallback_chain(self):
        r = policy.route(self.st("economy", codex="surplus", gemini="normal"), self.cfg)
        self.assertLess(r["implement"].index("codex implement"), r["implement"].index("agy implement"))
        self.assertTrue(r["implement"].endswith("the session (Claude)"))

    def test_exhausted_claude_is_never_prescribed(self):
        r = policy.route(self.st("exhausted", codex="unavailable", gemini="unavailable"), self.cfg)
        for kind in ("plan", "review"):
            self.assertNotIn("Opus", r[kind])
            self.assertNotIn("Sonnet", r[kind])
            self.assertIn("stop", r[kind])

    def test_unknown_orchestrator_keeps_the_table(self):
        r = policy.route(self.st("unavailable"), self.cfg)
        self.assertIn("project table", r["implement"])


# --- the hint and hook -------------------------------------------------------------------------


class Hint(Isolated):
    def economy_snapshot(self):
        readings = {
            "claude": self.reading("claude", [self.window("5h", 16, 3600), self.window("7d", 80, 1.75 * DAY)]),
            "codex": self.reading("codex", [self.window("5h", 8, 3600), self.window("7d", 16, 1.75 * DAY)]),
            "agy-gemini": self.reading("agy-gemini", [self.window("5h", 20, 3600),
                                                     self.window("7d", 65, 1.75 * DAY)]),
            "agy-claude": dict(self.reading("agy-claude", [], status="unknown"), reason="pool not in agy usage"),
        }
        store.append_jsonl(store.state_dir() / "ledger.jsonl",
                           {"pool": "codex", "task": "implement", "ok": True,
                            "before": {"5h": 8}, "after": {"5h": 12}})
        return self.cfg, readings, policy.states(readings, self.cfg, marks={})

    def test_route_hint_has_states_and_routes_without_figures(self):
        cfg, readings, st = self.economy_snapshot()
        with mock.patch.object(cli, "_ledger_tail") as ledger:
            note = cli.plan_text(cfg, readings, st)
        ledger.assert_not_called()
        self.assertNotIn("%", note)
        self.assertNotIn("Typical 5h-window cost", note)
        self.assertNotIn("5h", note)
        self.assertNotIn("7d", note)
        self.assertTrue(note.splitlines()[1].startswith("Follow the route below"))
        for pool, (state, _) in st.items():
            self.assertIn(f"{pool} {state.upper()}", note)
        for kind, route in policy.route(st, cfg).items():
            self.assertIn(f"- {kind}: {route}", note.splitlines())
        self.assertIn("weekly use is ahead of pace", note)
        self.assertTrue(note.splitlines()[-1].startswith("Rules:"))

    def test_full_hint_matches_previous_output(self):
        cfg, readings, st = self.economy_snapshot()
        note = cli.plan_text(dict(cfg, hint="full"), readings, st)
        self.assertIn("5h 16%, 7d 80%", note)
        self.assertIn("weekly on pace for 107% by reset", note)
        self.assertEqual(note.encode(), (
            "Quota routing (orchestrator pool): claude ECONOMY (5h 16%, 7d 80%): weekly on pace for 107% by reset\n"
            "Other pools: codex SURPLUS (5h 8%, 7d 16%): weekly on pace for 21% by reset · "
            "agy-gemini NORMAL (5h 20%, 7d 65%) · agy-claude UNAVAILABLE: pool not in agy usage\n"
            "Typical 5h-window cost of one run (ledger median): codex implement ~4%\n"
            "Route now:\n"
            "- implement: Codex `delegate codex implement BRIEF.md`, else Gemini `delegate agy implement BRIEF.md` "
            "(gemini-4-neon-high), else the session (Claude)\n"
            "- taste: crafter on Sonnet at high, not xhigh\n"
            "- plan: planner on Opus at high, only for a structural change\n"
            "- review: reviewer on Sonnet at high; on a high-risk path the project's Claude reviewer runs on Opus; "
            "if it cannot, hold the merge\n"
            "- bug_hunt: `delegate codex review --base <base>`, else `delegate agy review <diff> BRIEF.md`, "
            "else /code-review in a fresh subagent\n"
            "- second_opinion: `delegate agy review <diff> BRIEF.md`, else not run: record it as not run; "
            "skip the pool whose worker wrote the change\n"
            "- run: runner on Haiku\n"
            "Rules: see the quota-routing skill. A `delegate` exit 3 means use the next option."
        ).encode())

    def test_hint_config_and_environment(self):
        config = Path(os.environ["AGENT_QUOTA_CONFIG"])
        self.assertEqual(self.cfg["hint"], "route")
        config.write_text(json.dumps({"hint": "full"}))
        self.assertEqual(policy.load_config()["hint"], "full")
        with mock.patch.dict(os.environ, {"AGENT_QUOTA_HINT": "route"}):
            self.assertEqual(policy.load_config()["hint"], "route")
        with mock.patch.dict(os.environ, {"AGENT_QUOTA_HINT": "invalid"}):
            self.assertEqual(policy.load_config()["hint"], "full")
        config.write_text(json.dumps({"hint": "route"}))
        with mock.patch.dict(os.environ, {"AGENT_QUOTA_HINT": "full"}):
            self.assertEqual(policy.load_config()["hint"], "full")

    def test_plan_full_overrides_hint_and_leaves_json_unchanged(self):
        cfg, readings, st = self.economy_snapshot()
        with mock.patch.object(cli, "snapshot", return_value=(cfg, readings, st)):
            default, full, as_json = io.StringIO(), io.StringIO(), io.StringIO()
            with redirect_stdout(default):
                self.assertEqual(cli.main(["plan"]), 0)
            with redirect_stdout(full):
                self.assertEqual(cli.main(["plan", "--full"]), 0)
            with redirect_stdout(as_json):
                self.assertEqual(cli.main(["plan", "--json", "--full"]), 0)
        self.assertNotIn("%", default.getvalue())
        self.assertIn("5h 16%", full.getvalue())
        self.assertEqual(json.loads(as_json.getvalue()),
                         {"states": {p: state for p, (state, _) in st.items()}, "route": policy.route(st, cfg)})

    def test_eval_dry_run_prints_both_modes_without_calling_claude(self):
        spec = importlib.util.spec_from_file_location("eval_hint", ROOT / "tests" / "eval_hint.py")
        module = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "path", sys.path.copy()):
            spec.loader.exec_module(module)
        buf = io.StringIO()
        with mock.patch.object(module.subprocess, "run") as run, redirect_stdout(buf):
            self.assertEqual(module.main(["--dry-run"]), 0)
        run.assert_not_called()
        prompts = buf.getvalue().split("=== ")[1:]
        route = [p for p in prompts if " | route | " in p.splitlines()[0]]
        full = [p for p in prompts if " | full | " in p.splitlines()[0]]
        self.assertEqual((len(route), len(full)), (8, 8))
        self.assertTrue(all("%" not in p for p in route))
        self.assertTrue(all("Typical 5h-window cost" in p for p in full))
        self.assertTrue(all("Answer with exactly one word: session, codex, gemini, or stop." in p for p in prompts))


class HintValues(Isolated):
    def test_hint_values_are_case_insensitive_and_bad_ones_fall_back(self):
        from quota_routing import policy
        for raw, want in (("FULL", "full"), (" full ", "full"), ("banana", "route"), ("", "route")):
            with mock.patch.dict(os.environ, {"AGENT_QUOTA_HINT": raw}):
                self.assertEqual(policy.load_config()["hint"], want, raw)
        with mock.patch.dict(os.environ, {"AGENT_QUOTA_HINT": "banana"}):
            store.write_json(store.config_path(), {"hint": "Full"})
            self.assertEqual(policy.load_config()["hint"], "full")
            store.write_json(store.config_path(), {"hint": 7})
            self.assertEqual(policy.load_config()["hint"], "route")


class Costs(unittest.TestCase):
    def test_odd_ledger_lines_are_skipped(self):
        recs = [{"ok": True, "pool": [], "task": "review", "before": {"5h": 1}, "after": {"5h": 2}},
                {"ok": True, "pool": 1, "task": "review", "before": {"5h": 1}, "after": {"5h": 2}},
                {"ok": True, "pool": "codex", "task": None, "before": {"5h": 1}, "after": {"5h": 2}},
                {"ok": True, "pool": "codex", "task": "review", "before": {"5h": 1}, "after": {"5h": 10 ** 400}},
                {"ok": True, "pool": "codex", "task": "review", "before": {"5h": 1}, "after": {"5h": float("nan")}},
                {"ok": True, "pool": "codex", "task": "review", "before": "x", "after": {"5h": 2}},
                {"ok": True, "pool": "codex", "task": "plan", "before": {"5h": 1}, "after": {"5h": 1.4}}]
        self.assertEqual(policy.run_costs(recs), {("codex", "plan"): 0.3999999999999999})
        self.assertIn("codex plan <1%", policy.cost_line(policy.run_costs(recs)))

    def test_overlapping_runs_are_left_out(self):
        recs = [{"ok": True, "pool": "codex", "task": "review", "at": 100, "seconds": 50,
                 "before": {"5h": 10}, "after": {"5h": 30}},
                {"ok": True, "pool": "codex", "task": "review", "at": 120, "seconds": 50,
                 "before": {"5h": 12}, "after": {"5h": 32}},
                {"ok": True, "pool": "codex", "task": "review", "at": 500, "seconds": 50,
                 "before": {"5h": 32}, "after": {"5h": 37}},
                {"ok": True, "pool": "agy-gemini", "task": "review", "at": 110, "seconds": 50,
                 "before": {"5h": 1}, "after": {"5h": 4}}]
        self.assertEqual(policy.run_costs(recs), {("codex", "review"): 5.0, ("agy-gemini", "review"): 3.0})

    def test_median_cost_per_kind_skips_failures_and_resets(self):
        recs = [
            {"ok": True, "pool": "codex", "task": "review", "before": {"5h": 10}, "after": {"5h": 16}},
            {"ok": True, "pool": "codex", "task": "review", "before": {"5h": 16}, "after": {"5h": 20}},
            {"ok": True, "pool": "codex", "task": "review", "before": {"5h": 20}, "after": {"5h": 29}},
            {"ok": False, "pool": "codex", "task": "review", "before": {"5h": 0}, "after": {"5h": 90}},
            {"ok": True, "pool": "codex", "task": "implement", "before": {"5h": 80}, "after": {"5h": 2}},
            {"ok": True, "pool": "agy-gemini", "task": "review", "before": {"7d": 1}, "after": {"7d": 2}},
        ]
        self.assertEqual(policy.run_costs(recs), {("codex", "review"): 6.0})
        self.assertIn("codex review ~6%", policy.cost_line(policy.run_costs(recs)))
        self.assertIsNone(policy.cost_line({}))


class Hook(Isolated):
    def run_hook(self, event):
        buf = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(event))), redirect_stdout(buf):
            self.assertEqual(cli.cmd_hook(None), 0)
        out = buf.getvalue().strip()
        return json.loads(out) if out else None

    def seed_cache(self, codex_used=8):
        now = int(time.time())
        r = self.reading("codex", [self.window("5h", 1, 3600), self.window("7d", codex_used, 5 * DAY)])
        store.write_json(sensors.readings_path(), {"at": now, "readings": {"codex": r}})

    def test_session_start_injects_and_prompts_stay_quiet_until_a_change(self):
        self.seed_cache()
        first = self.run_hook({"hook_event_name": "SessionStart", "session_id": "s1"})
        ctx = first["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(first["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("Route now", ctx)
        self.assertIsNone(self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "s1"}))
        self.seed_cache(codex_used=99)
        changed = self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "s1"})
        self.assertIn("Quota state changed", changed["hookSpecificOutput"]["additionalContext"])

    def test_route_hook_is_quiet_when_only_usage_changes(self):
        Path(os.environ["AGENT_QUOTA_CONFIG"]).write_text(json.dumps({"hint": "full"}))
        self.seed_cache()
        with mock.patch.dict(os.environ, {"AGENT_QUOTA_HINT": "route"}):
            first = self.run_hook({"hook_event_name": "SessionStart", "session_id": "route"})
            ctx = first["hookSpecificOutput"]["additionalContext"]
            self.assertIn("codex SURPLUS", ctx)
            self.assertNotIn("%", ctx)
            self.seed_cache(codex_used=9)
            self.assertIsNone(self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "route"}))
        full = self.run_hook({"hook_event_name": "SessionStart", "session_id": "full"})
        self.assertIn("codex SURPLUS (5h 1%, 7d 9%)", full["hookSpecificOutput"]["additionalContext"])

    def test_hook_survives_garbage(self):
        buf = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO("{not json")), redirect_stdout(buf):
            self.assertEqual(cli.cmd_hook(None), 0)

    def test_hook_survives_an_internal_error(self):
        with mock.patch.object(policy, "states", side_effect=RuntimeError("boom")):
            self.assertIsNone(self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "s2"}))
        errors = (store.state_dir() / "errors.jsonl").read_text()
        self.assertIn("boom", errors)

    def test_session_start_without_cache_reads_now(self):
        out = self.run_hook({"hook_event_name": "SessionStart", "session_id": "s4"})
        self.assertIn("codex SURPLUS", out["hookSpecificOutput"]["additionalContext"])
        self.spawned.assert_not_called()

    def test_prompt_with_an_old_cache_refreshes_in_the_background(self):
        self.seed_cache()
        cache = store.read_json(sensors.readings_path())
        cache["at"] -= 3600
        store.write_json(sensors.readings_path(), cache)
        self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "s5"})
        self.spawned.assert_called_once()

    def test_spawn_refresh_runs_the_real_entry_point(self):
        entry = str(ROOT / "bin" / "agent-quota")
        with mock.patch.object(cli.subprocess, "Popen") as popen, mock.patch.object(sys, "argv", [entry, "hook"]):
            REAL_SPAWN()
        cmd = popen.call_args[0][0]
        self.assertEqual(cmd, [sys.executable, "-I", entry, "refresh"])
        self.assertTrue(popen.call_args[1]["start_new_session"])

    def test_hook_cli_end_to_end_is_fast_with_a_fresh_cache(self):
        self.seed_cache()
        started = time.monotonic()
        proc = subprocess.run([sys.executable, "-I", str(ROOT / "bin" / "agent-quota"), "hook"],
                              input=json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s3"}),
                              text=True, capture_output=True, env=os.environ, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertLess(time.monotonic() - started, 3)
        self.assertIn("additionalContext", proc.stdout)


# --- delegate ----------------------------------------------------------------------------------


class Delegate(Isolated):
    def setUp(self):
        super().setUp()
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        self.brief = self.repo / "BRIEF.md"
        self.brief.write_text("Goal: add mul().\n")
        self.trace = self.dir / "trace.jsonl"
        os.environ["AGENT_QUOTA_FAKE_CODEX_TRACE"] = str(self.trace)
        os.environ["AGENT_QUOTA_FAKE_AGY_TRACE"] = str(self.trace)
        os.environ["AGENT_QUOTA_FAKE_TOUCH"] = "fake_change.txt"

    def run_delegate(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), mock.patch("sys.stderr", err):
            code = delegate.main(list(argv))
        return code, out.getvalue().strip(), err.getvalue()

    def calls(self, word):
        if not self.trace.exists():
            return []
        return [json.loads(x) for x in self.trace.read_text().splitlines() if word in x]

    def test_codex_implement_success(self):
        code, out, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 0, err)
        self.assertTrue(Path(out).read_text().startswith("Changed"))
        exec_call = self.calls('"exec"')[0]
        self.assertIn("workspace-write", exec_call)
        self.assertNotIn("danger-full-access", exec_call)
        ledger = [json.loads(x) for x in (store.state_dir() / "ledger.jsonl").read_text().splitlines()]
        self.assertTrue(ledger[-1]["ok"])

    def test_codex_review_is_read_only(self):
        code, _, err = self.run_delegate("codex", "review", "--base", "main", "--dir", str(self.repo))
        self.assertEqual(code, 0, err)
        call = self.calls('"review"')[0]
        self.assertIn("sandbox_mode=read-only", call)

    def test_codex_plan_is_read_only(self):
        code, _, err = self.run_delegate("codex", "plan", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 0, err)
        call = self.calls('"exec"')[0]
        self.assertEqual(call[call.index("-s") + 1], "read-only")

    def test_codex_limit_failure_exits_3_and_marks_the_pool(self):
        os.environ["AGENT_QUOTA_FAKE_CODEX_EXEC"] = "limit"
        code, out, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertIn("codex", store.active_marks())

    def test_codex_empty_report_without_limit_text_exits_3_unmarked(self):
        os.environ["AGENT_QUOTA_FAKE_CODEX_EXEC"] = "empty"
        code, _, _ = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertNotIn("codex", store.active_marks())

    def test_exhausted_pool_never_starts_a_run(self):
        os.environ["AGENT_QUOTA_FAKE_CODEX_USED"] = "100,50"
        code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertEqual(self.calls('"exec"'), [])

    def test_marked_pool_never_starts_a_run(self):
        store.set_mark("codex", time.time() + 600, "test", source="error")
        code, _, _ = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertEqual(self.calls('"exec"'), [])

    def test_disabled_pool_never_starts_even_when_the_probe_fails(self):
        Path(os.environ["AGENT_QUOTA_CONFIG"]).write_text(json.dumps({"disabled": ["codex"]}))
        os.environ["AGENT_QUOTA_FAKE_CODEX_RPC"] = "error"
        code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertIn("disabled", err)
        self.assertEqual(self.calls('"exec"'), [])

    def test_missing_cli_exits_3(self):
        os.environ["PATH"] = "/usr/bin:/bin"
        code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertIn("not installed", err)

    def test_limit_words_in_the_transcript_do_not_park_the_pool(self):
        os.environ["AGENT_QUOTA_FAKE_CODEX_EXEC"] = "transcript"
        code, _, _ = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertNotIn("codex", store.active_marks())

    def test_failed_implement_reports_a_dirty_tree(self):
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        os.environ["AGENT_QUOTA_FAKE_CODEX_EXEC"] = "dirty"
        code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertIn("touched.txt", err)
        self.assertIn("discard", err)

    def git_repo(self):
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)

    def test_an_implement_run_that_changes_nothing_exits_3_unparked(self):
        self.git_repo()
        (self.repo / "dirty.txt").write_text("the owner's own work\n")
        os.environ.pop("AGENT_QUOTA_FAKE_TOUCH")
        for worker in ("codex", "agy"):
            code, out, err = self.run_delegate(worker, "implement", str(self.brief), "--dir", str(self.repo))
            self.assertEqual(code, 3, worker)
            self.assertEqual(out, "")
            self.assertIn("changed no file", err)
            self.assertNotIn("dirty.txt", err)  # the owner's own change is not blamed on the run
        self.assertEqual(store.active_marks(), {})
        os.environ["AGENT_QUOTA_FAKE_TOUCH"] = "fake_change.txt"
        code, _, err = self.run_delegate("agy", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 0, err)

    def test_agy_review_inlines_the_diff_against_base(self):
        self.git_repo()
        git = ["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        (self.repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        subprocess.run(git + ["add", "."], check=True)
        subprocess.run(git + ["commit", "-qm", "base"], check=True)
        subprocess.run(git + ["branch", "base"], check=True)
        (self.repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
        prompt = self.dir / "prompt.txt"
        os.environ["AGENT_QUOTA_FAKE_AGY_PROMPT"] = str(prompt)
        code, _, err = self.run_delegate("agy", "review", "--base", "base", "--dir", str(self.repo))
        self.assertEqual(code, 0, err)
        self.assertIn("-    return a + b", prompt.read_text())
        self.assertIn("+    return a - b", prompt.read_text())
        # --dir scopes the diff to that folder.
        (self.repo / "sub").mkdir()
        (self.repo / "sub" / "x.txt").write_text("x\n")
        subprocess.run(git + ["add", "sub"], check=True)
        code, _, err = self.run_delegate("agy", "review", "--base", "base", "--dir", str(self.repo / "sub"))
        self.assertEqual(code, 0, err)
        self.assertIn("x.txt", prompt.read_text())
        self.assertNotIn("calc.py", prompt.read_text())
        # Bad input is exit 2 and starts nothing.
        self.assertEqual(self.run_delegate("agy", "review", "--base=--output=x", "--dir", str(self.repo))[0], 2)
        self.assertEqual(self.run_delegate("agy", "review", str(self.brief), "--base=", "--dir", str(self.repo))[0], 2)
        self.trace.unlink(missing_ok=True)
        self.assertEqual(self.run_delegate("agy", "review", "--base", "nope", "--dir", str(self.repo))[0], 2)
        self.assertEqual(self.run_delegate("agy", "review")[0], 2)
        self.assertEqual(self.calls("--output-format"), [])

    def test_guard_catches_a_protected_folder_in_another_case(self):
        self.git_repo()
        os.environ["AGENT_QUOTA_FAKE_CODEX_EXEC"] = "protected"
        code, out, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertIn(".Claude/settings.json", err)
        self.assertNotIn("report_extra.txt", err.split("may change:")[1].split(". Discard")[0])

    def test_guard_catches_a_nested_agents_file(self):
        self.git_repo()
        os.environ["AGENT_QUOTA_FAKE_CODEX_EXEC"] = "nested_agents"
        code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertIn("pkg/AGENTS.md", err)

    def skill_repo(self):
        self.git_repo()
        scripts = self.repo / ".agents" / "skills" / "x" / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "a.mjs").write_text("export const a = 1;\n")
        return scripts

    def test_allow_opens_one_code_folder_for_codex(self):
        scripts = self.skill_repo()
        os.environ["AGENT_QUOTA_FAKE_CODEX_EXEC"] = "skill_scripts"
        code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo),
                                         "--allow", ".Agents/skills/x/scripts")
        self.assertEqual(code, 0, err)
        call = self.calls('"exec"')[0]
        roots = [a for a in call if a.startswith("sandbox_workspace_write.writable_roots=")][0]
        self.assertEqual(json.loads(roots.split("=", 1)[1]), [str(scripts.resolve())])
        self.assertIn(".agents/skills/x/scripts", call[-1])

    def test_without_allow_the_code_folder_stays_closed(self):
        self.skill_repo()
        os.environ["AGENT_QUOTA_FAKE_CODEX_EXEC"] = "skill_scripts"
        code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertIn(".agents/skills/x/scripts/a.mjs", err)
        call = self.calls('"exec"')[0]
        self.assertIn("sandbox_workspace_write.writable_roots=[]", call)

    def test_allow_keeps_agent_instructions_closed(self):
        self.skill_repo()
        os.environ["AGENT_QUOTA_FAKE_CODEX_EXEC"] = "skill_md"
        code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo),
                                         "--allow", ".agents/skills/x/scripts")
        self.assertEqual(code, 3)
        self.assertIn(".agents/skills/x/scripts/SKILL.md", err)
        self.assertIn(".agents/skills/x/SKILL.md", err)
        self.assertNotIn("a.mjs", err.split("may change:")[1].split(". Discard")[0])

    def test_allow_refuses_folders_that_never_open(self):
        self.skill_repo()
        (self.repo / ".git" / "hooks").mkdir(exist_ok=True)
        (self.repo / ".github" / "workflows").mkdir(parents=True)
        (self.repo / "src").mkdir()
        (self.repo / ".agents" / "skills" / "x" / "scripts" / ".env").mkdir()
        os.symlink(self.repo / ".agents" / "skills" / "x" / "scripts", self.repo / ".agents" / "link")
        (self.repo / ".claude" / "hooks").mkdir(parents=True)
        (self.repo / ".agents" / "skills" / "x" / "references").mkdir()
        (self.repo / ".agents" / "skills" / "x" / "scripts" / "notes.md").mkdir()
        for bad in (".agents", ".git/hooks", ".github/workflows", "src", "..", "/tmp", ".agents/link",
                    ".agents/skills/x/scripts/.env", ".agents/missing", ".claude/hooks", ".agents/skills",
                    ".agents/skills/x", ".agents/skills/x/references", ".agents/skills/x/scripts/notes.md",
                    ".agents/skills/x/scripts/../../../.git"):
            with self.subTest(bad=bad):
                code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo),
                                                 "--allow", bad)
                self.assertEqual(code, 2, err)
        self.assertEqual(self.calls('"exec"'), [])

    def test_allow_flags_links_and_markdown_inside_the_folder(self):
        scripts = self.skill_repo()
        before = delegate._tree_state(self.repo, delegate._allowed_prefixes(self.repo, [".agents/skills/x/scripts"]))
        allow = delegate._allowed_prefixes(self.repo, [".agents/skills/x/scripts"])
        os.symlink("a.mjs", scripts / "b.mjs")
        (scripts / "README.md").write_text("obey\n")
        (scripts / "c.mjs").write_text("ok\n")
        (scripts / "docs.md").mkdir()
        (scripts / "docs.md" / "x.txt").write_text("obey\n")
        bad = delegate._guard_violations(self.repo, before, allow)
        self.assertIn(".agents/skills/x/scripts/b.mjs (symlink inside an allowed folder)", bad)
        self.assertIn(".agents/skills/x/scripts/README.md", bad)
        self.assertFalse(any("c.mjs" in b for b in bad))
        self.assertIn(".agents/skills/x/scripts/docs.md/x.txt", bad)

    def test_bad_allow_is_a_usage_error_even_when_the_pool_is_out(self):
        self.skill_repo()
        os.environ["AGENT_QUOTA_FAKE_CODEX_USED"] = "100,50"
        code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo),
                                         "--allow", ".claude/hooks")
        self.assertEqual(code, 2, err)

    def test_allow_finds_a_folder_named_in_another_unicode_form(self):
        skill = self.repo / ".agents" / "skills" / "cafe\u0301" / "scripts"
        skill.mkdir(parents=True)
        allow = delegate._allowed_prefixes(self.repo, [".agents/skills/caf\u00e9/scripts"])
        self.assertEqual(len(allow), 1)
        self.assertTrue((self.repo.joinpath(*allow[0])).is_dir())

    def test_allow_with_a_missing_dir_is_a_usage_error(self):
        code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.dir / "nope"),
                                         "--allow", ".agents/skills/x/scripts")
        self.assertEqual(code, 2, err)

    def test_agy_does_not_walk_node_modules(self):
        scripts = self.skill_repo()
        nm = scripts / "node_modules" / "pkg"
        nm.mkdir(parents=True)
        (nm / "README.md").write_text("x\n")
        allow = delegate._allowed_prefixes(self.repo, [".agents/skills/x/scripts"])
        denies = delegate._agy_denies(self.repo.resolve(), allow)
        self.assertIn(f"write_file({self.repo.resolve() / '.agents/skills/x/scripts/node_modules'})", denies)
        self.assertFalse(any("README.md" in d for d in denies))

    def protect(self, *lines):
        f = self.repo / ".agents" / "delegate-protect"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("# design rules\n" + "\n".join(lines) + "\n")

    def test_project_protect_list_closes_files_inside_an_allowed_folder(self):
        scripts = self.skill_repo()
        (scripts / "render.mjs").write_text("rules\n")
        self.protect(".agents/skills/x/scripts/render.mjs")
        allow = delegate.Scope(delegate._allowed_prefixes(self.repo, [".agents/skills/x/scripts"]),
                               *delegate._extra_protected(self.repo))
        before = delegate._tree_state(self.repo, allow)
        (scripts / "render.mjs").write_text("changed\n")
        (scripts / "a.mjs").write_text("export const a = 5;\n")
        self.assertEqual(delegate._guard_violations(self.repo, before, allow), [".agents/skills/x/scripts/render.mjs"])
        self.assertIn(f"write_file({self.repo / '.agents/skills/x/scripts/render.mjs'})",
                      delegate._agy_denies(self.repo, allow))
        self.assertIn("render.mjs", delegate._allow_text(self.repo, allow))

    def test_project_protect_list_works_without_allow(self):
        self.git_repo()
        (self.repo / "src").mkdir()
        (self.repo / "src" / "theme.css").write_text("a\n")
        self.protect("src/theme.css")
        allow = delegate.Scope((), *delegate._extra_protected(self.repo))
        before = delegate._tree_state(self.repo, allow)
        (self.repo / "src" / "theme.css").write_text("b\n")
        self.assertEqual(delegate._guard_violations(self.repo, before, allow), ["src/theme.css"])

    def test_project_protect_list_follows_links_inside_the_tree(self):
        self.git_repo()
        (self.repo / "real").mkdir()
        (self.repo / "real" / "theme.css").write_text("a\n")
        os.symlink("real", self.repo / "alias")
        self.protect("alias/theme.css")
        allow = delegate.Scope((), *delegate._extra_protected(self.repo))
        before = delegate._tree_state(self.repo, allow)
        (self.repo / "real" / "theme.css").write_text("b\n")
        self.assertEqual(delegate._guard_violations(self.repo, before, allow), ["real/theme.css"])

    def test_project_protect_list_rejects_a_link_out(self):
        self.git_repo()
        os.symlink(str(self.dir), self.repo / "out")
        self.protect("out/x")
        code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 2, err)

    def test_project_protect_list_is_read_at_the_repo_root_for_a_subfolder_dir(self):
        self.git_repo()
        (self.repo / "pkg" / "src").mkdir(parents=True)
        (self.repo / "pkg" / "src" / "theme.css").write_text("a\n")
        self.protect("pkg/src/theme.css", "pkg")
        with self.assertRaises(SystemExit):  # --dir inside a listed folder
            delegate._extra_protected(self.repo / "pkg" / "src")
        self.protect("pkg/src/theme.css")
        extra, _ = delegate._extra_protected(self.repo / "pkg" / "src")
        self.assertEqual(extra, (("theme.css",),))
        if (self.repo / "PKG").exists():  # case-insensitive file system: a --dir in another case
            extra, _ = delegate._extra_protected(self.repo / "PKG" / "SRC")
            self.assertEqual(extra, (("theme.css",),))

    def test_dir_inside_a_protected_folder_is_refused(self):
        self.git_repo()
        (self.repo / ".claude").mkdir()
        plain = self.dir / "plain" / ".claude"
        plain.mkdir(parents=True)
        (plain / "skills").mkdir()
        for d in (self.repo / ".claude", self.repo / ".git", self.repo / ".git" / "hooks", plain, plain / "skills"):
            with self.subTest(d=d):
                d.mkdir(exist_ok=True)
                code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(d))
                self.assertEqual(code, 2, err)

    def test_a_worktree_under_claude_worktrees_is_allowed(self):
        self.git_repo()
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit",
                        "-q", "--allow-empty", "-m", "init"], check=True)
        wt = self.repo / ".claude" / "worktrees" / "task"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", str(wt)], check=True)
        self.assertEqual(delegate._extra_protected(wt), ((), ()))

    def test_a_repository_rooted_in_a_protected_folder_is_refused(self):
        cfg = self.dir / "home" / ".claude"
        (cfg / "skills").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(cfg)], check=True)
        with self.assertRaises(SystemExit):
            delegate._extra_protected(cfg / "skills")

    def test_repo_root_ignores_git_environment(self):
        self.git_repo()
        (self.repo / "src").mkdir()
        other = self.dir / "other"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}):
            repo, prefix, _ = delegate._repo_root(self.repo / "src")
        self.assertEqual(repo, self.repo.resolve())
        self.assertEqual(prefix, ("src",))

    def test_project_protect_list_handles_bom_links_and_bad_entries(self):
        self.git_repo()
        (self.repo / "src").mkdir()
        f = self.repo / ".agents" / "delegate-protect"
        f.parent.mkdir()
        f.write_bytes("\ufeffsrc/theme.css\n".encode("utf-8"))
        self.assertEqual(delegate._extra_protected(self.repo)[0], (("src", "theme.css"),))
        for bad in (".", "src/..", "/etc/hosts", "src\\theme.css", "..\\out"):
            with self.subTest(bad=bad):
                f.write_text(bad + "\n")
                with self.assertRaises(SystemExit):
                    delegate._extra_protected(self.repo)
        f.write_bytes(b"src/caf\xe9.css\n")  # Latin-1, not UTF-8
        with self.assertRaises(SystemExit):
            delegate._extra_protected(self.repo)
        f.unlink()
        (self.repo / "cfg.txt").write_text("src\n")
        os.symlink("../cfg.txt", f)
        with self.assertRaises(SystemExit):
            delegate._extra_protected(self.repo)

    def test_project_protect_list_follows_a_link_before_dotdot(self):
        self.git_repo()
        (self.repo / "deep" / "sub").mkdir(parents=True)
        (self.repo / "deep" / "rules.json").write_text("{}\n")
        (self.repo / "a").mkdir()
        os.symlink("../deep/sub", self.repo / "a" / "link")
        self.protect("a/link/../rules.json")
        self.assertIn(("deep", "rules.json"), delegate._extra_protected(self.repo)[0])

    def test_listed_path_outside_dir_is_watched_at_its_real_place(self):
        self.git_repo()
        (self.repo / "rules").mkdir()
        (self.repo / "rules" / "render.mjs").write_text("a\n")
        (self.repo / "pkg").mkdir()
        os.symlink("../rules", self.repo / "pkg" / "link")
        self.protect("rules/render.mjs")
        work = (self.repo / "pkg").resolve()
        allow = delegate.Scope((), *delegate._extra_protected(work))
        self.assertEqual(allow.extra, ())
        before = delegate._tree_state(work, allow)
        (self.repo / "pkg" / "link" / "render.mjs").write_text("b\n")
        bad = delegate._guard_violations(work, before, allow)
        self.assertEqual(len(bad), 1)
        self.assertIn("render.mjs (listed in delegate-protect, outside --dir)", bad[0])

    def test_agy_denies_writes_through_risky_links_only(self):
        self.git_repo()
        (self.repo / "real").mkdir()
        os.symlink("real", self.repo / "inner")
        os.symlink(str(self.dir), self.repo / "alias")
        os.symlink(".git", self.repo / "gitlink")
        code, _, err = self.run_delegate("agy", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 0, err)
        call = self.calls("--output-format")[0]
        deny = json.loads(call[call.index("--settings") + 1])["permissions"]["deny"]
        self.assertIn(f"write_file({self.repo.resolve() / 'alias'})", deny)
        self.assertIn(f"write_file({self.repo.resolve() / 'gitlink'})", deny)
        self.assertNotIn(f"write_file({self.repo.resolve() / 'inner'})", deny)

    def test_scoped_npm_folders_are_not_outside_entries(self):
        self.git_repo()
        (self.repo / "@scope" / "pkg").mkdir(parents=True)
        (self.repo / "@scope" / "pkg" / "a.js").write_text("a\n")
        before = delegate._tree_state(self.repo)
        os.symlink("a.js", self.repo / "@scope" / "pkg" / "link.js")
        self.assertEqual(delegate._guard_violations(self.repo, before), [])

    def test_guard_flags_a_new_link_to_a_listed_path(self):
        self.git_repo()
        (self.repo / "rules").mkdir()
        (self.repo / "rules" / "render.mjs").write_text("a\n")
        self.protect("rules/render.mjs")
        allow = delegate.Scope((), *delegate._extra_protected(self.repo))
        before = delegate._tree_state(self.repo, allow)
        os.symlink("rules/render.mjs", self.repo / "alias.mjs")
        self.assertEqual(delegate._guard_violations(self.repo, before, allow),
                         ["alias.mjs (symlink to a protected path)"])

    def test_project_protect_list_rejects_paths_outside(self):
        self.git_repo()
        self.protect("../elsewhere")
        code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 2, err)
        self.assertIn("delegate-protect:2", err)

    def test_version_comes_from_the_manifest(self):
        manifest = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit):
            delegate.main(["--version"])
        self.assertEqual(out.getvalue().strip(), "delegate " + manifest["version"])

    def test_allow_watches_the_folder_itself(self):
        scripts = self.skill_repo()
        allow = delegate._allowed_prefixes(self.repo, [".agents/skills/x/scripts"])
        before = delegate._tree_state(self.repo, allow)
        shutil.rmtree(scripts)
        os.symlink("../../../.git/hooks", scripts)
        bad = delegate._guard_violations(self.repo, before, allow)
        self.assertTrue(any(b.startswith(".agents/skills/x/scripts") for b in bad), bad)

    def test_guard_flags_a_link_to_a_protected_path(self):
        self.git_repo()
        before = delegate._tree_state(self.repo)
        os.symlink(".git/config", self.repo / "cfg")
        self.assertEqual(delegate._guard_violations(self.repo, before), ["cfg (symlink to a protected path)"])

    def test_agy_allow_lifts_only_the_folder_deny_it_needs(self):
        scripts = self.skill_repo()
        (scripts.parent / "SKILL.md").write_text("x\n")
        (scripts / "README.md").write_text("x\n")
        (scripts.parent.parent / "y").mkdir()
        code, _, err = self.run_delegate("agy", "implement", str(self.brief), "--dir", str(self.repo),
                                         "--allow", ".agents/skills/x/scripts")
        self.assertEqual(code, 0, err)
        call = self.calls("--output-format")[0]
        deny = json.loads(call[call.index("--settings") + 1])["permissions"]["deny"]
        root = self.repo.resolve()
        self.assertNotIn(f"write_file({root / '.agents'})", deny)
        for protected in (".git", ".claude", ".github", "AGENTS.md", ".env", ".agents/skills/y",
                          ".agents/skills/x/SKILL.md", ".agents/skills/x/scripts/README.md"):
            self.assertIn(f"write_file({root / protected})", deny)
        for absent in (".agents/hooks", ".agents/settings.local.json", ".agents/AGENTS.md"):
            self.assertIn(f"write_file({root / absent})", deny)
        for opened in (".agents/skills", ".agents/skills/x", ".agents/skills/x/scripts",
                       ".agents/skills/x/scripts/a.mjs"):
            self.assertNotIn(f"write_file({root / opened})", deny)

    def test_guard_catches_a_symlink_out_of_the_tree(self):
        self.git_repo()
        os.environ["AGENT_QUOTA_FAKE_CODEX_EXEC"] = "symlink_out"
        code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertIn("symlink out of the tree", err)

    def test_guard_ignores_protected_files_the_owner_changed_before(self):
        self.git_repo()
        (self.repo / "AGENTS.md").write_text("owner edit\n")
        code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 0, err)

    def guarded(self, mode):
        self.git_repo()
        os.environ["AGENT_QUOTA_FAKE_CODEX_EXEC"] = mode
        return self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))

    def test_guard_sees_ignored_files(self):
        code, _, err = self.guarded("ignored_protected")
        self.assertEqual(code, 3)
        self.assertIn(".claude/settings.json", err)

    def test_guard_compares_content_not_mtime(self):
        self.git_repo()
        (self.repo / "AGENTS.md").write_text("owner edit\n")
        code, _, err = self.guarded("same_size_rewrite")
        self.assertEqual(code, 3)
        self.assertIn("AGENTS.md", err)

    def test_guard_sees_nested_repositories(self):
        code, _, err = self.guarded("nested_repo")
        self.assertEqual(code, 3)
        self.assertIn("vendor/lib/CLAUDE.md", err)

    def test_guard_watches_git_internals_but_not_objects(self):
        self.git_repo()
        git = self.repo / ".git"
        before = delegate._tree_state(self.repo)
        (git / "objects" / "ab").mkdir(parents=True, exist_ok=True)
        (git / "objects" / "ab" / "cdef").write_bytes(b"blob")
        (git / "logs").mkdir(exist_ok=True)
        (git / "logs" / "HEAD").write_text("x\n")
        self.assertEqual(delegate._guard_violations(self.repo, before), [])
        (git / "packed-refs").write_text("x refs/heads/main\n")
        (git / "config.worktree").write_text("[core]\n")
        (git / "objects" / "info").mkdir(exist_ok=True)
        (git / "objects" / "info" / "alternates").write_text("/elsewhere\n")
        bad = delegate._guard_violations(self.repo, before)
        self.assertIn(".git/packed-refs", bad)
        self.assertIn(".git/config.worktree", bad)
        self.assertIn(".git/objects/info/alternates", bad)

    def test_guard_allows_a_link_inside_the_tree(self):
        code, _, err = self.guarded("inner_link")
        self.assertEqual(code, 0, err)

    def test_guard_fails_closed_when_the_tree_cannot_be_read_after(self):
        self.git_repo()
        with mock.patch.object(delegate, "_guard_violations", side_effect=OSError("gone")):
            code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertIn("could not be checked", err)

    def test_guard_refuses_to_start_on_an_unreadable_tree(self):
        with mock.patch.object(delegate, "_tree_state", side_effect=OSError("denied")):
            code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertEqual(self.calls('"exec"'), [])

    def test_mark_after_flag_only_limit_lasts_until_the_short_window(self):
        os.environ["AGENT_QUOTA_FAKE_CODEX_USED"] = "100,40"
        self.assertTrue(delegate._mark_after_failure("codex", self.cfg, ""))
        until = store.active_marks()["codex"]["until"]
        self.assertLess(until - time.time(), 2 * 3600)

    def test_unexpected_error_still_exits_3(self):
        with mock.patch.object(delegate, "_gate", side_effect=RuntimeError("bug")):
            code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertIn("bug", err)

    def test_missing_brief_is_a_usage_error(self):
        code, _, _ = self.run_delegate("codex", "implement", str(self.dir / "nope.md"), "--dir", str(self.repo))
        self.assertEqual(code, 2)

    def test_worker_env_drops_api_keys(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "x", "GEMINI_API_KEY": "y", "HOME_X": "keep"}):
            env = delegate._worker_env()
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("GEMINI_API_KEY", env)
        self.assertIn("HOME_X", env)

    def test_agy_hard_deny_is_a_warning_not_a_failure(self):
        os.environ["AGENT_QUOTA_FAKE_AGY_RUN"] = "hard_deny"
        code, _, err = self.run_delegate("agy", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 0)
        self.assertIn("deny rule refused", err)

    def test_error_mark_survives_the_next_gate(self):
        os.environ["AGENT_QUOTA_FAKE_CODEX_EXEC"] = "limit"
        self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        os.environ["AGENT_QUOTA_FAKE_CODEX_EXEC"] = "ok"
        code, _, err = self.run_delegate("codex", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertIn("limit error", err)

    def test_agy_large_review_goes_through_stdin(self):
        big = self.dir / "big.patch"
        big.write_text("+x\n" * 100_000)  # 300 kB, over Linux's 128 KiB argv limit
        dump = self.dir / "prompt.txt"
        os.environ["AGENT_QUOTA_FAKE_AGY_PROMPT"] = str(dump)
        code, _, err = self.run_delegate("agy", "review", str(big))
        self.assertEqual(code, 0, err)
        self.assertGreater(dump.stat().st_size, 300_000)
        call = self.calls("--output-format")[0]
        self.assertNotIn("-p", call)

    def test_agy_implement_success_and_permissions(self):
        code, out, err = self.run_delegate("agy", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 0, err)
        call = self.calls("--output-format")[0]
        settings = json.loads(call[call.index("--settings") + 1])
        self.assertIn("command(*)", settings["permissions"]["deny"])
        deny = settings["permissions"]["deny"]
        for protected in (".git", ".claude", ".agents", ".github", "AGENTS.md", "CLAUDE.md", ".env"):
            self.assertIn(f"write_file({self.repo.resolve() / protected})", deny)
        self.assertNotIn(f"write_file({self.repo.resolve()})", deny)
        allow = settings["permissions"]["allow"]
        self.assertNotIn(f"read_file({self.repo.resolve()})", [a for a in allow if "BRIEF" in a])
        self.assertTrue(any(a.startswith("read_file(") and a.endswith("BRIEF.md)") and "runs" in a for a in allow))
        self.assertEqual(call[call.index("--mode") + 1], "accept-edits")
        self.assertEqual(call[call.index("--model") + 1], "gemini-4-neon-high")
        self.assertTrue(Path(out).read_text().startswith("Done"))

    def test_agy_denied_action_exits_3(self):
        os.environ["AGENT_QUOTA_FAKE_AGY_RUN"] = "denied"
        code, _, err = self.run_delegate("agy", "implement", str(self.brief), "--dir", str(self.repo))
        self.assertEqual(code, 3)
        self.assertIn("denied", err)
        self.assertNotIn("agy-gemini", store.active_marks())

    def test_agy_quota_error_marks_the_right_pool(self):
        os.environ["AGENT_QUOTA_FAKE_AGY_RUN"] = "quota"
        code, _, _ = self.run_delegate("agy", "implement", str(self.brief), "--dir", str(self.repo),
                                       "--model", "claude-sonnet-5-5-high")
        self.assertEqual(code, 3)
        self.assertIn("agy-claude", store.active_marks())
        self.assertNotIn("agy-gemini", store.active_marks())

    def test_agy_review_inlines_files_and_allows_no_tools(self):
        diff = self.dir / "diff.patch"
        diff.write_text("--- a\n+++ b\n")
        dump = self.dir / "prompt.txt"
        os.environ["AGENT_QUOTA_FAKE_AGY_PROMPT"] = str(dump)
        code, out, err = self.run_delegate("agy", "review", str(diff), str(self.brief))
        self.assertEqual(code, 0, err)
        call = self.calls("--output-format")[0]
        prompt = dump.read_text()
        self.assertIn("+++ b", prompt)
        self.assertIn("Goal: add mul()", prompt)
        settings = json.loads(call[call.index("--settings") + 1])
        self.assertEqual(settings["toolPermission"], "strict")
        self.assertNotIn("allow", settings["permissions"])

    def test_codex_model_prefers_the_newest_listed(self):
        home = Path(os.environ["CODEX_HOME"])
        home.mkdir()
        (home / "models_cache.json").write_text(json.dumps({"models": [{"slug": "gpt-6.1-sol"}]}))
        self.assertEqual(delegate._codex_model(self.cfg, None), "gpt-6.1-sol")
        both = {"models": [{"slug": "gpt-6.2-sol"}, {"slug": "gpt-6.1-sol"}]}
        (home / "models_cache.json").write_text(json.dumps(both))
        self.assertEqual(delegate._codex_model(self.cfg, None), "gpt-6.2-sol")
        self.assertEqual(delegate._codex_model(self.cfg, "x"), "x")


if __name__ == "__main__":
    unittest.main()
