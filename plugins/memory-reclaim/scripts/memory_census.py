#!/usr/bin/env python3
"""Read-only memory census for a macOS laptop. Never stops, quits or signals anything.

Reports, in one pass:
  - kernel memory pressure level (sysctl kern.memorystatus_vm_pressure_level: 1 normal, 2 warn, 4 critical)
  - swap used and total (sysctl vm.swapusage); swap files live on the boot disk, so memory and disk
    are one budget
  - free disk, read from the APFS container (diskutil apfs list), the way disk-reclaim reads it
  - memory footprint per app from `top -l 1 -o mem`, grouped by app, with process count, age of the
    oldest process, and whether the group is kept by the owner's policy (and why)
  - which app owns each WebKit web content process, and how much WebKit memory it could not attribute
  - whether a Zoom meeting is in progress, and whether a Claude session is piloting Chrome

Usage:
  memory_census.py            human table
  memory_census.py --json     the census as JSON (what memory_reclaim.py plans from)

Attribution: each process is grouped by the kernel's "responsible process" (the private but stable
libsystem call responsibility_get_pid_responsible_for_pid, the same one Activity Monitor uses), then
by the outermost .app bundle in its path. WebKit web content runs as an XPC service of launchd, so its
path names no app; the responsible pid is what ties it to Safari, Mail, Grammarly or a web view. When
that call fails, the process is counted under "WebKit (unattributed)" and the census says so.

Test seam: MEMORY_RECLAIM_FIXTURE=<file.json> makes census() return the reading at index
<file.json>.idx (default 0) of the file's "readings" list instead of measuring. The fake commands in the
tests advance the index, which is how a test scripts "pressure falls after this action".

Every external command has a timeout. A probe that fails yields None ("unknown"), never a guess; the
executor treats unknown as "do not act".
"""
import argparse
import calendar
import glob
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from memory_state import load_policy, policy_path  # noqa: E402

HOME = os.path.expanduser("~")
CLAUDE_CLI_RE = re.compile(r"(/claude-code/[^ ]*/claude\.app/Contents/MacOS/claude|/\.local/share/claude/versions/[^/ ]+|/\.local/bin/claude)$")
JOB_RE = re.compile(re.escape(os.path.join(HOME, ".claude", "jobs")) + r"/([A-Za-z0-9_-]+)/")
SERVICE_RE = re.compile(re.escape(os.path.join(HOME, ".voicemode", "services")) + r"/([A-Za-z0-9_-]+)/")
APP_RE = re.compile(r"^(.*?/([^/]+)\.app)(?:/|$)")
DEAD_STATES = {"done", "failed", "stopped", "cancelled", "canceled", "killed", "error", "exited"}
SYSTEM_PREFIXES = ("/System/", "/usr/", "/sbin/", "/bin/", "/Library/", "/private/", "/opt/homebrew/Cellar/")
# Apps the code never quits without a recorded human decision, on top of the policy's keep list:
# security, VPN and device-management agents, credential stores (commit signing and `op` need
# 1Password), and the shell of the desktop itself. A policy "protect" list adds to this.
BUILTIN_PROTECT = ["1Password", "Zscaler", "WireGuard", "PrivilegeManagement", "BeyondTrust", "ecAgent",
                   "Enterprise Connect", "CrowdStrike", "Falcon", "Jamf", "Self Service", "KeepingYouAwake",
                   "Karabiner", "Okta Verify", "Qualys", "Finder", "Dock", "SystemUIServer", "loginwindow", "WindowServer"]
CHROME = "Google Chrome"
PILOT_WINDOW_S = 3600


def run(cmd, timeout=20):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except (FileNotFoundError, PermissionError):
        return 127, "", "missing"


# ---------- machine-wide numbers ----------

def pressure_level():
    rc, out, _ = run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"], 5)
    try:
        return int(out.strip()) if rc == 0 else None
    except ValueError:
        return None


def _mb(s):
    m = re.match(r"([\d.]+)([KMG])", s)
    if not m:
        return None
    return float(m.group(1)) * {"K": 1 / 1024, "M": 1, "G": 1024}[m.group(2)] * 1024 * 1024


def swap_usage():
    """Return (used_bytes, total_bytes) or (None, None)."""
    rc, out, _ = run(["sysctl", "-n", "vm.swapusage"], 5)
    if rc != 0:
        return None, None
    t = re.search(r"total = (\S+)", out)
    u = re.search(r"used = (\S+)", out)
    if not (t and u):
        return None, None
    return _mb(u.group(1)), _mb(t.group(1))


def container_free():
    """Free bytes in the first APFS container (Capacity Not Allocated), or None. Same read as disk-reclaim."""
    rc, out, _ = run(["diskutil", "apfs", "list"], 30)
    if rc != 0:
        return None
    block = out.split("+-- Container", 2)[1] if "+-- Container" in out else out
    m = re.search(r"Capacity Not Allocated:\s+(\d+) B", block)
    return int(m.group(1)) if m else None


# ---------- processes ----------

def parse_size(s):
    """top's MEM column: 1756M, 12K, 2048B, 1.2G, with an optional +/- suffix."""
    m = re.match(r"^([\d.]+)([BKMGT]?)[+-]?$", s.strip())
    if not m:
        return 0
    return int(float(m.group(1)) * {"": 1, "B": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}[m.group(2)])


def top_footprints():
    """{pid: footprint bytes} from one `top -l 1 -o mem` sample (top truncates names; ps supplies them)."""
    rc, out, _ = run(["top", "-l", "1", "-o", "mem", "-stats", "pid,mem"], 30)
    if rc != 0:
        return None
    res = {}
    started = False
    for line in out.splitlines():
        parts = line.split()
        if parts[:2] == ["PID", "MEM"]:
            started = True
            continue
        if started and len(parts) >= 2 and parts[0].isdigit():
            res[int(parts[0])] = parse_size(parts[1])
    return res


def parse_etime(s):
    """ps etime [[dd-]hh:]mm:ss -> seconds."""
    days = 0
    if "-" in s:
        d, s = s.split("-", 1)
        days = int(d)
    parts = [int(x) for x in s.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    h, m, sec = parts
    return days * 86400 + h * 3600 + m * 60 + sec


def ps_table():
    """{pid: {ppid, uid, age_s, path, args}}. comm gives the full executable path; args the command line."""
    rc, out, _ = run(["ps", "-axww", "-o", "pid=,ppid=,uid=,etime=,comm="], 20)
    rc2, out2, _ = run(["ps", "-axww", "-o", "pid=,args="], 20)
    if rc != 0:
        return None
    args = {}
    for line in out2.splitlines():
        p = line.strip().split(None, 1)
        if p and p[0].isdigit():
            args[int(p[0])] = p[1] if len(p) > 1 else ""
    res = {}
    for line in out.splitlines():
        p = line.strip().split(None, 4)
        if len(p) < 5 or not p[0].isdigit():
            continue
        pid = int(p[0])
        try:
            age = parse_etime(p[3])
        except ValueError:
            age = 0
        res[pid] = {"pid": pid, "ppid": int(p[1]), "uid": int(p[2]), "age_s": age, "path": p[4],
                    "args": args.get(pid, p[4])}
    return res


_resp = None


def responsible_pid(pid):
    """The kernel's responsible process for pid, or None. Private libsystem call; wrapped so a missing
    symbol or a refusal degrades to 'unattributed', never to a crash."""
    global _resp
    try:
        if _resp is None:
            import ctypes
            f = ctypes.CDLL(None).responsibility_get_pid_responsible_for_pid
            f.restype = ctypes.c_int
            f.argtypes = [ctypes.c_int]
            _resp = f
        r = _resp(pid)
        return r if r > 0 else None
    except Exception:
        _resp = False if _resp is None else _resp
        return None


def lsappinfo_apps():
    """Registered apps: [{name, bundle_id, bundle_path, pid, type, coalition}] from `lsappinfo list`."""
    rc, out, _ = run(["lsappinfo", "list"], 20)
    if rc != 0:
        return None
    apps, cur = [], None
    for line in out.splitlines():
        m = re.match(r'^\s*\d+\) "(.*)" ASN:', line)
        if m:
            cur = {"name": m.group(1), "bundle_id": "", "bundle_path": "", "pid": None, "type": "", "coalition": []}
            apps.append(cur)
            continue
        if cur is None:
            continue
        m = re.search(r'bundleID="([^"]*)"', line)
        if m:
            cur["bundle_id"] = m.group(1)
        m = re.search(r'bundle path="([^"]*)"', line)
        if m:
            cur["bundle_path"] = m.group(1)
        m = re.search(r'pid = (\d+) type="([^"]*)"', line)
        if m:
            cur["pid"], cur["type"] = int(m.group(1)), m.group(2)
        m = re.search(r"coalition: \d+\s+\{([\d ]+)\}", line)
        if m:
            cur["coalition"] = [int(x) for x in m.group(1).split()]
    return apps


def roster():
    """`claude agents --json --all` as a list, or None when it fails (callers fail closed)."""
    rc, out, _ = run(["claude", "agents", "--json", "--all"], 30)
    if rc != 0:
        return None
    try:
        data = json.loads(out)
        return data if isinstance(data, list) else None
    except ValueError:
        return None


# ---------- guards ----------

def zoom_meeting(procs):
    """A Zoom meeting runs in its own helper process (CptHost; aomhost for some audio paths). Presence of
    either means a meeting is in progress. Verified only against the no-meeting case so far."""
    if procs is None:
        return {"in_meeting": None, "basis": "process table unreadable"}
    hits = [p["pid"] for p in procs.values() if os.path.basename(p["path"]) in ("CptHost", "aomhost")]
    if hits:
        return {"in_meeting": True, "basis": "Zoom meeting helper running (CptHost/aomhost pid %s)" % ",".join(map(str, hits))}
    return {"in_meeting": False, "basis": "no Zoom meeting helper (CptHost/aomhost) running"}


def _transcript_for(session_id):
    hits = glob.glob(os.path.join(HOME, ".claude", "projects", "*", session_id + ".jsonl"))
    return hits[0] if hits else None


def _recent_chrome_call(path, now, window):
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - 2 * 1024 * 1024))
            tail = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    last = None
    for line in tail.splitlines():
        if "mcp__claude-in-chrome__" not in line or '"tool_use"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        content = (d.get("message") or {}).get("content") if d.get("type") == "assistant" else None
        if not isinstance(content, list):
            continue
        if any(isinstance(x, dict) and x.get("type") == "tool_use" and str(x.get("name", "")).startswith("mcp__claude-in-chrome__")
               for x in content):
            m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", d.get("timestamp") or "")
            if m:
                last = m.group(1)
    if not last:
        return False
    t = calendar.timegm(time.strptime(last, "%Y-%m-%dT%H:%M:%S"))
    return (now - t) <= window


def chrome_pilot(procs, live_sessions, chrome_running, window=PILOT_WINDOW_S):
    """Is a Claude session piloting Chrome? The chrome-native-host process only shows the extension is
    connected (it stays up for days), and tool listings in a transcript name the chrome tools without
    using them, so the signal is an assistant tool_use whose name starts mcp__claude-in-chrome__ in a
    live session's transcript within the window. Returns {piloted: True|False|None, basis}. None means unknown, and
    unknown keeps Chrome."""
    if not chrome_running:
        return {"piloted": False, "basis": "Chrome not running"}
    if live_sessions is None:
        return {"piloted": None, "basis": "session roster unreadable"}
    host = any(os.path.basename(p["path"]) == "chrome-native-host" for p in (procs or {}).values())
    now = time.time()
    unknown = 0
    for s in live_sessions:
        sid = s.get("sessionId")
        tp = _transcript_for(sid) if sid else None
        if not tp:
            unknown += 1
            continue
        r = _recent_chrome_call(tp, now, window)
        if r:
            return {"piloted": True, "basis": "session %r made a claude-in-chrome call in the last %d min" % (s.get("name", sid), window // 60)}
        if r is None:
            unknown += 1
    basis = "no live session made a claude-in-chrome call in the last %d min" % (window // 60)
    if host:
        basis += " (extension native host connected)"
    if unknown:
        basis += "; %d live session transcript(s) not readable" % unknown
        return {"piloted": None, "basis": basis}
    return {"piloted": False, "basis": basis}


def port_idle(args):
    """For a service with --port N in its args: True when nothing holds an ESTABLISHED TCP connection
    to it, False when something does, None when unknown (no port, lsof failed)."""
    m = re.search(r"--port[ =](\d+)", args or "")
    if not m:
        return None
    rc, out, _ = run(["lsof", "-nP", "-iTCP:%s" % m.group(1), "-sTCP:ESTABLISHED"], 15)
    if rc == 0 and out.strip():
        return False
    if rc == 1 and not out.strip():
        return True
    return None


def docker_running_containers():
    rc, out, _ = run(["docker", "ps", "-q"], 8)
    if rc != 0:
        return None
    return len([x for x in out.splitlines() if x.strip()])


# ---------- grouping ----------

def outer_app(path):
    m = APP_RE.match(path or "")
    return (m.group(2), m.group(1)) if m else (None, None)


def is_claude_cli(p):
    return bool(CLAUDE_CLI_RE.search(p["path"]))


def live_roster(r):
    """(live interactive pids, live background ids, live session entries) from a roster list."""
    pids, ids, live = set(), set(), []
    for e in r or []:
        st = (e.get("state") or e.get("status") or "").lower()
        if st in DEAD_STATES:
            continue
        live.append(e)
        if e.get("pid"):
            pids.add(int(e["pid"]))
        if e.get("id"):
            ids.add(e["id"])
    return pids, ids, live


def group_processes(procs, foot, apps, r, resp=responsible_pid):
    """Group every process into one row per owner. Returns (groups, webkit summary).

    Order of attribution: (1) a claude CLI or any descendant of one -> "Claude Code sessions";
    (2) a ppid-1 process tied to a job dir or claude CLI the roster does not list as live -> orphan;
    (3) a voicemode service dir -> "voicemode <name>"; (4) the responsible process's outermost .app;
    (5) lsappinfo coalition membership; (6) the process's own outermost .app; (7) its executable name."""
    by_pid_app = {}
    for a in apps or []:
        for pid in [a["pid"]] + a["coalition"]:
            if pid and a["bundle_path"].rstrip("/").count(".app") == 1:
                by_pid_app.setdefault(pid, a)
    roster_ok = r is not None
    live_pids, live_ids, _ = live_roster(r)
    any_live_background = any(not e.get("pid") for e in live_roster(r)[2]) if roster_ok else True

    cli = {pid for pid, p in procs.items() if is_claude_cli(p)}

    def under_cli(pid):
        seen = 0
        while pid and pid in procs and seen < 64:
            if pid in cli:
                return pid
            pid = procs[pid]["ppid"]
            seen += 1
        return None

    groups = {}
    webkit = {"count": 0, "bytes": 0, "attributed": {}, "unattributed_bytes": 0, "unattributed_count": 0}

    def add(key, kind, p, extra=None):
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"app": key, "kind": kind, "bytes": 0, "count": 0, "oldest_age_s": 0,
                               "pids": [], "bundle_id": "", "bundle_path": "", "root_pid": None}
        b = foot.get(p["pid"], 0) if foot else 0
        g["bytes"] += b
        g["count"] += 1
        g["oldest_age_s"] = max(g["oldest_age_s"], p["age_s"])
        g["pids"].append(p["pid"])
        if extra:
            for k, v in extra.items():
                if v and not g.get(k):
                    g[k] = v
        return b

    for pid, p in procs.items():
        base = os.path.basename(p["path"])
        is_webkit = base.startswith("com.apple.WebKit") or "com.apple.WebKit.WebContent" in p["path"]
        # (2) orphans first: a ppid-1 process cannot be inside a live session's tree
        if p["ppid"] == 1 and p["uid"] == os.getuid():
            jm = JOB_RE.search(p["args"])
            if jm and roster_ok and jm.group(1) not in live_ids:
                add("orphan pid %d" % pid, "orphan", p, {"job_id": jm.group(1), "root_pid": pid,
                    "orphan_basis": "parent gone (ppid 1); job %s is not live in the roster" % jm.group(1)})
                continue
            if is_claude_cli(p) and roster_ok and pid not in live_pids and not any_live_background:
                add("orphan pid %d" % pid, "orphan", p, {"root_pid": pid,
                    "orphan_basis": "claude CLI with ppid 1, not in the roster, and no live background session"})
                continue
        # (1) Claude Code sessions and everything they spawned (MCP servers, hooks)
        if under_cli(pid):
            add("Claude Code sessions", "claude-sessions", p)
            continue
        # (3) voicemode services
        sm = SERVICE_RE.search(p["args"]) or SERVICE_RE.search(p["path"])
        if sm:
            add("voicemode " + sm.group(1), "service", p, {"service": sm.group(1)})
            g = groups["voicemode " + sm.group(1)]
            if "--port" in p["args"]:
                g["service_args"] = p["args"]
            continue
        # (4) responsible process's app
        name = bpath = None
        rp = resp(pid)
        if rp and rp != pid and rp in procs:
            name, bpath = outer_app(procs[rp]["path"])
        # (5) coalition
        if not name and pid in by_pid_app:
            a = by_pid_app[pid]
            name, bpath = outer_app(a["bundle_path"])
        # (6) own path
        if not name:
            name, bpath = outer_app(p["path"])
        if is_webkit:
            webkit["count"] += 1
        if not name:
            if is_webkit:
                b = add("WebKit (unattributed)", "webkit-unattributed", p)
                webkit["unattributed_bytes"] += b
                webkit["unattributed_count"] += 1
                continue
            kind = "system" if p["path"].startswith(SYSTEM_PREFIXES) or p["uid"] == 0 else "other"
            add(base or "?", kind, p)
            continue
        b = add(name, "app", p, {"bundle_path": bpath})
        if is_webkit:
            webkit["attributed"][name] = webkit["attributed"].get(name, 0) + b
        g = groups[name]
        if bpath and not g.get("bundle_id"):
            for a in apps or []:
                if a["bundle_path"].rstrip("/") == bpath:
                    g["bundle_id"], g["root_pid"], g["app_type"] = a["bundle_id"], a["pid"], a["type"]
                    break
    webkit["bytes"] = sum(webkit["attributed"].values()) + webkit["unattributed_bytes"]
    for g in groups.values():
        if g["kind"] == "app" and (g.get("bundle_path") or "").startswith(("/System/Library/", "/Library/", "/usr/")):
            g["kind"] = "system"
        if g["kind"] == "app" and any(procs[x]["uid"] == 0 for x in g["pids"]) and all(procs[x]["uid"] == 0 for x in g["pids"]):
            g["kind"] = "system"
    return sorted(groups.values(), key=lambda g: -g["bytes"]), webkit


def apply_keep(groups, policy, pilot):
    """Mark each group keep / not keep with a basis, from the policy and the built-in protect list."""
    keep = set((policy or {}).get("keep", []))
    kwiu = (policy or {}).get("keep_while_in_use", {})
    protect = BUILTIN_PROTECT + list((policy or {}).get("protect", []))
    for g in groups:
        k, basis = False, "not on the keep list"
        if g["kind"] in ("claude-sessions",) or g["app"] in ("Claude",):
            k, basis = True, "primary activity (policy: primary)"
        elif g["app"] in keep:
            k, basis = True, "policy keep list"
        elif g["app"] in kwiu:
            if pilot.get("piloted") is False:
                k, basis = False, "policy keeps it %s; %s" % (kwiu[g["app"]], pilot["basis"])
            else:
                k, basis = True, "policy keeps it %s; %s" % (kwiu[g["app"]], pilot["basis"])
        elif g["kind"] == "system":
            k, basis = True, "system process"
        elif any(re.search(r"(?i)(^|\W)" + re.escape(x) + r"($|\W)", g["app"]) for x in protect):
            k, basis = True, "protected (security, VPN, credential or desktop agent): needs an owner decision"
        elif g["kind"] == "webkit-unattributed":
            k, basis = True, "owner unknown: never shed"
        elif g["kind"] == "other":
            k, basis = True, "not an app, service or orphan this tool knows how to stop"
        g["keep"], g["keep_basis"] = k, basis
    return groups


def census():
    fx = os.environ.get("MEMORY_RECLAIM_FIXTURE")
    if fx:
        with open(fx) as f:
            readings = json.load(f)["readings"]
        try:
            idx = int(open(fx + ".idx").read().strip() or 0)
        except (OSError, ValueError):
            idx = 0
        return readings[min(idx, len(readings) - 1)]
    policy = load_policy()
    procs = ps_table()
    foot = top_footprints()
    apps = lsappinfo_apps()
    r = roster()
    _, _, live = live_roster(r)
    groups, webkit = group_processes(procs or {}, foot or {}, apps, r)
    chrome_running = any(g["app"] == CHROME for g in groups)
    pilot = chrome_pilot(procs, live if r is not None else None, chrome_running)
    apply_keep(groups, policy, pilot)
    for g in groups:
        if g["kind"] == "service":
            g["idle"] = port_idle(g.get("service_args", ""))
            g["idle_basis"] = {True: "no established connection to its port", False: "a client is connected to its port",
                               None: "idleness unknown (no port or lsof failed)"}[g["idle"]]
        if g["app"] == "Docker":
            n = docker_running_containers()
            g["running_containers"] = n
    used, total = swap_usage()
    return {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "pressure_level": pressure_level(),
        "swap_used_bytes": used, "swap_total_bytes": total,
        "disk_free_bytes": container_free(),
        "zoom": zoom_meeting(procs),
        "chrome": pilot,
        "roster_ok": r is not None,
        "policy_path": policy_path(), "policy_ok": policy is not None,
        "webkit": webkit,
        "groups": groups,
    }


def gb(b):
    return "?" if b is None else "%.1f GB" % (b / 1e9)


def age(s):
    return "%dd" % (s // 86400) if s >= 86400 else "%dh" % (s // 3600) if s >= 3600 else "%dm" % (s // 60)


def swap_pct(c):
    u, t = c.get("swap_used_bytes"), c.get("swap_total_bytes")
    return None if u is None or not t else 100.0 * u / t


def print_table(c, limit=30):
    sp = swap_pct(c)
    print("pressure level %s | swap %s of %s (%s) | disk free %s" % (
        c["pressure_level"], gb(c["swap_used_bytes"]), gb(c["swap_total_bytes"]),
        "?" if sp is None else "%.0f%%" % sp, gb(c["disk_free_bytes"])))
    print("zoom: %s | chrome: %s" % (c["zoom"]["basis"], c["chrome"]["basis"]))
    w = c["webkit"]
    attributed = ", ".join("%s %s" % (k, gb(v)) for k, v in sorted(w["attributed"].items(), key=lambda kv: -kv[1]))
    print("webkit: %d processes, %s; attributed: %s; unattributed: %s in %d" % (
        w["count"], gb(w["bytes"]), attributed or "none", gb(w["unattributed_bytes"]), w["unattributed_count"]))
    print("%-34s %9s %5s %6s  %s" % ("app", "footprint", "procs", "oldest", "kept?"))
    for g in c["groups"][:limit]:
        print("%-34s %9s %5d %6s  %s" % (g["app"][:34], gb(g["bytes"]), g["count"], age(g["oldest_age_s"]),
                                          ("keep: " if g["keep"] else "may shed: ") + g["keep_basis"]))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--limit", type=int, default=30)
    a = ap.parse_args()
    c = census()
    if a.json:
        print(json.dumps(c, indent=1))
    else:
        print_table(c, a.limit)
    return 0


if __name__ == "__main__":
    sys.exit(main())
