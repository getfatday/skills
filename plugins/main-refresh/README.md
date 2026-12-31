# main-refresh

Keep a local `main` checkout equal to `origin/main` without losing local work. Built for people
who do their branch work in Claude worktrees: main is a parity copy that sessions read hooks,
rules and CLAUDE.md from, not a workbench. The script decides safety before acting, fast-forwards
only when no local file is touched, and parks anything in the way on an ordinary branch.

## Install

```
claude plugin install main-refresh@getfatday-skills --scope user
```

## Commands

`${CLAUDE_PLUGIN_ROOT}` only resolves inside a hook or a skill's own execution. From a person's
shell, use the resolved install path instead:

```
~/.claude/plugins/cache/getfatday-skills/main-refresh/<version>/scripts/main-refresh.sh
```

Every `MAIN_REFRESH_FIX` line the script prints already carries its own absolute path (`self_path`
in the script), so copying a FIX line and running it always works, no matter where the plugin is
installed or which shell you are in.

```
bash "${CLAUDE_PLUGIN_ROOT}/scripts/main-refresh.sh" detect   # count Claude worktrees
bash "${CLAUDE_PLUGIN_ROOT}/scripts/main-refresh.sh" check    # classify, change nothing
bash "${CLAUDE_PLUGIN_ROOT}/scripts/main-refresh.sh" apply    # fast-forward only when SAFE
bash "${CLAUDE_PLUGIN_ROOT}/scripts/main-refresh.sh" park     # branch local work off, land main
```

With no argument, the script defaults to `check`. Any other command name is rejected before
anything else runs: it prints `SKIP unknown command '<cmd>' (detect|check|apply|park)` and exits 50.

States and exit codes: UP_TO_DATE 0, SAFE 0, APPLIED 0, BLOCKED 20, DIVERGED 30, LOCKED 40,
SKIP 50, FAILED 1. Every output line starts with `MAIN_REFRESH`. Works from the main checkout or any worktree.

Paths with spaces, quotes or other characters git quotes are handled: the script reads every path
from git NUL-delimited. A path with a newline or another control character is printed shell-quoted,
so each line still starts with `MAIN_REFRESH`. The script needs bash 3.2 or later and perl.

SKIP covers several reasons, all exit 50: not a git repository, no origin remote, no local main
branch, main checked out on some other branch, origin/main not fetched yet, or an unknown command.

A `MAIN_REFRESH_FIX` line ends with a `   # comment` after the command, explaining what the
command does. If you are consuming these lines programmatically and matching on the exact
command, strip the trailing `# comment` first.

## Hook

`UserPromptSubmit` runs `main-refresh-hook.sh`: skips cloud sessions, non-git directories and
repositories without an origin or a Claude worktree, debounces a background `git fetch` to once
per 300 s, then runs `apply --quiet` and forwards the output. Exit 0 on every path.

The hook runs the repository's own `scripts/main-refresh.sh` when it ships one, and the plugin's
copy only when it ships none. A copy that has `scripts/main-refresh-paths.txt` beside it wins, and
when both the working checkout and the main worktree have one, the main worktree's copy runs. When
neither has the paths file, the working checkout's copy runs, then the main worktree's. `detect`
always runs the plugin's copy. Test the choice with `bash plugins/main-refresh/tests/test-main-refresh.sh`.

`park` builds the parked commit from main's working tree through a temporary index, then checks it.
The temporary index is a copy of main's index that keeps its mtime, so git's racily-clean check
still applies. Assume-unchanged bits are cleared in the copy, and every file deleted in the index
but still on disk is captured, ignored or not. These are exactly the files `reset --hard` would
overwrite. The checkout of the parked worktree runs with hooks off.
The parked worktree must hold the same bytes as main, and a second capture must give the same tree.
Main is cleared only after both checks pass. When a path cannot be captured or checked (an
unreadable file, a nested repository in the way, a filter or line-ending setting that changes the
bytes), `park` prints one `MAIN_REFRESH: FAILED ...; main left untouched` line and exits 1. It
prints no PARKED or APPLIED line, and main's HEAD, index and files are exactly as they were. A
branch or worktree it made for the failed copy is removed again.

After `park` moves local-only commits off a diverged main, it prints a `WARNING` line naming the
branch and saying the commits are only on that branch and need a pull request, then a
`MAIN_REFRESH_FIX` line with the `git push -u origin <branch>` command.

When the repository ships its own script, every `MAIN_REFRESH` line you see comes from that
script. Run its FIX lines as printed from the root of the checkout whose copy the hook ran (the
main worktree when it has `scripts/main-refresh-paths.txt`, else this checkout when it has
`scripts/main-refresh.sh`, else the main worktree), use the repository's `check`,
`apply` and `park`, and do not run the plugin's copy there. The absolute-path claim for FIX lines,
the exit codes, the state list and the invariants on this page describe the plugin's copy only.

## Invariants

Never stash. Never delete a lock. Never reset main without parking first. Parked work lives on
`wip/main-<date>-<n>`, a plain branch with its own worktree under `.claude/worktrees/`, so every
step is reversible with ordinary git.

## Evidence

Vault hypotheses H-DRAFT-9977584e (plugin location independence) and H-DRAFT-d170cdbe (DIVERGED
park). Product-portfolio lab hypotheses H-DRAFT-42bcb836, cb3183ee and 8e6ccda1.
