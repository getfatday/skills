# memory-reclaim

Relieve memory pressure on a macOS laptop that runs many Claude Code sessions, by the owner's
written policy and through one executor.

Memory and disk are one budget on a Mac, because swap files live on the boot disk. This plugin is
the memory side of [disk-reclaim](../disk-reclaim): **measure** (pressure level, swap, free disk,
footprint per app, with WebKit web content attributed to the app that owns it), **act by policy**
(shed in the owner's order, cheapest first, re-measuring after every step and stopping at the
owner's stop condition), **report** (a ledger line per action, and a one-line status).

## Install

```
/plugin marketplace add getfatday/skills
/plugin install memory-reclaim@getfatday-skills
```

No hooks. Nothing runs until a session or a tick calls it.

## Policy

`~/.claude/memory-reclaim/policy.json` is the owner's file. The scripts read it and never write it:

| key | meaning |
|---|---|
| `keep` | app names never shed without a human decision recorded in the last 12 hours |
| `keep_while_in_use` | apps kept only while in use (Chrome: while a session pilots it) |
| `shed_order` | the steps, in order; each line must match a known step or the run refuses |
| `stop_when` | "kernel pressure level is N and swap used is under P percent" |
| `protect` | optional: more app names to treat like the built-in protect list |

## Commands

```
python3 scripts/memory_census.py [--json]          # read-only census
python3 scripts/memory_reclaim.py                  # dry run: the plan
python3 scripts/memory_reclaim.py --execute        # act
python3 scripts/memory_reclaim.py status           # one line: fine or not, reclaimed today, kept and why
python3 scripts/memory_reclaim.py record --app NAME --decided-by EMAIL
```

Exit codes: 0 done or dry run, 2 refused (Zoom meeting, unreadable numbers, unknown policy line,
lock held), 3 bad arguments. The permission rules the owner adds are in
`skills/memory-reclaim/SKILL.md`.

## Tests

```
cd plugins/memory-reclaim && python3 -m unittest discover -s tests
```

Fixture-only: PATH holds only fake commands, and the census is a scripted list of readings.
