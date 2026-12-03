#!/usr/bin/env python3
"""The only code in this plugin that stops anything. Dry run unless --execute.

Usage:
  memory_reclaim.py                     dry run: print the plan, in the policy's shed_order, write nothing
  memory_reclaim.py --execute           act on the plan, one step at a time, re-measuring after each
  memory_reclaim.py status              one line: memory fine or not, reclaimed today, kept and why
  memory_reclaim.py record --app NAME --decided-by EMAIL [--note TEXT]
                                        record a human decision to shed one kept app (keep list or
                                        protected) on the next --execute; valid for 12 hours

Policy: <state>/policy.json (the owner's file; read, never written). Its shed_order entries are prose;
each one is matched to a step by pattern below, and an entry no pattern matches makes the whole run
refuse, so a policy edit can never silently skip or reorder a step. Its stop_when is prose too, parsed
for "pressure level is N" and "swap used is under P percent"; anything else refuses.

Steps, by shed_order pattern:
  idle background services   voicemode services with no client on their port (`voicemode service stop
                             <name>`); Docker only when `docker ps` answers and lists no running container
                             (a normal quit of the app)
  finished or orphaned ...   processes whose parent is gone (ppid 1) and that belong to a job dir or claude
                             CLI the session roster does not list as live (SIGTERM, never SIGKILL);
                             a roster that cannot be read makes this step empty
  apps not on the keep list  GUI apps, largest first, by a normal quit (osascript ... to quit)
  Google Chrome when no ...  only when no live session made a claude-in-chrome call in the last hour;
                             unknown keeps Chrome
  apps on the keep list ...  only apps with a `record` decision by a human (an email) in the last 12 hours

Guards, checked before EVERY step, including the first, on a fresh census:
  - a Zoom meeting in progress (or a process table that cannot be read) refuses the run
  - stop_when already true ends the run
  - pressure or swap unknown refuses the run (it cannot tell whether shedding is needed)
  - the target must still be in the fresh census and still eligible; otherwise it is skipped
Never candidates: Claude and every Claude Code session (the primary activity), system processes, the
policy keep list, the built-in protect list (security, VPN, credential and desktop agents), WebKit the
census could not attribute, and anything it does not know how to stop.

Every executed action appends one line to <state>/ledger.jsonl with the policy entry, the command, who
decided (the policy file, or the human for a kept app), and pressure, swap and the target's footprint
before and after. A dry run writes nothing. Exit codes: 0 done or dry run, 2 refused, 3 bad arguments.
"""
import argparse
import calendar
import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import memory_census as mc  # noqa: E402
from memory_state import ledger_path, load_policy, policy_path, read_ledger, state_dir  # noqa: E402

DECISION_TTL_S = 12 * 3600
# Measured 2026-12-03: quitting and reopening Safari took its WebKit web content from 11.6 GB (55
# processes) to 2.4 GB (27) and swap from 7.66 to 5.03 GB; closing 7 stale tabs freed nothing
# measurable. So a kept browser is restarted, not quit, and only past this much web content.
RESTART_APPS = {"Safari"}
SAFARI_RESTART_GB = 4.0
SAFARI_TABS_SCRIPT = """set out to ""
tell application "Safari"
repeat with w in windows
repeat with t in tabs of w
set out to out & (URL of t) & (ASCII character 9) & (name of t) & linefeed
end repeat
end repeat
end tell
return out"""
MIN_BYTES = int(float(os.environ.get("MEMORY_RECLAIM_MIN_MB", "50")) * 1024 * 1024)  # apps below this are not worth a quit
STEP_PATTERNS = [
    ("idle-services", re.compile(r"(?i)idle background services")),
    ("orphan-sessions", re.compile(r"(?i)(finished|orphaned) claude code sessions")),
    ("non-keep-apps", re.compile(r"(?i)apps not on the keep list")),
    ("chrome", re.compile(r"(?i)google chrome when no session pilots it")),
    ("keep-apps-asked", re.compile(r"(?i)apps on the keep list.*ask")),
]


class Refuse(Exception):
    pass


def parse_shed_order(policy):
    steps = []
    for entry in (policy or {}).get("shed_order", []):
        for key, pat in STEP_PATTERNS:
            if pat.search(entry):
                steps.append((key, entry))
                break
        else:
            raise Refuse("shed_order entry not understood, refusing rather than skipping it: %r" % entry)
    if not steps:
        raise Refuse("policy has no shed_order")
    return steps


def parse_stop_when(policy):
    s = (policy or {}).get("stop_when", "")
    lv = re.search(r"(?i)pressure level is (\d+)", s)
    sw = re.search(r"(?i)swap used is under (\d+(?:\.\d+)?) percent", s)
    if not (lv and sw):
        raise Refuse("stop_when not understood, refusing: %r" % s)
    return int(lv.group(1)), float(sw.group(1))


def stop_met(c, stop):
    """True / False, or None when pressure or swap is unknown."""
    level, pct = stop
    p, sp = c.get("pressure_level"), mc.swap_pct(c)
    if p is None or sp is None:
        return None
    return p <= level and sp < pct


def human_decisions(ledger, now=None):
    now = now or time.time()
    ok = {}
    for r in ledger:
        if r.get("kind") != "decision" or r.get("decision") != "shed" or "@" not in r.get("decided_by", ""):
            continue
        try:
            t = calendar.timegm(time.strptime(r["ts"], "%Y-%m-%dT%H:%M:%SZ"))
        except (KeyError, ValueError):
            continue
        if now - t <= DECISION_TTL_S:
            ok[r["app"]] = r["decided_by"]
    return ok


def quit_cmd(g):
    """A normal quit, guarded so AppleScript never launches an app that already exited."""
    bid = g["bundle_id"]
    return ["osascript", "-e", 'if application id "%s" is running then tell application id "%s" to quit' % (bid, bid)]


def quittable(g):
    """Only a GUI app lsappinfo lists as running (bundle id and pid) can be quit; anything else that the
    census grouped under an app path (a framework's python, a helper) is not this tool's to stop."""
    return bool(g.get("bundle_id") and g.get("root_pid"))


def build_plan(c, policy, ledger, now=None):
    """Pure: census + policy + ledger -> [{step, entry, items:[{key, target, cmd, bytes, decided_by}], skipped:[...]}]."""
    steps = parse_shed_order(policy)
    kwiu = (policy or {}).get("keep_while_in_use", {})
    keep = set((policy or {}).get("keep", []))
    decisions = human_decisions(ledger, now)
    restart_floor = float((policy or {}).get("safari_restart_gb", SAFARI_RESTART_GB)) * 1e9
    by_policy = "policy:" + policy_path()
    plan = []
    for key, entry in steps:
        items, skipped = [], []
        groups = c.get("groups", [])
        if key == "idle-services":
            # speech servers before Docker: stopping a service is cheaper to undo than quitting an app
            for g in sorted(groups, key=lambda g: (g["app"] == "Docker", -g["bytes"])):
                if g["kind"] == "service":
                    if g.get("idle") is True:
                        items.append({"key": "svc:" + g["service"], "target": g["app"], "bytes": g["bytes"],
                                      "cmd": ["voicemode", "service", "stop", g["service"]], "why": g["idle_basis"]})
                    else:
                        skipped.append((g["app"], g.get("idle_basis", "idleness unknown")))
                elif g["app"] == "Docker":
                    n = g.get("running_containers")
                    if n == 0 and quittable(g):
                        items.append({"key": "app:Docker", "target": "Docker", "bytes": g["bytes"], "cmd": quit_cmd(g),
                                      "why": "docker ps lists no running container"})
                    elif n == 0:
                        skipped.append(("Docker", "no running GUI app to quit"))
                    else:
                        skipped.append(("Docker", "docker ps did not answer" if n is None else "%d running container(s)" % n))
        elif key == "orphan-sessions":
            if not c.get("roster_ok"):
                skipped.append(("orphan sessions", "session roster unreadable: nothing is called orphaned"))
            small = [g for g in groups if g["kind"] == "orphan" and g["bytes"] < MIN_BYTES]
            if small:
                skipped.append(("%d small orphan(s)" % len(small), "under the %d MB floor, not worth a signal: pids %s"
                                % (MIN_BYTES // (1024 * 1024), ",".join(str(g["root_pid"]) for g in small))))
            for g in groups:
                if g["kind"] == "orphan" and g["bytes"] >= MIN_BYTES:
                    items.append({"key": "pid:%d" % g["root_pid"], "target": g["app"], "bytes": g["bytes"],
                                  "cmd": ["kill", "-TERM", str(g["root_pid"])], "why": g.get("orphan_basis", "")})
        elif key == "non-keep-apps":
            for g in sorted(groups, key=lambda g: -g["bytes"]):
                if g["kind"] != "app" or g["app"] in kwiu or g["app"] == "Docker":
                    continue
                if g["keep"] or g["bytes"] < MIN_BYTES:
                    continue
                if not quittable(g):
                    skipped.append((g["app"], "not a running GUI app (no lsappinfo bundle id and pid)"))
                    continue
                items.append({"key": "app:" + g["app"], "target": g["app"], "bytes": g["bytes"], "cmd": quit_cmd(g),
                              "why": g["keep_basis"]})
        elif key == "chrome":
            for g in groups:
                if g["app"] in kwiu:
                    if g["keep"]:
                        skipped.append((g["app"], g["keep_basis"]))
                    elif not quittable(g):
                        skipped.append((g["app"], "not a running GUI app (no lsappinfo bundle id and pid)"))
                    else:
                        items.append({"key": "app:" + g["app"], "target": g["app"], "bytes": g["bytes"],
                                      "cmd": quit_cmd(g), "why": g["keep_basis"]})
        elif key == "keep-apps-asked":
            for g in sorted(groups, key=lambda g: -g["bytes"]):
                asked = g["app"] in keep or g["keep_basis"].startswith("protected") or (g["app"] in kwiu and g["keep"])
                if g["kind"] != "app" or not asked or g["bytes"] < MIN_BYTES:
                    continue
                if g["app"] in RESTART_APPS:
                    web = (c.get("webkit") or {}).get("attributed", {}).get(g["app"], g["bytes"])
                    if web < restart_floor:
                        skipped.append((g["app"], "web content %s is under the %s restart threshold" % (gb(web), gb(restart_floor))))
                        continue
                if g["app"] in decisions and quittable(g):
                    it = {"key": "app:" + g["app"], "target": g["app"], "bytes": g["bytes"], "cmd": quit_cmd(g),
                          "why": "human decision recorded", "decided_by": decisions[g["app"]]}
                    if g["app"] in RESTART_APPS:
                        it.update(key="restart:" + g["app"], restart=True, why="human decision recorded; restart, tab list saved first",
                                  cmd=["save tab list", "then"] + quit_cmd(g) + ["then", "open", "-b", g["bundle_id"]])
                    items.append(it)
                else:
                    skipped.append((g["app"], "%s; needs a recorded human decision: memory_reclaim.py record --app %r --decided-by <email>"
                                    % (g["keep_basis"], g["app"])))
        for it in items:
            it.setdefault("decided_by", by_policy)
        plan.append({"step": key, "entry": entry, "items": items, "skipped": skipped})
    return plan


def guard(c, stop):
    z = c.get("zoom", {})
    if z.get("in_meeting") is not False:
        raise Refuse("never during a Zoom meeting: %s" % z.get("basis", "zoom state unknown"))
    met = stop_met(c, stop)
    if met is None:
        raise Refuse("pressure or swap could not be read; cannot tell whether shedding is needed")
    return met


def snap(c, target=None):
    g = next((x for x in c.get("groups", []) if x["app"] == target), None) if target else None
    return {"pressure_level": c.get("pressure_level"), "swap_used_bytes": c.get("swap_used_bytes"),
            "swap_total_bytes": c.get("swap_total_bytes"), "target_bytes": g["bytes"] if g else 0,
            "target_present": g is not None}


def gb(b):
    return mc.gb(b)


def fmt_cmd(cmd):
    return " ".join(x if re.match(r"^[\w./:=-]+$", x) else "'%s'" % x.replace("'", "'\\''") for x in cmd)


def print_plan(c, plan, stop):
    met = stop_met(c, stop)
    sp = mc.swap_pct(c)
    print("now: pressure level %s, swap %s of %s (%s), disk free %s" % (
        c.get("pressure_level"), gb(c.get("swap_used_bytes")), gb(c.get("swap_total_bytes")),
        "?" if sp is None else "%.0f%%" % sp, gb(c.get("disk_free_bytes"))))
    print("stop_when (level <= %d and swap < %.0f%%): %s" % (stop[0], stop[1], {True: "met, --execute would do nothing",
          False: "not met", None: "unknown, --execute would refuse"}[met]))
    z = c.get("zoom", {})
    print("zoom guard: %s%s" % (z.get("basis"), "" if z.get("in_meeting") is False else ", --execute would refuse"))
    print("plan (dry run; --execute re-measures after each action and stops as soon as stop_when holds):")
    n = 0
    for i, s in enumerate(plan, 1):
        print("%d. %s" % (i, s["entry"]))
        for it in s["items"]:
            n += 1
            print("   - %-28s %8s  %s   [%s]" % (it["target"][:28], gb(it["bytes"]), fmt_cmd(it["cmd"]), it["why"]))
        for t, why in s["skipped"]:
            print("   x %-28s skip: %s" % (t[:28], why))
        if not s["items"] and not s["skipped"]:
            print("   (nothing)")
    print("%d action(s) planned." % n)


@contextlib.contextmanager
def lock():
    fd = os.open(os.path.join(state_dir(), "reclaim.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Refuse("another memory_reclaim.py --execute holds the lock")
        yield
    finally:
        os.close(fd)


def append_ledger(rec):
    with open(ledger_path(), "a") as f:
        f.write(json.dumps(rec) + "\n")


def run_action(cmd):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return p.returncode, (p.stderr or "").strip()[:300]
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except (FileNotFoundError, PermissionError) as e:
        return 127, str(e)


def restart_app(it, c):
    """Save the tab list, quit normally, wait for the app to exit, relaunch it. Safari does not restore
    its session on relaunch (measured), and clicking History > Reopen All Windows through System Events
    needs assistive access the CLI lacks, so the saved list is the record and the report tells the owner
    the one click. Returns (rc, err, tabs_file)."""
    g = next((x for x in c.get("groups", []) if x["app"] == it["target"]), None)
    if not g:
        return 1, "app no longer running", ""
    tabs = os.path.join(state_dir(), "%s-tabs-%s.tsv" % (it["target"].lower(), time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())))
    try:
        p = subprocess.run(["osascript", "-e", SAFARI_TABS_SCRIPT], capture_output=True, text=True, timeout=60)
    except (subprocess.TimeoutExpired, OSError) as e:
        return 1, "tab list not saved (%s); not restarted" % e, ""
    if p.returncode != 0:
        return p.returncode, "tab list not saved (%s); not restarted" % (p.stderr or "").strip()[:200], ""
    fd = os.open(tabs, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(p.stdout)
    rc, err = run_action(quit_cmd(g))
    if rc != 0:
        return rc, "quit failed: " + err, tabs
    exe = os.path.basename(g.get("bundle_path") or it["target"]).replace(".app", "") or it["target"]
    for _ in range(30):
        prc, _e = run_action(["pgrep", "-x", exe])
        if prc == 1:
            break
        time.sleep(1)
    else:
        return 1, "still running 30 s after quit; not relaunched", tabs
    rc, err = run_action(["open", "-b", g["bundle_id"]])
    return rc, ("relaunch failed: " + err) if rc else "", tabs


def execute(policy, stop, settle):
    with lock():
        c = mc.census()
        attempted = set()
        done = 0
        while True:
            if guard(c, stop):
                print("stop_when holds: pressure level %s, swap %.0f%%. Stopping after %d action(s)." % (
                    c["pressure_level"], mc.swap_pct(c), done))
                return 0
            plan = build_plan(c, policy, read_ledger())
            nxt = None
            for s in plan:
                for it in s["items"]:
                    if it["key"] not in attempted:
                        nxt = (s, it)
                        break
                if nxt:
                    break
            if not nxt:
                print("plan exhausted after %d action(s); stop_when still not met (pressure %s, swap %.0f%%)." % (
                    done, c["pressure_level"], mc.swap_pct(c)))
                return 0
            s, it = nxt
            attempted.add(it["key"])
            before = snap(c, it["target"])
            tabs = ""
            if it.get("restart"):
                rc, err, tabs = restart_app(it, c)
            else:
                rc, err = run_action(it["cmd"])
            time.sleep(settle)
            c = mc.census()
            after = snap(c, it["target"])
            outcome = "failed" if rc != 0 else ("still-running" if after["target_present"] and it["key"].startswith("app:") else "ok")
            if tabs:
                print("%s tab list saved to %s. It does not reopen its windows on its own: History > Reopen All "
                      "Windows from Last Session, or open the saved list." % (it["target"], tabs))
            done += 1
            rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "kind": "action", "step": s["step"],
                   "policy_entry": s["entry"], "target": it["target"], "cmd": it["cmd"], "decided_by": it["decided_by"],
                   "before": before, "after": after, "outcome": outcome, "rc": rc, "stderr": err,
                   "tabs_file": tabs}
            append_ledger(rec)
            print("%s: %s -> %s (pressure %s->%s, swap %s->%s, target %s->%s)" % (
                s["step"], it["target"], outcome, before["pressure_level"], after["pressure_level"],
                gb(before["swap_used_bytes"]), gb(after["swap_used_bytes"]), gb(before["target_bytes"]), gb(after["target_bytes"])))


def status(c, policy, stop):
    met = stop_met(c, stop)
    sp = mc.swap_pct(c)
    head = {True: "memory fine", False: "memory NOT fine", None: "memory unknown"}[met]
    today = time.strftime("%Y-%m-%d", time.gmtime())
    acts = [r for r in read_ledger() if r.get("kind") == "action" and r.get("ts", "").startswith(today)]
    ok = [r for r in acts if r.get("outcome") == "ok"]
    freed = sum((r["before"].get("target_bytes") or 0) - (r["after"].get("target_bytes") or 0) for r in ok)
    rec = "reclaimed today: %d action(s), ~%s footprint%s" % (len(ok), gb(freed),
          (" (" + ", ".join(r["target"] for r in ok) + ")") if ok else "")
    if len(acts) > len(ok):
        rec += ", %d not ok" % (len(acts) - len(ok))
    kept = [g for g in c.get("groups", []) if g.get("keep") and g["kind"] in ("app", "claude-sessions") and g["bytes"] >= 2e8]
    kept_s = "; ".join("%s %s (%s)" % (g["app"], gb(g["bytes"]), g["keep_basis"].split(";")[0]) for g in kept[:8])
    return "%s: pressure %s, swap %s (stop_when: level <= %d, swap < %.0f%%), disk free %s | %s | kept: %s" % (
        head, c.get("pressure_level"), "?" if sp is None else "%.0f%%" % sp, stop[0], stop[1],
        gb(c.get("disk_free_bytes")), rec, kept_s or "nothing large")


def main(argv=None):
    ap = argparse.ArgumentParser(description="memory-reclaim executor (dry run unless --execute)")
    ap.add_argument("cmd", nargs="?", choices=["plan", "status", "record"], default="plan")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--app")
    ap.add_argument("--decided-by")
    ap.add_argument("--note", default="")
    ap.add_argument("--json", action="store_true", help="plan as JSON (dry run only)")
    a = ap.parse_args(argv)
    settle = float(os.environ.get("MEMORY_RECLAIM_SETTLE_S", "10"))
    if a.cmd == "record":
        if not a.app or not a.decided_by or "@" not in a.decided_by:
            print("record needs --app and --decided-by <the human's email>", file=sys.stderr)
            return 3
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "kind": "decision", "app": a.app,
               "decision": "shed", "decided_by": a.decided_by, "note": a.note}
        append_ledger(rec)
        print(json.dumps(rec))
        return 0
    policy = load_policy()
    try:
        if policy is None:
            raise Refuse("policy file missing or unreadable: %s" % policy_path())
        stop = parse_stop_when(policy)
        if a.cmd == "status":
            print(status(mc.census(), policy, stop))
            return 0
        if a.execute:
            return execute(policy, stop, settle)
        c = mc.census()
        plan = build_plan(c, policy, read_ledger())
        if a.json:
            print(json.dumps({"stop_met": stop_met(c, stop), "zoom": c.get("zoom"), "plan": plan}, indent=1))
        else:
            print_plan(c, plan, stop)
        return 0
    except Refuse as e:
        print("refused: %s" % e, file=sys.stderr)
        if a.execute:
            with contextlib.suppress(OSError):
                append_ledger({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "kind": "refused", "reason": str(e)})
        return 2


if __name__ == "__main__":
    sys.exit(main())
