---
name: main-refresh
description: >-
  Keep a local main checkout equal to origin/main without losing any local work, for people who
  do their branch work in Claude worktrees. Classifies main as UP_TO_DATE, SAFE, BLOCKED, DIVERGED,
  LOCKED or SKIP before touching anything, fast-forwards only when no local file is in the way, and
  parks dirty files, colliding untracked files and local-only commits on an ordinary
  wip/main-<date>-<n> branch instead of stashing. Use this whenever local main is behind, dirty,
  stale or diverged from origin, when someone asks to sync main, refresh main, update local main
  after a merge, park main, or asks why their main is stale or still shows old files, when a
  fast-forward or pull on main fails, and whenever a hook has printed a MAIN_REFRESH or
  MAIN_REFRESH_FIX line in the conversation. Also use it when a worktree session cannot see a
  change that was just merged to origin/main. Do not use it for branch work in a worktree, and do
  not reach for git stash on main when this skill applies.
---

# main-refresh

Local main is a parity copy, not a workbench. For people who branch through Claude worktrees, the
main checkout is where a new session reads the project's hooks, rules, plugin list and CLAUDE.md.
It should always equal origin/main. Work happens on branches in `.claude/worktrees/`, lands through
a PR, and comes back to main only by fast-forward from origin.

This skill wraps one script. Run it, read the one MAIN_REFRESH line it prints, and act on the
MAIN_REFRESH_FIX line if there is one. The script decides safety before it changes anything, so
running `check` is always free.

## When the repository ships its own script

The hook runs the repository's `scripts/main-refresh.sh` when the repository has one, and the
plugin's copy only when it has none. It looks in two places: the main worktree and this checkout.
Check both:

```
main_wt="$(git worktree list --porcelain | awk '/^worktree /{print substr($0,10); exit}')"
ls "$main_wt/scripts/main-refresh.sh" scripts/main-refresh.sh
```

The repository ships the script when either path exists.

When the repository ships the script, every `MAIN_REFRESH` line in the conversation comes from that
script, not from the plugin's copy. Follow these rules there:

- Run a `MAIN_REFRESH_FIX` line as printed, from the root of the checkout whose copy the hook ran.
  That is the main worktree when it has `scripts/main-refresh-paths.txt`. Otherwise it is this
  checkout when it has `scripts/main-refresh.sh`, and the main worktree when it does not. The
  repository's lines use relative paths such as `scripts/main-refresh.sh unenroll`, so they fail
  from any other directory.
- Use the repository's `check`, `apply` and `park`. Do not run the plugin's copy in that repository.
  The plugin's `park` on a path the repository's script refused to move makes a full worktree and
  leaves the change only on a `wip/main-<date>-<n>` branch.
- Read the repository's own docs for lines this skill does not list, such as ENROLLED, SIPHONED,
  SIPHON_BLOCKED, RETIRED_CLEARED, DIRTY_MAIN, PARKED_WORK, DRAIN_PENDING and DRAIN_STUCK.
- The repository's `apply` can enroll, siphon and restore listed paths and remove a stale lock
  before it prints BLOCKED. A BLOCKED line there does not mean nothing changed.

The rest of this page describes the plugin's own copy only: the absolute-path claim for FIX lines,
the commands and states tables, the park section, the invariants, and the notes on what a hook
changed.

## Run it

From any checkout of the repository (the main checkout or any worktree):

```bash
bash "${CLAUDE_PLUGIN_ROOT}/scripts/main-refresh.sh" check
bash "${CLAUDE_PLUGIN_ROOT}/scripts/main-refresh.sh" apply
bash "${CLAUDE_PLUGIN_ROOT}/scripts/main-refresh.sh" park
bash "${CLAUDE_PLUGIN_ROOT}/scripts/main-refresh.sh" detect
```

`${CLAUDE_PLUGIN_ROOT}` only exists inside a hook or a skill's own execution. From a person's own
shell, run the resolved install path instead:

```bash
~/.claude/plugins/cache/getfatday-skills/main-refresh/<version>/scripts/main-refresh.sh check
```

You do not need to work out that path by hand: every `MAIN_REFRESH_FIX` line the script prints
carries its own absolute path, so copying a FIX line out of the conversation and running it always
works, wherever the plugin is installed.

With no command given, the script defaults to `check`. Any other command name is rejected up
front, before any git command runs: it prints `MAIN_REFRESH: SKIP unknown command '<cmd>'
(detect|check|apply|park)` and exits 50.

Every git call targets the main worktree, found from `git worktree list`, so the current directory
does not matter. Add `--quiet` to suppress the UP_TO_DATE line (the hook does this).

If origin/main looks stale, run `git fetch origin` first. The script reads the fetched ref and
never fetches on its own. The plugin's prompt hook fetches in the background once per five minutes.

## Commands and states

| Command | What it does | Prints | Exit |
| --- | --- | --- | --- |
| `detect` | Count Claude worktrees under `.claude/worktrees/` | `MAIN_REFRESH_WORKTREES: <n>` | 0 |
| `check` | Classify without changing anything | one state line, maybe a FIX line | state code |
| `apply` | Fast-forward main only when check says SAFE | `APPLIED` or the blocking state | 0 or state code |
| `park` | Move local work to a `wip/main-<date>-<n>` branch and worktree, then land main on origin/main | `PARKED` then `APPLIED`, or one `FAILED` line | 0, or 1 on FAILED |

States and exit codes:

| State | Exit | Meaning |
| --- | --- | --- |
| `UP_TO_DATE` | 0 | main already equals origin/main |
| `SAFE` | 0 | fast-forward will touch no dirty or untracked file |
| `APPLIED` | 0 | main moved to origin/main (apply or park) |
| `BLOCKED` | 20 | a dirty tracked file or an untracked file sits on a path upstream changed; each path is listed on a `MAIN_REFRESH_BLOCKING` line |
| `DIVERGED` | 30 | local main has commits origin/main does not; check and apply stop, park handles it |
| `LOCKED` | 40 | `.git/index.lock` is over an hour old with no git process running; the script never removes it |
| `SKIP` | 50 | not a git repository, no origin, no main branch, main checked out nowhere, origin/main not fetched, or an unknown command |
| `FAILED` | 1 | a git or perl step failed, or park could not capture or check a path; park stopped before it changed main |

## What park does

When `park` gets past its checks it prints at least two lines: PARKED, then the line of the step
that moves main. The PARKED line has a different shape depending on whether main was BLOCKED or DIVERGED.

`park` captures main's working tree straight into a commit through a temporary index, so main's
own index is never written. It carries every dirty tracked change (edits, deletions, renames, mode
changes, symlinks, a moved submodule pointer) and every untracked file that collides with upstream
or with a dirty tracked path, including file and directory collisions such as an untracked `foo`
where upstream adds `foo/bar`. It also carries what status does not show but `reset --hard` would
overwrite: an edit to an assume-unchanged file, a file removed with `git rm --cached` that is now
ignored, and a same-size edit made in the second the index was written. skip-worktree files stay
as they are. The PARKED count is the number of paths the parked commit changes. Before it clears main, it checks the copy twice: the parked worktree
must hold the same bytes as main, and a second capture must give the same tree.

On BLOCKED: creates the branch at the parked commit, with a worktree at
`.claude/worktrees/wip-main-<date>-<n>`, checks it, removes the colliding untracked files and
clears main's tracked changes, then fast-forwards main. Output is
`PARKED <n> path(s) on branch <branch> at <dir>` followed by the fast-forward's own line
(`APPLIED main fast-forwarded ...`, or a LOCKED/FAILED line if the fast-forward itself could not
complete).

On DIVERGED: the same branch is created at the current main HEAD, so every local-only commit is
reachable from it. Dirty and colliding files are committed on top when there are any. Main is
then reset to origin/main, because a fast-forward is impossible when histories differ. Output is
`PARKED <n> path(s) and <k> commit(s) on branch <branch> at <dir>` followed by
`APPLIED main reset to origin/main <sha>`, then a `WARNING` line that names the branch and says the
commits are now only on it and need a pull request, then a `MAIN_REFRESH_FIX` line with the
`git push -u origin <branch>` command.

Do not treat either PARKED line as the whole output: always read the lines after it too.

On FAILED: park stopped before it changed main. It prints one `MAIN_REFRESH: FAILED <reason>; main
left untouched` line, no PARKED and no APPLIED line, and exits 1. Main's HEAD, index and files,
colliding untracked files included, are exactly as they were. A branch or worktree it made for the
failed copy is removed again. The reason names the path when there is one: an unreadable file, a
nested git repository in the way of upstream, or a path whose bytes a clean filter or line-ending
setting (such as `core.autocrlf` with mixed line endings) would change.

A FAILED line that follows a PARKED line, or that names the parked branch, is different. The checks
passed and every byte is on that branch; only a later step (clearing main, the fast-forward, or the
reset to origin/main) did not finish.

The parked branch is an ordinary branch. Nothing about it is special: rebase it, cherry-pick from
it, open a PR from it, or delete it when it has served its purpose.

## Invariants

- Never stash. The stash stack is shared by every worktree and session, and a bare stash can be
  popped by someone else. Parking uses a branch, which has a name and an owner.
- Never delete a lock. A LOCKED state names the file and the age; removing it is the person's call.
  (The plugin's copy never removes a lock. A repository's script may remove a stale one.)
- Never reset without parking first. Main only moves after the bytes it would overwrite are in a
  commit on a named branch.
- Everything is reversible. Parked branches are plain branches; `git log <branch>` shows what was
  moved and `git worktree list` shows where.
- Every output line starts with `MAIN_REFRESH`, so hooks can forward it unchanged.

## What to tell the user after each state

- `UP_TO_DATE`: main is current. Say so in one line and move on.
- `SAFE`: run `apply` (or say the hook will on the next prompt). Report the new sha.
- `APPLIED`: report how many commits main moved and the sha. If a worktree session was waiting on
  a merged change, it can now see it from main.
- `BLOCKED`: name the colliding paths from the BLOCKING lines. Recommend `park`. Explain that park
  moves those files to a wip branch and worktree, then fast-forwards; nothing is deleted.
- `DIVERGED`: say how many local-only commits main has. Recommend `park`. Explain that park keeps
  every commit on a wip branch and then sets main to origin/main. Offer
  `git -C <main> log --oneline origin/main..HEAD` if they want to read the commits first.
- `PARKED`: give the branch name and worktree path. Say the work is committed there and main is
  now at origin/main. After a DIVERGED park the commits are only on that branch, so a pull request from it is the way
  to keep them. Ask whether they want that PR or to leave it.
- `FAILED` from park: say that nothing on main changed, and give the reason and the path from the
  line. Do not retry park until the cause is fixed: make the file readable, move the nested
  repository out of the checkout, or commit that file from a worktree instead.
- `LOCKED`: show the lock path and age. Ask before running the `rm` the FIX line suggests, and
  confirm no git command of theirs is running.
- `SKIP`: state the reason from the line (no origin, no main, not fetched). Run `git fetch origin`
  and rerun if the reason is an unfetched origin/main.

## Reading a FIX line

A `MAIN_REFRESH_FIX` line is a command followed by a `   # comment` explaining what it does, for
example:

```
MAIN_REFRESH_FIX: /path/to/main-refresh.sh park   # moves these into their own worktree, then fast-forwards main
```

If you copy the line and run it as-is that is fine; a shell treats `#` as a comment and ignores
the rest. But if you parse the line to extract the exact command (for a script, a hook, or a
string match), strip the trailing `# comment` first, or the comparison will not match.

## When a hook printed a MAIN_REFRESH line

The plugin's UserPromptSubmit hook runs `apply --quiet` on every prompt in repositories that have
at least one Claude worktree. An `APPLIED` line means main just moved; nothing to do. With the plugin's own copy, a `BLOCKED`
or `DIVERGED` line means the hook changed nothing and is asking for a decision. With a repository
script, it can already have changed other listed paths (see above). Surface the line
to the user, explain the state in one sentence, and offer the FIX command. Do not run `park`
without telling the user what it will move.
