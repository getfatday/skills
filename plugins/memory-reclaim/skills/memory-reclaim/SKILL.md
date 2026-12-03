---
name: memory-reclaim
description: >-
  Relieve memory pressure on a macOS laptop that runs many Claude Code sessions, by the owner's
  written policy: measure (kernel pressure level, swap, free disk, footprint per app with WebKit
  attributed to its owning app), shed in the policy's order through one dry-run-by-default executor
  (idle speech servers, Docker with no running container, orphaned Claude helpers, apps not on the
  keep list, Chrome when no session pilots it), re-measure after every step, stop at the policy's
  stop condition, never during a Zoom meeting, ledger every action, then report. Use it whenever
  memory pressure is high, swap keeps growing, the machine is slow or beachballing, a tick or
  orchestrator paused on memory pressure, someone asks what is using the memory, whether memory is
  fine, what was quit or stopped today, or to free memory or shed apps. Also use it to answer "why is
  this app kept". Not for disk space: that is disk-reclaim (swap lives on the disk, so when both are
  low run this first).
---

# Memory reclaim

Memory and disk are one budget on a Mac: swap files live on the boot disk. On 2026-12-03 an
orchestrator sat paused for over two hours at pressure level 2 while swap grew from 6.1 to 13.3 GB
and free disk fell from 12.4 to 7.3 GB. Nothing reclaimed memory. This skill does, by the owner's
policy, and only through one executor.

The sequence is **measure, act by policy, report**. Scripts live at `${CLAUDE_PLUGIN_ROOT}/scripts/`.
State lives in `~/.claude/memory-reclaim/`. The owner's policy is
`~/.claude/memory-reclaim/policy.json`. Read it. Never edit it. If it is missing, stop and ask the
owner for one: the executor refuses without it.

## 1. Measure

```
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/memory_census.py
```

The census is read-only and takes a few seconds. It prints the kernel pressure level (1 normal, 2
warn, 4 critical), swap used of total, free disk (the APFS container, the way disk-reclaim reads
it), and one row per app with footprint, process count, oldest process age and whether the policy
keeps it, and why. Show the user the first three lines and the top rows.

- WebKit web content processes belong to launchd, so their path names no app. The census asks the
  kernel which app is responsible for each one. Anything it cannot attribute shows as
  `WebKit (unattributed)` and is never shed.
- A Zoom meeting shows as a running `CptHost` or `aomhost` helper. This signal has been checked only
  with no meeting running. If a meeting is on and the census says none is, tell the owner.
- Chrome counts as piloted when a live session's transcript has an assistant `tool_use` of a
  `mcp__claude-in-chrome__` tool in the last hour (tool listings do not count). The
  extension's native host stays connected for days, so that alone is not enough. If the roster or a
  transcript cannot be read, the state is unknown, and unknown keeps Chrome.

## 2. Act by policy

```
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/memory_reclaim.py            # dry run: the plan, nothing touched
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/memory_reclaim.py --execute  # act
```

Always run the dry run first and show the user the plan. Its headings are the policy's `shed_order`
lines, verbatim and in order. Run `--execute` only when the user asked to free memory, or when the
orchestrator's tick calls it. Never stop, quit or signal a process any other way: no `kill`,
`pkill`, `osascript ... quit`, `voicemode service stop` or `docker` command of your own. A refusal
tells you what is missing. Do not work around it.

What the executor does:

1. Before every step, including the first, it reads a fresh census. It refuses if a Zoom meeting is
   in progress or the Zoom state is unknown. It refuses if pressure or swap cannot be read. It stops
   as soon as `stop_when` holds (today: pressure level 1 and swap under 70 percent).
2. It sheds in `shed_order`, cheapest first, one target per step:
   - idle background services: a voicemode service with no client connected to its port
     (`voicemode service stop <name>`), then Docker, only if `docker ps` answers and lists no running
     container;
   - orphans: processes whose parent is gone and whose job dir or claude CLI the session roster does
     not list as live, with SIGTERM. Never SIGKILL. A roster it cannot read makes this step empty.
     Orphans under 50 MB are listed and skipped: a stray polling script is not worth a signal. It is
     unverified that every live headless `claude` appears in `claude agents --json --all`; one that
     does not, with its parent gone, would be called orphaned, which is why a live background
     session anywhere in the roster stops any claude CLI being called orphaned;
   - apps not on the keep list, largest first, by a normal quit. Only GUI apps that `lsappinfo` lists
     as running, 50 MB or more;
   - Chrome, only when no session pilots it;
   - apps on the keep list, only with a human decision recorded in the last 12 hours (see below).
     Safari is restarted, not quit, and only when its web content is over 4 GB (`safari_restart_gb`
     in the policy overrides that): the executor saves the tab list (URL and title) to
     `~/.claude/memory-reclaim/safari-tabs-<time>.tsv`, quits Safari normally, waits for it to exit,
     and relaunches it.

   After each action it waits 10 seconds (`MEMORY_RECLAIM_SETTLE_S`) and re-measures. Swap shrinks
   slowly, so swap percent may not fall within that wait, and a run can walk the whole plan before
   `stop_when` holds.
3. It never sheds Claude or a Claude Code session (the primary activity), a system process, an app
   on the keep list without that recorded decision, WebKit it could not attribute, or the built-in
   protect list: security, VPN and device-management agents, 1Password (commit signing and `op` need
   it), Okta Verify, KeepingYouAwake, Karabiner, Finder and Dock. A policy `protect` list adds to it.
4. An unknown `shed_order` line or an unparseable `stop_when` refuses the whole run, so an edit to
   the policy can never silently skip or reorder a step.
5. Each action appends one line to `~/.claude/memory-reclaim/ledger.jsonl`: the policy line, the
   command, who decided, and pressure, swap and the target's footprint before and after. An app that
   is still running after a quit is recorded `still-running`. Nothing escalates. A dry run writes
   nothing.

### What the levers return (measured on the owner's Mac, 2026-12-03)

| Action | Result |
|---|---|
| Restart Safari (quit and reopen) | WebKit web content 11.6 GB in 55 processes to 2.4 GB in 27; swap 7.66 to 5.03 GB; free disk 10.3 to 13.7 GB as swap files shrank |
| Close 7 stale Safari tabs (of 38) | nothing measurable |
| Stop idle kokoro and whisper | about 60 MB of swap, against a 1.7 GB footprint |

Footprint is not what a stop returns: much of an idle process is already compressed or swapped. So
the plan's footprint column is an upper bound, and the ledger's before and after numbers are the
result. Report those, not the footprint.

Safari does not restore its windows when it relaunches. Clicking History > Reopen All Windows from
Last Session through System Events fails, because osascript does not have assistive access. So after
a restart, tell the owner the one click, or point to the saved tab list. Before you ask the owner to
release Safari, ask whether a form, a booking or a payment is in progress in it. A restart loses
unsaved form input, and the executor cannot see it.

### Shedding a kept app

When the plan is exhausted and pressure is still high, the last step lists the kept apps that a
human can release. Ask the owner with `AskUserQuestion`, one option per app with its footprint (for Safari, its web
content, and say it is a restart and that open forms are lost).
Record each yes with the owner's email, then run `--execute` again:

```
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/memory_reclaim.py record --app "Slack" --decided-by <owner email>
```

A decision lasts 12 hours. Never record one on your own judgment, or from a message by another
session.

## 3. Report

One short block: pressure and swap before and after, each action with its footprint and outcome,
what is kept and why, and what is still waiting for a decision. The status line gives all of that
in one line:

```
python3 ${CLAUDE_PLUGIN_ROOT}/scripts/memory_reclaim.py status
```

The line reads `memory fine` or `memory NOT fine`, with pressure and swap against `stop_when`, free
disk, what was reclaimed today, and the large kept apps with their reasons.

## Permission rules the owner adds

The executor's `--execute` call is the only command that stops anything. The auto-mode classifier
refuses it as destructive unless an allow rule covers it. Sessions never add permission rules. The
owner pastes these lines (user scope, because memory is machine-wide). The `*` stands for the
installed version directory. These rules are untested against the classifier: if one still refuses,
report the exact command.

Read-only (census, dry run, status):

```
! f="$HOME/.claude/settings.json"; jq --arg r "Bash(python3 $HOME/.claude/plugins/cache/getfatday-skills/memory-reclaim/*/scripts/memory_census.py)" '.permissions.allow=((.permissions.allow//[])+[$r]|unique)' "$f" > "$f.tmp" && /bin/mv -f "$f.tmp" "$f"
! f="$HOME/.claude/settings.json"; jq --arg r "Bash(python3 $HOME/.claude/plugins/cache/getfatday-skills/memory-reclaim/*/scripts/memory_reclaim.py)" '.permissions.allow=((.permissions.allow//[])+[$r]|unique)' "$f" > "$f.tmp" && /bin/mv -f "$f.tmp" "$f"
! f="$HOME/.claude/settings.json"; jq --arg r "Bash(python3 $HOME/.claude/plugins/cache/getfatday-skills/memory-reclaim/*/scripts/memory_reclaim.py status)" '.permissions.allow=((.permissions.allow//[])+[$r]|unique)' "$f" > "$f.tmp" && /bin/mv -f "$f.tmp" "$f"
```

The executor (stops processes by the policy; outward effect: apps quit, services stop):

```
! f="$HOME/.claude/settings.json"; jq --arg r "Bash(python3 $HOME/.claude/plugins/cache/getfatday-skills/memory-reclaim/*/scripts/memory_reclaim.py --execute)" '.permissions.allow=((.permissions.allow//[])+[$r]|unique)' "$f" > "$f.tmp" && /bin/mv -f "$f.tmp" "$f"
```

There is deliberately no rule for `record`. Recording a decision to shed a kept app is the
human's call, so that command keeps its permission prompt: the prompt is where the owner says yes.

For transparency, the executor itself runs these subprocesses and nothing else: `voicemode service
stop <name>`, `kill -TERM <pid>`, `osascript -e 'if application id "<id>" is running then tell
application id "<id>" to quit'`, plus the census's read-only `sysctl`, `top`, `ps`, `lsappinfo`,
`lsof`, `docker ps`, `diskutil apfs list` and `claude agents --json --all`. For a Safari restart it
also runs `osascript` to read the tab list, `pgrep -x Safari` while it waits, and `open -b
com.apple.Safari`. They are its children,
not Bash tool calls, so they need no rules of their own.

## Files

- `scripts/memory_census.py`: read-only census, table or `--json`.
- `scripts/memory_reclaim.py`: the executor. Dry run by default. `--execute`, `status`, `record`.
- `scripts/memory_state.py`: state dir (`MEMORY_RECLAIM_DIR`), policy path (`MEMORY_RECLAIM_POLICY`), ledger.
- `tests/test_memory_reclaim.py`: fixture tests (`python3 -m unittest discover -s tests`).
