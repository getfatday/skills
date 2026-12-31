#!/usr/bin/env bash
# Shell tests for the main-refresh plugin. Run: bash plugins/main-refresh/tests/test-main-refresh.sh
#
# 1. Which main-refresh.sh the prompt hook runs, in five repository layouts.
# 2. What the plugin's own park prints after it parks commits from a diverged main.
# 3. Paths with spaces, quotes and control characters, and index states status does not show
#    (racily clean entries, assume-unchanged, removed-but-ignored files): check sees every
#    collision, and park either parks every byte or stops with FAILED and leaves main as it was.
#
# The script runs under the same bash as this file ("$BASH"), so
#   /bin/bash plugins/main-refresh/tests/test-main-refresh.sh
# exercises the bash 3.2 floor.
#
# Every scratch repository lives under one temporary directory that the script removes on exit.
# The hook is copied into a scratch "plugin" directory beside a stub main-refresh.sh, so the
# plugin's own copy is told apart from the repository's copies by what they print.

set -uo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/main-refresh-test.XXXXXX")"
tmp="$(cd "$tmp" && pwd -P)"
trap '/bin/chmod -R u+rwx "$tmp" 2>/dev/null; /bin/rm -rf "$tmp"' EXIT
# A scratch repository that failed to initialize must never resolve upward to a real checkout.
export GIT_CEILING_DIRECTORIES="$tmp"

# Keep git quiet and independent of the person's own configuration.
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null GIT_TERMINAL_PROMPT=0
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.com GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.com
unset CLAUDE_CODE_REMOTE

pass=0
fail=0
check() { # name expected actual
  if [[ "$2" == "$3" ]]; then pass=$((pass+1)); echo "ok   $1"
  else fail=$((fail+1)); echo "FAIL $1"; echo "     expected: $2"; echo "     actual:   $3"; fi
}

# ---- scratch plugin: the real hook plus a stub script that names itself ---------------------
plugin="$tmp/plugin/scripts"
mkdir -p "$plugin"
/bin/cp -f "$root/scripts/main-refresh-hook.sh" "$plugin/main-refresh-hook.sh"
cat >| "$plugin/main-refresh.sh" <<'EOF'
#!/usr/bin/env bash
case "${1:-}" in
  detect) echo "MAIN_REFRESH_WORKTREES: $(git worktree list --porcelain | awk '/^worktree /{print substr($0,10)}' | grep -c '/\.claude/worktrees/')" ;;
  *) echo "RAN plugin" ;;
esac
EOF

stub() { # path label
  mkdir -p "$(dirname "$1")"
  printf '#!/usr/bin/env bash\necho "RAN %s"\n' "$2" >| "$1"
}

# new_repo <name>: bare origin, a clone with one commit on main and one worktree under
# .claude/worktrees/w. Prints nothing; sets $main and $wt.
new_repo() {
  local name="$1"
  /usr/bin/git init -q --bare -b main "$tmp/$name-origin.git"
  /usr/bin/git clone -q "$tmp/$name-origin.git" "$tmp/$name" 2>/dev/null
  main="$tmp/$name"
  echo base >| "$main/README"
  /usr/bin/git -C "$main" add README
  /usr/bin/git -C "$main" commit -q -m base
  /usr/bin/git -C "$main" push -q origin main 2>/dev/null
  /usr/bin/git -C "$main" worktree add -q -b work "$main/.claude/worktrees/w" 2>/dev/null
  wt="$main/.claude/worktrees/w"
}

run_hook() { # cwd
  ( cd "$1" && bash "$plugin/main-refresh-hook.sh" </dev/null 2>&1 ); echo "exit=$?"
}

# ---- 1. which script runs -------------------------------------------------------------------
new_repo both
stub "$main/scripts/main-refresh.sh" main-worktree
echo x >| "$main/scripts/main-refresh-paths.txt"
stub "$wt/scripts/main-refresh.sh" working-checkout
echo x >| "$wt/scripts/main-refresh-paths.txt"
out="$(run_hook "$wt")"
check "paths file in both: the main worktree's copy runs" $'RAN main-worktree\nexit=0' "$out"

new_repo wtonly
stub "$main/scripts/main-refresh.sh" main-worktree          # old copy, no paths file beside it
stub "$wt/scripts/main-refresh.sh" working-checkout
echo x >| "$wt/scripts/main-refresh-paths.txt"
out="$(run_hook "$wt")"
check "paths file only in the working checkout: its copy runs" $'RAN working-checkout\nexit=0' "$out"

new_repo mainonly
stub "$main/scripts/main-refresh.sh" main-worktree
echo x >| "$main/scripts/main-refresh-paths.txt"
stub "$wt/scripts/main-refresh.sh" working-checkout         # old copy, no paths file beside it
out="$(run_hook "$wt")"
check "paths file only in the main worktree: its copy runs" $'RAN main-worktree\nexit=0' "$out"

new_repo nopaths
stub "$main/scripts/main-refresh.sh" main-worktree
stub "$wt/scripts/main-refresh.sh" working-checkout
out="$(run_hook "$wt")"
check "paths file nowhere: today's order, the working checkout's copy" $'RAN working-checkout\nexit=0' "$out"

new_repo none
out="$(run_hook "$wt")"
check "repository ships no copy: the plugin's copy runs" $'RAN plugin\nexit=0' "$out"

# ---- 1b. unchanged behavior of the hook -------------------------------------------------------
out="$( cd "$tmp" && bash "$plugin/main-refresh-hook.sh" </dev/null 2>&1; echo "exit=$?" )"
check "outside a git repository: silent, exit 0" "exit=0" "$out"

out="$( cd "$wt" && CLAUDE_CODE_REMOTE=true bash "$plugin/main-refresh-hook.sh" </dev/null 2>&1; echo "exit=$?" )"
check "cloud session: silent, exit 0" "exit=0" "$out"

out="$( cd "$wt" && echo '{"prompt":"hi"}' | bash "$plugin/main-refresh-hook.sh" 2>&1; echo "exit=$?" )"
check "JSON on stdin is consumed, exit 0" $'RAN plugin\nexit=0' "$out"

# A repository with no Claude worktree is skipped even when it ships a script.
/usr/bin/git init -q --bare -b main "$tmp/plain-origin.git"
/usr/bin/git clone -q "$tmp/plain-origin.git" "$tmp/plain" 2>/dev/null
stub "$tmp/plain/scripts/main-refresh.sh" repo
echo x >| "$tmp/plain/scripts/main-refresh-paths.txt"
out="$(run_hook "$tmp/plain")"
check "no Claude worktree: skipped, exit 0" "exit=0" "$out"

# A failing repository script still gives exit 0.
new_repo failing
mkdir -p "$main/scripts"
printf '#!/usr/bin/env bash\necho "MAIN_REFRESH: BLOCKED x"\nexit 20\n' >| "$main/scripts/main-refresh.sh"
echo x >| "$main/scripts/main-refresh-paths.txt"
out="$(run_hook "$main")"
check "script exit 20: line forwarded unchanged, hook exits 0" $'MAIN_REFRESH: BLOCKED x\nexit=0' "$out"

# ---- 2. park from a diverged main -------------------------------------------------------------
/usr/bin/git init -q --bare -b main "$tmp/dv-origin.git"
/usr/bin/git clone -q "$tmp/dv-origin.git" "$tmp/dv" 2>/dev/null
echo base >| "$tmp/dv/README"
/usr/bin/git -C "$tmp/dv" add README
/usr/bin/git -C "$tmp/dv" commit -q -m base
/usr/bin/git -C "$tmp/dv" push -q origin main 2>/dev/null
echo local >| "$tmp/dv/local.txt"
/usr/bin/git -C "$tmp/dv" add local.txt
/usr/bin/git -C "$tmp/dv" commit -q -m local-only
# Move origin/main ahead with a different commit so local main diverges.
/usr/bin/git clone -q "$tmp/dv-origin.git" "$tmp/dv-other" 2>/dev/null
echo up >| "$tmp/dv-other/up.txt"
/usr/bin/git -C "$tmp/dv-other" add up.txt
/usr/bin/git -C "$tmp/dv-other" commit -q -m upstream
/usr/bin/git -C "$tmp/dv-other" push -q origin main 2>/dev/null
/usr/bin/git -C "$tmp/dv" fetch -q origin
out="$( cd "$tmp/dv" && "$BASH" "$root/scripts/main-refresh.sh" park 2>&1; echo "exit=$?" )"
day="$(date -u +%Y-%m-%d)"
branch="wip/main-$day-1"
echo "$out" | sed 's/^/     | /'
case "$out" in *"PARKED 0 path(s) and 1 commit(s) on branch $branch"*) r=yes;; *) r=no;; esac
check "park names the branch in the PARKED line" yes "$r"
case "$out" in *"WARNING the 1 local-only commit(s) are now only on branch $branch"*"pull request"*) r=yes;; *) r=no;; esac
check "park says the commits are only on that branch and need a pull request" yes "$r"
case "$out" in *"MAIN_REFRESH_FIX: git -C "*"push -u origin $branch"*) r=yes;; *) r=no;; esac
check "park prints a push hint for the branch" yes "$r"
check "park still exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "the local-only commit is reachable from the parked branch" "local-only" "$(/usr/bin/git -C "$tmp/dv" log -1 --format=%s "$branch")"
check "main equals origin/main after park" "$(/usr/bin/git -C "$tmp/dv" rev-parse origin/main)" "$(/usr/bin/git -C "$tmp/dv" rev-parse main)"

# ---- 3. paths git quotes: spaces, quotes, control characters ---------------------------------
echo "== paths with spaces, quotes and control characters"
day="$(date -u +%Y-%m-%d)"
b="wip/main-$day-1"

# pk_repo <name>: bare origin, the main clone ($m) with a base commit, and a second clone ($up)
# that plays upstream. Both clones start equal to origin/main.
pk_repo() {
  /usr/bin/git init -q --bare -b main "$tmp/$1-origin.git"
  /usr/bin/git clone -q "$tmp/$1-origin.git" "$tmp/$1" 2>/dev/null
  m="$tmp/$1"
  up="$tmp/$1-up"
  echo base >| "$m/README"
  /usr/bin/git -C "$m" add README
  /usr/bin/git -C "$m" commit -q -m base
  /usr/bin/git -C "$m" push -q origin main 2>/dev/null
  /usr/bin/git clone -q "$tmp/$1-origin.git" "$up" 2>/dev/null
}
# base_commit: commit everything in $m as the shared base and bring $up to it.
base_commit() {
  /usr/bin/git -C "$m" add -A 2>/dev/null
  /usr/bin/git -C "$m" commit -q -m "base files"
  /usr/bin/git -C "$m" push -q origin main 2>/dev/null
  /usr/bin/git -C "$up" pull -q 2>/dev/null
}
# push_up: commit everything in $up, push it, and fetch it into $m.
push_up() {
  /usr/bin/git -C "$up" add -A 2>/dev/null
  /usr/bin/git -C "$up" commit -q -m upstream
  /usr/bin/git -C "$up" push -q origin main 2>/dev/null
  /usr/bin/git -C "$m" fetch -q origin
}
run_mr() { # dir command: runs the script under this file's bash; last line is exit=<n>
  ( cd "$1" || exit 99; "$BASH" "$root/scripts/main-refresh.sh" "$2" 2>&1 ); echo "exit=$?"
}
has() { case "$1" in *"$2"*) echo yes;; *) echo no;; esac; }
blob() { /usr/bin/git -C "$m" show "$1" 2>/dev/null || echo "<missing>"; }
# snap <dir>: HEAD, index, status and every file's bytes, to prove a failed park changed nothing.
snap() {
  ( cd "$1" || exit 1
    /usr/bin/git rev-parse HEAD
    /usr/bin/git ls-files -s -z | od -An -c
    /usr/bin/git status --porcelain -z --untracked-files=all -- . ':(exclude).claude/worktrees' | od -An -c
    find . \( -path ./.git -o -path ./.claude \) -prune -o \( -type f -o -type l \) -print0 \
      | sort -z | xargs -0 shasum 2>&1 | od -An -c
    find . \( -path ./.git -o -path ./.claude \) -prune -o -print0 | sort -z | xargs -0 ls -ld 2>&1 \
      | awk '{print $1, $NF}'
  )
}
no_wip() { [[ -z "$(/usr/bin/git -C "$m" branch --list 'wip/*')" && ! -e "$m/.claude/worktrees/wip-main-$day-1" ]] && echo yes || echo no; }
only_mr_lines() { # every line but the exit= marker starts with MAIN_REFRESH
  if printf '%s\n' "$1" | grep -v '^exit=' | grep -qv '^MAIN_REFRESH'; then echo no; else echo yes; fi
}

# 3a. Modified, staged-new, mode-changed and retargeted files whose names git quotes.
pk_repo q1
for f in plain.md "with space.md" 'say "hi".md' "it's here.md"; do echo a >| "$m/$f"; done
ln -s plain.md "$m/sym link"
base_commit
echo up >| "$up/up.txt"; push_up
for f in plain.md "with space.md" 'say "hi".md' "it's here.md"; do echo "EDIT $f" >| "$m/$f"; done
chmod +x "$m/it's here.md"
ln -sfn "with space.md" "$m/sym link"
echo staged >| "$m/new staged.md"; /usr/bin/git -C "$m" add "new staged.md"
out="$(run_mr "$m" park)"
check "3a park exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3a PARKED counts every path" yes "$(has "$out" "PARKED 6 path(s) on branch $b")"
check "3a APPLIED" yes "$(has "$out" "APPLIED main fast-forwarded 1 commit(s)")"
for f in plain.md "with space.md" 'say "hi".md' "it's here.md"; do
  check "3a parked edit of [$f]" "EDIT $f" "$(blob "$b:$f")"
  check "3a main back at base for [$f]" "a" "$(cat "$m/$f")"
done
check "3a parked staged new file" staged "$(blob "$b:new staged.md")"
check "3a parked mode change" 100755 "$(/usr/bin/git -C "$m" ls-tree "$b" -- "it's here.md" | awk '{print $1}')"
check "3a parked symlink target" "with space.md" "$(blob "$b:sym link")"
check "3a main at origin/main" "$(/usr/bin/git -C "$m" rev-parse origin/main)" "$(/usr/bin/git -C "$m" rev-parse HEAD)"

# 3b. check sees a dirty tracked file with a space or a quote that upstream also changed.
pk_repo q2
echo a >| "$m/with space.md"; echo a >| "$m/say \"hi\".md"; base_commit
echo up >| "$up/with space.md"; echo up >| "$up/say \"hi\".md"; push_up
echo local >| "$m/with space.md"; echo local >| "$m/say \"hi\".md"
out="$(run_mr "$m" check)"
check "3b check exits 20" "exit=20" "$(echo "$out" | tail -1)"
check "3b BLOCKED counts both" yes "$(has "$out" "2 local path(s) sit where upstream wrote")"
check "3b lists [with space.md] raw" yes "$(has "$out" "MAIN_REFRESH_BLOCKING: dirty tracked  with space.md")"
check "3b lists [say \"hi\".md] raw" yes "$(has "$out" 'MAIN_REFRESH_BLOCKING: dirty tracked  say "hi".md')"
out="$(run_mr "$m" apply)"
check "3b apply refuses, exit 20" "exit=20" "$(echo "$out" | tail -1)"
out="$(run_mr "$m" park)"
check "3b park exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3b parked local edit" local "$(blob "$b:with space.md")"
check "3b main has upstream" up "$(cat "$m/with space.md")"

# 3c. Deleted and renamed files with spaces; upstream edits the old name and renames another file.
pk_repo q3
echo del >| "$m/del me.md"; printf 'old\nline2\nline3\n' >| "$m/old name.md"
printf 'keep\nline2\nline3\n' >| "$m/keep me.md"; base_commit
printf 'old\nline2\nline3\nupstream\n' >| "$up/old name.md"
/usr/bin/git -C "$up" mv "keep me.md" "moved here.md"; push_up
/bin/rm "$m/del me.md"
/usr/bin/git -C "$m" mv "old name.md" "new name.md"; echo renamed >> "$m/new name.md"
echo "local edit" >> "$m/keep me.md"
out="$(run_mr "$m" check)"
check "3c check exits 20" "exit=20" "$(echo "$out" | tail -1)"
check "3c local rename of a path upstream edited is blocking" yes "$(has "$out" "dirty tracked  old name.md")"
check "3c local edit of a path upstream renamed is blocking" yes "$(has "$out" "dirty tracked  keep me.md")"
out="$(run_mr "$m" park)"
check "3c park exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3c parked deletion" "<missing>" "$(blob "$b:del me.md")"
check "3c parked rename drops the old name" "<missing>" "$(blob "$b:old name.md")"
check "3c parked rename keeps the new bytes" $'old\nline2\nline3\nrenamed' "$(blob "$b:new name.md")"
check "3c parked edit of the upstream-renamed file" $'keep\nline2\nline3\nlocal edit' "$(blob "$b:keep me.md")"
check "3c main has upstream's old name" $'old\nline2\nline3\nupstream' "$(cat "$m/old name.md")"

# 3d. Colliding untracked files with a space and a quote.
pk_repo q4
echo up >| "$up/new file.md"; echo up >| "$up/q\"uote.md"; push_up
echo LOCAL >| "$m/new file.md"; echo LOCAL >| "$m/q\"uote.md"
out="$(run_mr "$m" check)"
check "3d check exits 20" "exit=20" "$(echo "$out" | tail -1)"
check "3d lists [new file.md] raw" yes "$(has "$out" "MAIN_REFRESH_BLOCKING: untracked      new file.md")"
check "3d lists [q\"uote.md] raw" yes "$(has "$out" 'MAIN_REFRESH_BLOCKING: untracked      q"uote.md')"
out="$(run_mr "$m" park)"
check "3d park exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3d parked untracked [new file.md]" LOCAL "$(blob "$b:new file.md")"
check "3d parked untracked [q\"uote.md]" LOCAL "$(blob "$b:q\"uote.md")"
check "3d main has upstream" up "$(cat "$m/new file.md")"

# 3e. File/directory collisions, fast-forward: untracked file where upstream adds a directory,
#     untracked file inside a directory where upstream adds a file.
pk_repo q5
mkdir -p "$up/foo dir"; echo up >| "$up/foo dir/bar"; echo up >| "$up/x dir"; push_up
echo LOCAL1 >| "$m/foo dir"; mkdir -p "$m/x dir"; echo LOCAL2 >| "$m/x dir/inner"
out="$(run_mr "$m" check)"
check "3e check exits 20" "exit=20" "$(echo "$out" | tail -1)"
check "3e untracked file under an upstream directory is blocking" yes "$(has "$out" "untracked      foo dir")"
check "3e untracked file inside an upstream file's path is blocking" yes "$(has "$out" "untracked      x dir/inner")"
out="$(run_mr "$m" park)"
check "3e park exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3e APPLIED" yes "$(has "$out" "APPLIED main fast-forwarded")"
check "3e parked [foo dir]" LOCAL1 "$(blob "$b:foo dir")"
check "3e parked [x dir/inner]" LOCAL2 "$(blob "$b:x dir/inner")"
check "3e main has upstream [x dir]" up "$(cat "$m/x dir")"

# 3f. The same collisions on a DIVERGED main, where reset --hard origin/main would delete them.
pk_repo q6
echo local >| "$m/local.txt"; /usr/bin/git -C "$m" add local.txt; /usr/bin/git -C "$m" commit -q -m local-only
mkdir -p "$up/foo dir"; echo up >| "$up/foo dir/bar"; echo up >| "$up/x dir"; push_up
echo LOCAL1 >| "$m/foo dir"; mkdir -p "$m/x dir"; echo LOCAL2 >| "$m/x dir/inner"
out="$(run_mr "$m" park)"
check "3f park exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3f PARKED counts both paths and the commit" yes "$(has "$out" "PARKED 2 path(s) and 1 commit(s) on branch $b")"
check "3f parked [foo dir]" LOCAL1 "$(blob "$b:foo dir")"
check "3f parked [x dir/inner]" LOCAL2 "$(blob "$b:x dir/inner")"
check "3f parked local-only commit" local "$(blob "$b:local.txt")"
check "3f main equals origin/main" "$(/usr/bin/git -C "$m" rev-parse origin/main)" "$(/usr/bin/git -C "$m" rev-parse HEAD)"

# 3g. A tracked file replaced locally by an untracked directory: reset --hard HEAD would delete it.
pk_repo q7
echo tracked >| "$m/t f"; base_commit
echo up >| "$up/up.txt"; push_up
/bin/rm "$m/t f"; mkdir "$m/t f"; echo inner >| "$m/t f/inner"
out="$(run_mr "$m" park)"
check "3g park exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3g parked [t f/inner]" inner "$(blob "$b:t f/inner")"
check "3g main has the tracked file back" tracked "$(cat "$m/t f")"

# 3h. A tracked file removed from the index but edited on disk (D  f and ?? f).
pk_repo q8
echo old >| "$m/c f.md"; base_commit
echo up >| "$up/up.txt"; push_up
/usr/bin/git -C "$m" rm -q --cached "c f.md"; echo edited >| "$m/c f.md"
out="$(run_mr "$m" park)"
check "3h park exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3h parked the bytes on disk" edited "$(blob "$b:c f.md")"

# 3i. A path with a newline: printed escaped, every line still starts with MAIN_REFRESH, parked.
pk_repo q9
nl=$'line\nbreak.md'
echo up >| "$up/$nl"; push_up
echo LOCAL >| "$m/$nl"
out="$(run_mr "$m" check)"
check "3i check exits 20" "exit=20" "$(echo "$out" | tail -1)"
check "3i every line starts with MAIN_REFRESH" yes "$(only_mr_lines "$out")"
check "3i the path is printed escaped" yes "$(has "$out" "untracked      $(printf '%q' "$nl")")"
out="$(run_mr "$m" park)"
check "3i park exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3i park output lines all start with MAIN_REFRESH" yes "$(only_mr_lines "$out")"
check "3i parked the newline path" LOCAL "$(blob "$b:$nl")"

# 3j. Submodules: dirty contents alone do not make park fail; a moved pointer is parked.
pk_repo q10
mkdir "$m/sub"; ( cd "$m/sub" && /usr/bin/git init -q && echo s >| s && /usr/bin/git add s && /usr/bin/git commit -q -m s )
echo a >| "$m/plain.md"; base_commit
echo up >| "$up/up.txt"; push_up
echo dirty >| "$m/sub/s"; echo edit >| "$m/plain.md"
out="$(run_mr "$m" park)"
check "3j park with a dirty-content submodule exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3j PARKED counts only the edited file" yes "$(has "$out" "PARKED 1 path(s)")"
check "3j the submodule's dirty edit is untouched" dirty "$(cat "$m/sub/s")"
pk_repo q11
mkdir "$m/sub"; ( cd "$m/sub" && /usr/bin/git init -q && echo s >| s && /usr/bin/git add s && /usr/bin/git commit -q -m s )
base_commit
echo up >| "$up/up.txt"; push_up
( cd "$m/sub" && echo s2 >| s && /usr/bin/git commit -q -am s2 )
out="$(run_mr "$m" park)"
check "3j park with a moved submodule pointer exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3j parked the new submodule pointer" "$(/usr/bin/git -C "$m/sub" rev-parse HEAD)" "$(/usr/bin/git -C "$m" rev-parse "$b:sub")"

# 3k. Capture failure: an unreadable colliding untracked file. park stops before clearing.
if [[ "$(id -u)" != 0 ]]; then
  pk_repo f1
  echo a >| "$m/with space.md"; base_commit
  echo up >| "$up/locked file.md"; push_up
  echo LOCAL >| "$m/locked file.md"; chmod 000 "$m/locked file.md"
  echo local >| "$m/with space.md"
  before="$(snap "$m")"
  out="$(run_mr "$m" park)"
  check "3k park exits non-zero" yes "$([[ "$(echo "$out" | tail -1)" != "exit=0" ]] && echo yes || echo no)"
  check "3k prints a FAILED line" yes "$(has "$out" "MAIN_REFRESH: FAILED")"
  check "3k prints no PARKED" no "$(has "$out" PARKED)"
  check "3k prints no APPLIED" no "$(has "$out" APPLIED)"
  check "3k main HEAD, index and files unchanged" "$before" "$(snap "$m")"
  check "3k leaves no wip branch or worktree" yes "$(no_wip)"
  chmod 644 "$m/locked file.md"
  check "3k the colliding untracked file is still there" LOCAL "$(cat "$m/locked file.md")"
fi

# 3l. Copy check: a lossy clean filter (mixed line endings with autocrlf) stops park.
pk_repo f2
printf 'one\ntwo\n' >| "$m/mixed file.txt"; base_commit
echo up >| "$up/up.txt"; push_up
/usr/bin/git -C "$m" config core.autocrlf true
printf 'one\r\ntwo\nthree\n' >| "$m/mixed file.txt"
before="$(snap "$m")"
out="$(run_mr "$m" park)"
check "3l park exits non-zero" yes "$([[ "$(echo "$out" | tail -1)" != "exit=0" ]] && echo yes || echo no)"
check "3l prints a FAILED line" yes "$(has "$out" "MAIN_REFRESH: FAILED")"
check "3l prints no PARKED or APPLIED" nono "$(has "$out" "APPLIED")$(has "$out" "PARKED")"
check "3l main HEAD, index and files unchanged" "$before" "$(snap "$m")"
check "3l leaves no wip branch or worktree" yes "$(no_wip)"

# 3m. A colliding nested repository cannot be captured as files: park refuses.
pk_repo f3
mkdir -p "$up/nest"; echo up >| "$up/nest/readme"; push_up
mkdir "$m/nest"; ( cd "$m/nest" && /usr/bin/git init -q && echo n >| n && /usr/bin/git add n && /usr/bin/git commit -q -m n )
out="$(run_mr "$m" check)"
check "3m check exits 20" "exit=20" "$(echo "$out" | tail -1)"
before="$(snap "$m")"
out="$(run_mr "$m" park)"
check "3m park exits non-zero" yes "$([[ "$(echo "$out" | tail -1)" != "exit=0" ]] && echo yes || echo no)"
check "3m prints a FAILED line naming the nested repository" yesyes "$(has "$out" "MAIN_REFRESH: FAILED")$(has "$out" "nest")"
check "3m main unchanged" "$before" "$(snap "$m")"
check "3m leaves no wip branch or worktree" yes "$(no_wip)"

# 3n. Case-insensitive names on a DIVERGED main: an untracked Up.TXT where upstream adds up.txt.
pk_repo q12
/usr/bin/git -C "$m" config core.ignorecase true
echo local >| "$m/local.txt"; /usr/bin/git -C "$m" add local.txt; /usr/bin/git -C "$m" commit -q -m local-only
echo up >| "$up/up.txt"; push_up
echo MINE >| "$m/Up.TXT"
out="$(run_mr "$m" park)"
check "3n park exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3n parked the case-folded collision" MINE "$(blob "$b:Up.TXT")"

# 3o. A leftover directory at the next worktree path: park takes the next free name.
pk_repo q13
echo a >| "$m/with space.md"; base_commit
echo up >| "$up/up.txt"; push_up
mkdir -p "$m/.claude/worktrees/wip-main-$day-1"; echo x >| "$m/.claude/worktrees/wip-main-$day-1/x"
echo edit >| "$m/with space.md"
out="$(run_mr "$m" park)"
check "3o park exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3o park used the next free name" yes "$(has "$out" "on branch wip/main-$day-2 at")"
check "3o no branch for the taken name" "" "$(/usr/bin/git -C "$m" branch --list "wip/main-$day-1")"
check "3o parked the edit" edit "$(blob "wip/main-$day-2:with space.md")"

# 3p. Racy index (F1): a same-size edit in the second main's index was written, while status cannot
#     refresh main's index (GIT_OPTIONAL_LOCKS=0). Only git's racily-clean check sees the edit, so
#     the temporary index must keep main's index mtime. Made deterministic with touch -r.
pk_repo r1
printf 'k\n' >| "$m/k"; touch -t 202001010000 "$m/k"; base_commit
/usr/bin/git -C "$m" config core.trustctime false
echo up >| "$up/n"; push_up
echo mine-n >| "$m/n"
touch -r "$m/k" "$tmp/r1-ref"
printf 'K\n' >| "$m/k"
touch -r "$tmp/r1-ref" "$m/k"
touch -r "$tmp/r1-ref" "$m/.git/index"
out="$( export GIT_OPTIONAL_LOCKS=0; run_mr "$m" park )"
check "3p park exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3p parked the racily clean same-size edit" K "$(blob "$b:k")"
check "3p parked the colliding untracked file" mine-n "$(blob "$b:n")"

# 3q. A file removed from the index whose path is now ignored (F2): status shows only "D  cfg",
#     yet reset --hard would overwrite the bytes on disk. A directory at such a path is fine.
pk_repo r2
echo cfg-base >| "$m/cfg"; echo dd-base >| "$m/dd"; echo a >| "$m/a"; base_commit
echo up >| "$up/up.txt"; push_up
/usr/bin/git -C "$m" rm -q --cached cfg; echo cfg >| "$m/.gitignore"; echo SECRET >| "$m/cfg"
/usr/bin/git -C "$m" rm -q --cached dd; /bin/rm "$m/dd"; mkdir "$m/dd"; echo inner >| "$m/dd/in"
echo edit >| "$m/a"
out="$(run_mr "$m" park)"
check "3q park exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3q parked the ignored file's bytes" SECRET "$(blob "$b:cfg")"
check "3q parked the file inside the directory" inner "$(blob "$b:dd/in")"
check "3q parked the other edit" edit "$(blob "$b:a")"

# 3r. The PARKED count is the number of paths on the parked commit (F7): D cfg + ?? cfg is one path.
pk_repo r3
echo cfg-base >| "$m/cfg"; echo a >| "$m/a"; base_commit
echo up >| "$up/up.txt"; push_up
/usr/bin/git -C "$m" rm -q --cached cfg; echo e >| "$m/cfg"; echo mine >| "$m/a"
out="$(run_mr "$m" park)"
check "3r park exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3r PARKED says 2 paths" yes "$(has "$out" "PARKED 2 path(s) on branch $b")"
check "3r the parked commit holds 2 paths" 2 "$(/usr/bin/git -C "$m" diff-tree -r --name-only "$b^" "$b" | wc -l | tr -d ' ')"

# 3s. assume-unchanged (F3): status hides the edit, reset --hard overwrites it. skip-worktree is kept.
pk_repo r4
echo cfg-base >| "$m/cfg"; echo s-base >| "$m/s"; echo a >| "$m/a"; base_commit
echo up >| "$up/up.txt"; push_up
/usr/bin/git -C "$m" update-index --assume-unchanged cfg; echo SECRET >| "$m/cfg"
/usr/bin/git -C "$m" update-index --skip-worktree s; echo SKIP >| "$m/s"
echo edit >| "$m/a"
out="$(run_mr "$m" park)"
check "3s park exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3s parked the assume-unchanged edit" SECRET "$(blob "$b:cfg")"
check "3s skip-worktree file is not parked" s-base "$(blob "$b:s")"
check "3s skip-worktree file is untouched in main" SKIP "$(cat "$m/s")"
check "3s the assume-unchanged bit is still set in main's index" h "$(/usr/bin/git -C "$m" ls-files -v cfg | cut -c1)"

# 3t. A failing post-checkout hook (F5) must not stop park or leave a branch behind.
pk_repo r5
echo a >| "$m/a"; base_commit
echo up >| "$up/up.txt"; push_up
printf '#!/bin/sh\nexit 1\n' >| "$m/.git/hooks/post-checkout"; chmod +x "$m/.git/hooks/post-checkout"
echo edit >| "$m/a"
out="$(run_mr "$m" park)"
check "3t park with a failing post-checkout hook exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3t parked the edit" edit "$(blob "$b:a")"
check "3t only one wip branch" "1" "$(/usr/bin/git -C "$m" branch --list 'wip/*' | wc -l | tr -d ' ')"

# 3u. Deleted paths ending in a newline (F8): perl warns on them unless told not to; stderr is
#     forwarded too, so every line must still start with MAIN_REFRESH.
pk_repo r6
g1=$'gone name\n'; g2=$'unindexed\n'   # perl warns only when the name ends in a newline
echo x >| "$m/$g1"; echo y >| "$m/$g2"; echo a >| "$m/a"; base_commit
echo up >| "$up/up.txt"; push_up
/bin/rm "$m/$g1"; /usr/bin/git -C "$m" rm -q --cached "$g2"; /bin/rm "$m/$g2"; echo edit >| "$m/a"
out="$(run_mr "$m" park)"
check "3u park exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3u every line starts with MAIN_REFRESH" yes "$(only_mr_lines "$out")"
check "3u parked the deletions" "<missing><missing>" "$(blob "$b:$g1")$(blob "$b:$g2")"

# 3v. A case-only rename under core.ignorecase: the deleted old name is the same file on disk as
#     the new name, so the deletion check must not refuse it.
pk_repo r7
/usr/bin/git -C "$m" config core.ignorecase true
echo case >| "$m/Case.txt"; echo a >| "$m/a"; base_commit
echo up >| "$up/up.txt"; push_up
/usr/bin/git -C "$m" mv Case.txt case.txt 2>/dev/null || { /usr/bin/git -C "$m" mv Case.txt tmp-case && /usr/bin/git -C "$m" mv tmp-case case.txt; }
echo edit >| "$m/a"
out="$(run_mr "$m" park)"
check "3v park with a case-only rename exits 0" "exit=0" "$(echo "$out" | tail -1)"
check "3v parked the new name" case "$(blob "$b:case.txt")"

echo "== hook budget and docs"
plugin_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
t="$(python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1]))["hooks"]["UserPromptSubmit"][0]["hooks"][0]["timeout"])' "$plugin_dir/hooks/hooks.json")"
if [[ "$t" -ge 120 ]]; then r=yes; else r=no; fi
check "hook timeout covers three passes of the repository's script (>= 120 s)" yes "$r"
if grep -q "well under a second" "$plugin_dir/hooks/hooks.json"; then r=stale; else r=ok; fi
check "hooks.json description no longer claims under a second" ok "$r"
if grep -q "^## When the repository ships its own script" "$plugin_dir/skills/main-refresh/SKILL.md"; then r=yes; else r=no; fi
check "SKILL.md has the repository-script section" yes "$r"

echo
echo "passed=$pass failed=$fail"
[[ "$fail" -eq 0 ]]
