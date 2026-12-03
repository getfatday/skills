"""Tests for memory-reclaim on fixtures. Stdlib only: python3 -m unittest discover -s tests

Nothing here reads or changes the real machine. Each test writes a throwaway state dir and policy, feeds
the executor a scripted list of census readings (MEMORY_RECLAIM_FIXTURE), and runs it with PATH set to a
directory of fake commands ONLY, so a command without a fake fails instead of reaching the real
voicemode, osascript, kill or docker. Each fake logs its argv and advances the reading index, which is
how a test says "after this action, pressure and swap read like this".
"""
import calendar
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "scripts")
sys.path.insert(0, SCRIPTS)
import memory_census as mc  # noqa: E402
import memory_reclaim as mr  # noqa: E402

MB = 1024 * 1024
GB = 1024 * MB
POLICY = {
    "keep": ["Microsoft Outlook", "Slack", "Messages", "zoom.us", "Safari"],
    "keep_while_in_use": {"Google Chrome": "only while a session pilots it"},
    "shed_order": [
        "idle background services (speech servers, Docker with no running container)",
        "finished or orphaned Claude Code sessions and their helper processes",
        "apps not on the keep list",
        "Google Chrome when no session pilots it",
        "apps on the keep list, by asking first",
    ],
    "stop_when": "kernel pressure level is 1 and swap used is under 70 percent",
}


def grp(app, kind="app", nbytes=500 * MB, **kw):
    g = {"app": app, "kind": kind, "bytes": nbytes, "count": 1, "oldest_age_s": 3600, "pids": [1000],
         "bundle_id": "", "bundle_path": "", "root_pid": None}
    if kind == "app":
        g.update(bundle_id="com.test." + app.replace(" ", ""), root_pid=1000)
    g.update(kw)
    return g


def reading(pressure=2, swap_pct=90, zoom=False, piloted=False, groups=None, roster_ok=True, safari_web=10 * GB):
    gs = groups if groups is not None else default_groups()
    pilot = {"piloted": piloted, "basis": "fixture pilot=%s" % piloted}
    gs = mc.apply_keep([dict(g) for g in gs], POLICY, pilot)
    return {"ts": "2026-12-03T00:00:00Z", "pressure_level": pressure,
            "swap_used_bytes": swap_pct * 100 * MB, "swap_total_bytes": 10000 * MB, "disk_free_bytes": 7 * GB,
            "zoom": {"in_meeting": zoom, "basis": "fixture zoom=%s" % zoom}, "chrome": pilot,
            "roster_ok": roster_ok, "policy_ok": True, "webkit": {"attributed": {"Safari": safari_web}}, "groups": gs}


def default_groups():
    return [
        grp("Safari", nbytes=11 * GB),
        grp("Claude", nbytes=3 * GB),
        grp("Claude Code sessions", kind="claude-sessions", nbytes=2 * GB),
        grp("Google Chrome", nbytes=3 * GB),
        grp("Slack", nbytes=1 * GB),
        grp("Grammarly Desktop", nbytes=2 * GB),
        grp("OneDrive", nbytes=400 * MB),
        grp("Wispr Flow", nbytes=1 * GB),
        grp("1Password", nbytes=700 * MB),
        grp("Tiny", nbytes=10 * MB),
        grp("Docker", nbytes=700 * MB, running_containers=0),
        grp("voicemode kokoro", kind="service", nbytes=1700 * MB, service="kokoro", idle=True, idle_basis="no client"),
        grp("voicemode whisper", kind="service", nbytes=100 * MB, service="whisper", idle=False, idle_basis="client connected"),
        grp("orphan pid 4304", kind="orphan", nbytes=80 * MB, root_pid=4304, orphan_basis="ppid 1, job gone"),
        grp("WindowServer", kind="system", nbytes=1400 * MB),
    ]


FAKE = """#!/bin/sh
echo "$(/usr/bin/basename "$0") $*" >> "$FAKE_LOG"
n=$(/bin/cat "$MEMORY_RECLAIM_FIXTURE.idx" 2>/dev/null || echo 0)
echo $((n+1)) > "$MEMORY_RECLAIM_FIXTURE.idx"
case "$*" in *"tabs of w"*) printf 'https://example.com/a\tTab A\n' ;; esac
"""
GONE = """#!/bin/sh
exit 1
"""


class Case(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="memory-reclaim-test-")
        self.state = os.path.join(self.root, "state")
        self.bin = os.path.join(self.root, "bin")
        os.makedirs(self.state)
        os.makedirs(self.bin)
        for name in ("voicemode", "osascript", "kill", "docker", "open", "pgrep"):
            p = os.path.join(self.bin, name)
            with open(p, "w") as f:
                f.write(GONE if name == "pgrep" else FAKE)
            os.chmod(p, 0o755)
        self.policy = os.path.join(self.state, "policy.json")
        self.write_policy(POLICY)
        self.fixture = os.path.join(self.root, "fixture.json")
        self.log = os.path.join(self.root, "actions.log")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def write_policy(self, p):
        with open(self.policy, "w") as f:
            json.dump(p, f)

    def readings(self, rs):
        with open(self.fixture, "w") as f:
            json.dump({"readings": rs}, f)

    def run_cli(self, *args):
        env = {"PATH": self.bin, "HOME": self.root, "MEMORY_RECLAIM_DIR": self.state, "MEMORY_RECLAIM_POLICY": self.policy,
               "MEMORY_RECLAIM_FIXTURE": self.fixture, "MEMORY_RECLAIM_SETTLE_S": "0", "FAKE_LOG": self.log}
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "memory_reclaim.py")] + list(args),
                           capture_output=True, text=True, env=env, timeout=60)
        return p.returncode, p.stdout, p.stderr

    def actions(self):
        try:
            with open(self.log) as f:
                return [ln.strip() for ln in f]
        except OSError:
            return []

    def ledger(self, kind=None):
        p = os.path.join(self.state, "ledger.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            rs = [json.loads(ln) for ln in f if ln.strip()]
        return [r for r in rs if kind is None or r.get("kind") == kind]


class DryRunDefault(Case):
    def test_no_arguments_acts_on_nothing_and_writes_nothing(self):
        self.readings([reading()])
        rc, out, err = self.run_cli()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.actions(), [])
        self.assertFalse(os.path.exists(os.path.join(self.state, "ledger.jsonl")))
        self.assertIn("dry run", out)
        # the plan prints every policy entry verbatim, in order
        idx = [out.index(e) for e in POLICY["shed_order"]]
        self.assertEqual(idx, sorted(idx))

    def test_dry_run_during_zoom_still_acts_on_nothing(self):
        self.readings([reading(zoom=True)])
        rc, out, _ = self.run_cli()
        self.assertEqual(rc, 0)
        self.assertIn("would refuse", out)
        self.assertEqual(self.actions(), [])


class Ordering(Case):
    def test_sheds_in_policy_order_cheapest_first_largest_app_first(self):
        self.readings([reading()])  # never improves: the whole plan runs
        rc, out, err = self.run_cli("--execute")
        self.assertEqual(rc, 0, err)
        acts = self.actions()
        self.assertEqual(acts[0], "voicemode service stop kokoro")
        self.assertIn("com.test.Docker", acts[1])
        self.assertEqual(acts[2], "kill -TERM 4304")
        apps = [a for a in acts[3:]]
        self.assertIn("com.test.GrammarlyDesktop", apps[0])  # 2 GB
        self.assertIn("com.test.WisprFlow", apps[1])         # 1 GB
        self.assertIn("com.test.OneDrive", apps[2])          # 400 MB
        self.assertIn("com.test.GoogleChrome", apps[3])      # step 4: not piloted
        self.assertEqual(len(acts), 7)
        for a in acts:
            self.assertNotIn("-9", a.split())
            self.assertNotIn("KILL", a)

    def test_not_idle_service_and_busy_docker_are_skipped(self):
        gs = [g for g in default_groups() if g["app"] != "Docker"] + [grp("Docker", nbytes=700 * MB, running_containers=2)]
        self.readings([reading(groups=gs)])
        self.run_cli("--execute")
        acts = " | ".join(self.actions())
        self.assertNotIn("whisper", acts)
        self.assertNotIn("com.test.Docker", acts)

    def test_unknown_docker_and_unreadable_roster_fail_closed(self):
        gs = [g for g in default_groups() if g["app"] != "Docker"] + [grp("Docker", nbytes=700 * MB, running_containers=None)]
        self.readings([reading(groups=gs, roster_ok=False)])
        plan = mr.build_plan(reading(groups=gs, roster_ok=False), POLICY, [])
        orphans = [s for s in plan if s["step"] == "orphan-sessions"][0]
        self.assertTrue(any("roster unreadable" in why for _, why in orphans["skipped"]))
        self.run_cli("--execute")
        self.assertNotIn("com.test.Docker", " | ".join(self.actions()))

    def test_unrecognised_shed_order_entry_refuses(self):
        p = dict(POLICY, shed_order=POLICY["shed_order"] + ["the cat's toys"])
        self.write_policy(p)
        self.readings([reading()])
        rc, _, err = self.run_cli("--execute")
        self.assertEqual(rc, 2)
        self.assertIn("not understood", err)
        self.assertEqual(self.actions(), [])


class KeepList(Case):
    def test_keep_list_primary_system_and_protected_are_never_touched(self):
        self.readings([reading()])
        self.run_cli("--execute")
        acts = " | ".join(self.actions())
        for kept in ("Safari", "Slack", "Claude", "1Password", "WindowServer", "Tiny"):
            self.assertNotIn("com.test.%s\"" % kept, acts)

    def test_chrome_kept_while_piloted_or_unknown(self):
        for piloted in (True, None):
            self.readings([reading(piloted=piloted)])
            if os.path.exists(self.log):
                os.remove(self.log)
            if os.path.exists(self.fixture + ".idx"):
                os.remove(self.fixture + ".idx")
            self.run_cli("--execute")
            self.assertNotIn("GoogleChrome", " | ".join(self.actions()), piloted)

    def test_keep_app_needs_recorded_human_decision(self):
        rc, _, _ = self.run_cli("record", "--app", "Slack", "--decided-by", "auto:policy")
        self.assertEqual(rc, 3)
        rc, _, err = self.run_cli("record", "--app", "Slack", "--decided-by", "owner@example.com")
        self.assertEqual(rc, 0, err)
        self.readings([reading()])
        self.run_cli("--execute")
        acts = self.actions()
        self.assertIn("com.test.Slack", acts[-1])  # last: the asked step comes after everything else
        rec = [r for r in self.ledger("action") if r["target"] == "Slack"][0]
        self.assertEqual(rec["decided_by"], "owner@example.com")
        self.assertNotIn("Safari", " | ".join(acts))


    def test_safari_is_restarted_not_quit_with_its_tabs_saved_first(self):
        self.run_cli("record", "--app", "Safari", "--decided-by", "owner@example.com")
        self.readings([reading()])
        rc, out, err = self.run_cli("--execute")
        self.assertEqual(rc, 0, err)
        acts = self.actions()
        save = [n for n, a in enumerate(acts) if "tabs of w" in a][0]
        quit_ = [n for n, a in enumerate(acts) if 'com.test.Safari" to quit' in a][0]
        reopen = acts.index("open -b com.test.Safari")
        self.assertLess(save, quit_)
        self.assertLess(quit_, reopen)
        rec = [r for r in self.ledger("action") if r["target"] == "Safari"][0]
        self.assertEqual(rec["step"], "keep-apps-asked")
        with open(rec["tabs_file"]) as f:
            self.assertEqual(f.read(), "https://example.com/a\tTab A\n")
        self.assertIn("Reopen All Windows", out)

    def test_safari_under_the_web_content_threshold_is_not_restarted(self):
        self.run_cli("record", "--app", "Safari", "--decided-by", "owner@example.com")
        self.readings([reading(safari_web=2 * GB)])
        self.run_cli("--execute")
        self.assertNotIn("Safari", " | ".join(self.actions()))


class ZoomGuard(Case):
    def test_meeting_in_progress_refuses_before_anything(self):
        self.readings([reading(zoom=True)])
        rc, _, err = self.run_cli("--execute")
        self.assertEqual(rc, 2)
        self.assertIn("Zoom", err)
        self.assertEqual(self.actions(), [])
        self.assertEqual(len(self.ledger("refused")), 1)

    def test_meeting_starting_mid_run_stops_the_next_step(self):
        self.readings([reading(), reading(zoom=True)])
        rc, _, _ = self.run_cli("--execute")
        self.assertEqual(rc, 2)
        self.assertEqual(len(self.actions()), 1)

    def test_unknown_zoom_state_refuses(self):
        r = reading()
        r["zoom"] = {"in_meeting": None, "basis": "process table unreadable"}
        self.readings([r])
        rc, _, _ = self.run_cli("--execute")
        self.assertEqual(rc, 2)
        self.assertEqual(self.actions(), [])


class StopCondition(Case):
    def test_already_met_does_nothing(self):
        self.readings([reading(pressure=1, swap_pct=50)])
        rc, out, _ = self.run_cli("--execute")
        self.assertEqual(rc, 0)
        self.assertEqual(self.actions(), [])
        self.assertIn("stop_when holds", out)

    def test_stops_as_soon_as_met_and_ledgers_before_after(self):
        self.readings([reading(pressure=2, swap_pct=90), reading(pressure=1, swap_pct=80), reading(pressure=1, swap_pct=65)])
        rc, _, err = self.run_cli("--execute")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.actions()), 2)
        recs = self.ledger("action")
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0]["before"]["pressure_level"], 2)
        self.assertEqual(recs[0]["after"]["pressure_level"], 1)
        self.assertEqual(recs[1]["after"]["swap_used_bytes"], 65 * 100 * MB)
        self.assertTrue(recs[0]["policy_entry"].startswith("idle background services"))

    def test_pressure_alone_is_not_enough(self):
        self.assertFalse(mr.stop_met(reading(pressure=1, swap_pct=75), (1, 70.0)))
        self.assertFalse(mr.stop_met(reading(pressure=2, swap_pct=10), (1, 70.0)))
        self.assertTrue(mr.stop_met(reading(pressure=1, swap_pct=69), (1, 70.0)))

    def test_unparseable_stop_when_refuses(self):
        self.write_policy(dict(POLICY, stop_when="when it feels better"))
        self.readings([reading()])
        rc, _, err = self.run_cli("--execute")
        self.assertEqual(rc, 2)
        self.assertIn("stop_when", err)

    def test_status_line(self):
        self.readings([reading()])
        rc, out, _ = self.run_cli("status")
        self.assertEqual(rc, 0)
        self.assertTrue(out.startswith("memory NOT fine"))
        self.assertIn("kept: Safari", out)
        self.assertEqual(out.count("\n"), 1)


class Clock(Case):
    def test_small_orphans_are_skipped_with_a_reason(self):
        gs = default_groups() + [grp("orphan pid 77", kind="orphan", nbytes=1 * MB, root_pid=77)]
        plan = mr.build_plan(reading(groups=gs), POLICY, [])
        step = [s for s in plan if s["step"] == "orphan-sessions"][0]
        self.assertEqual([i["cmd"] for i in step["items"]], [["kill", "-TERM", "4304"]])
        self.assertTrue(any("77" in why for _, why in step["skipped"]))

    def test_utc_timestamps_are_read_as_utc_in_daylight_time(self):
        # a decision recorded 30 minutes before "now", in July, under a DST zone, must still be valid
        old = os.environ.get("TZ")
        os.environ["TZ"] = "America/Los_Angeles"
        time.tzset()
        try:
            now = calendar.timegm((2026, 7, 1, 12, 0, 0, 0, 0, 0))
            led = [{"kind": "decision", "decision": "shed", "app": "Slack", "decided_by": "o@example.com",
                    "ts": "2026-07-01T11:30:00Z"}]
            self.assertEqual(mr.human_decisions(led, now), {"Slack": "o@example.com"})
            led[0]["ts"] = "2026-06-30T23:00:00Z"  # 13 h old: expired
            self.assertEqual(mr.human_decisions(led, now), {})
            # a chrome tool_use 30 minutes ago counts; a tool listing never does
            tp = os.path.join(self.root, "t.jsonl")
            with open(tp, "w") as f:
                f.write(json.dumps({"type": "attachment", "timestamp": "2026-07-01T11:59:00Z",
                                    "tools": ["mcp__claude-in-chrome__navigate"], "x": "tool_use"}) + "\n")
            self.assertFalse(mc._recent_chrome_call(tp, now, 3600))
            with open(tp, "a") as f:
                f.write(json.dumps({"type": "assistant", "timestamp": "2026-07-01T11:30:00.000Z", "message": {"content": [
                    {"type": "tool_use", "name": "mcp__claude-in-chrome__navigate", "input": {}}]}}) + "\n")
            self.assertTrue(mc._recent_chrome_call(tp, now, 3600))
            self.assertFalse(mc._recent_chrome_call(tp, now + 7200, 3600))
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()


class Attribution(unittest.TestCase):
    def proc(self, pid, path, ppid=500, args=None, uid=None):
        return {"pid": pid, "ppid": ppid, "uid": os.getuid() if uid is None else uid, "age_s": 100, "path": path,
                "args": args or path}

    def test_webkit_attributed_by_responsible_pid_and_unattributed_reported(self):
        wk = "/System/Library/Frameworks/WebKit.framework/Versions/A/XPCServices/com.apple.WebKit.WebContent.xpc/Contents/MacOS/com.apple.WebKit.WebContent"
        home = os.path.expanduser("~")
        procs = {
            10: self.proc(10, "/Applications/Safari.app/Contents/MacOS/Safari", 1),
            11: self.proc(11, wk, 1),
            12: self.proc(12, wk, 1),
            20: self.proc(20, home + "/Library/Application Support/Claude/claude-code/2.1.330/abc/claude.app/Contents/MacOS/claude", 30),
            21: self.proc(21, "/usr/bin/python3", 20),
            30: self.proc(30, "/Applications/Claude.app/Contents/MacOS/Claude", 1),
            40: self.proc(40, "/bin/bash", 1, args="/bin/bash %s/.claude/jobs/deadbeef/tmp/watch.sh" % home),
            50: self.proc(50, home + "/.voicemode/services/kokoro/.venv/bin/python3", 49,
                          args=home + "/.voicemode/services/kokoro/.venv/bin/python3 uvicorn --port 8880"),
        }
        foot = {10: 100 * MB, 11: 1 * GB, 12: 300 * MB, 20: 500 * MB, 21: 50 * MB, 30: 1 * GB, 40: 1 * MB, 50: 1700 * MB}
        resp = {11: 10, 12: None}
        roster = [{"pid": 20, "kind": "interactive", "status": "busy", "sessionId": "s"},
                  {"id": "deadbeef", "kind": "background", "state": "done"}]
        groups, webkit = mc.group_processes(procs, foot, [], roster, resp=lambda p: resp.get(p))
        by = {g["app"]: g for g in groups}
        self.assertEqual(by["Safari"]["bytes"], 100 * MB + 1 * GB)
        self.assertEqual(webkit["attributed"], {"Safari": 1 * GB})
        self.assertEqual(webkit["unattributed_bytes"], 300 * MB)
        self.assertEqual(by["WebKit (unattributed)"]["kind"], "webkit-unattributed")
        self.assertEqual(by["Claude Code sessions"]["count"], 2)
        self.assertEqual(by["orphan pid 40"]["kind"], "orphan")
        self.assertEqual(by["voicemode kokoro"]["kind"], "service")
        mc.apply_keep(groups, POLICY, {"piloted": False, "basis": "x"})
        self.assertTrue(by["WebKit (unattributed)"]["keep"])
        self.assertTrue(by["Claude Code sessions"]["keep"])

    def test_live_background_job_is_not_orphaned(self):
        home = os.path.expanduser("~")
        procs = {40: self.proc(40, "/bin/bash", 1, args="/bin/bash %s/.claude/jobs/live1/tmp/watch.sh" % home)}
        roster = [{"id": "live1", "kind": "background", "state": "working"}]
        groups, _ = mc.group_processes(procs, {40: MB}, [], roster, resp=lambda p: None)
        self.assertFalse(any(g["kind"] == "orphan" for g in groups))
        groups, _ = mc.group_processes(procs, {40: MB}, [], None, resp=lambda p: None)
        self.assertFalse(any(g["kind"] == "orphan" for g in groups), "unreadable roster must not orphan anything")

    def test_parse_helpers(self):
        self.assertEqual(mc.parse_size("1756M"), 1756 * MB)
        self.assertEqual(mc.parse_size("12K+"), 12 * 1024)
        self.assertEqual(mc.parse_size("1.5G"), int(1.5 * GB))
        self.assertEqual(mc.parse_etime("08-14:49:41"), 8 * 86400 + 14 * 3600 + 49 * 60 + 41)
        self.assertEqual(mc.parse_etime("06:49"), 409)


if __name__ == "__main__":
    unittest.main()
