#!/usr/bin/env bash
# Keep the local main checkout in step with origin/main without ever losing local work.
#
# Local main is a parity copy for people who do their branch work in Claude worktrees: it is
# where the project's hooks, rules, plugin list and CLAUDE.md are read from when a session
# starts in the main checkout. It is not a workbench. This script decides, before touching
# anything, whether main can move to origin/main safely, says so in one line, and names the
# exact file in the way when it cannot. It never stashes: the stash stack is shared by every
# worktree and session, so a bare stash can be popped by someone else.
#
# This copy ships inside the user-level Claude Code plugin "main-refresh" and is run as
#   bash "${CLAUDE_PLUGIN_ROOT}/scripts/main-refresh.sh" <command> [--quiet]
# from any checkout of any repository. Every MAIN_REFRESH_FIX hint prints this script's own
# absolute path, so the hint is correct wherever the plugin is installed.
#
# Commands:
#   detect   print how many Claude worktrees (.claude/worktrees/*) this repository has
#   check    classify without changing anything; exit code is the state (see below)
#   apply    fast-forward main when, and only when, check says SAFE
#   park     commit dirty tracked files and colliding untracked files on a new
#            wip/main-<date>-<n> branch with its own worktree, then fast-forward main.
#            The commit is built from main's working tree through a temporary index, then
#            checked: the parked worktree must hold the same bytes as main, and a second
#            capture must give the same tree. Only then is main cleared. If any path cannot
#            be captured or checked, park prints FAILED, exits 1 and leaves main's HEAD,
#            index and files exactly as they were.
#            When main is DIVERGED, the same branch is created at the current local main
#            HEAD so every local-only commit stays reachable from it; the dirty and colliding
#            files are committed on top; then main is reset to origin/main (a fast-forward is
#            impossible when diverged). Nothing is lost: the parked branch is an ordinary branch.
#
# Works from the main checkout or from inside any worktree: every git command targets the
# main worktree, found from `git worktree list`.
#
# States and exit codes (check):
#   0  SAFE        fast-forward will succeed and touch no dirty or untracked file
#   0  UP_TO_DATE  main already equals origin/main
#   0  APPLIED     (apply/park only) main moved to origin/main
#   20 BLOCKED     a dirty tracked file or an untracked file sits on a path upstream changed
#   30 DIVERGED    local main has commits origin/main does not (check/apply stop; park handles it)
#   40 LOCKED      .git/index.lock exists, is older than an hour, and no git process is running
#   50 SKIP        no origin, no main branch, or main checked out nowhere
#   1  FAILED      a git or perl step failed, or park could not capture or check a path;
#                  park stops before it clears main
#
# Every line of output starts with MAIN_REFRESH so a hook can forward it unchanged. A path with
# a newline or another control character is printed shell-quoted (printf %q).
# Paths are read NUL-delimited from git, so spaces, quotes and other bytes git C-quotes are safe.
# Needs bash 3.2 or later, and perl (one pass for the collision sets and the byte check).
# Rule: CLAUDE.md "Local main". Evidence: product-portfolio hypotheses H-DRAFT-42bcb836,
# cb3183ee, 8e6ccda1; vault hypotheses H-DRAFT-9977584e (plugin) and H-DRAFT-d170cdbe
# (DIVERGED park).

set -uo pipefail

cmd="${1:-check}"
quiet=false
[[ "${2:-}" == "--quiet" ]] && quiet=true

# This script's own absolute path, for the MAIN_REFRESH_FIX hints.
self_path="$(cd "$(dirname "$0")" 2>/dev/null && pwd)/$(basename "$0")"

say() { echo "MAIN_REFRESH: $*"; }
fix() { echo "MAIN_REFRESH_FIX: $*"; }

case "$cmd" in
  detect|check|apply|park) ;;
  *) say "SKIP unknown command '$cmd' (detect|check|apply|park)"; exit 50 ;;
esac

git rev-parse --git-dir >/dev/null 2>&1 || { say "SKIP not a git repository"; exit 50; }

# The main worktree is the first entry of `git worktree list --porcelain`.
main_wt="$(git worktree list --porcelain | awk '/^worktree /{print substr($0,10); exit}')"
[[ -n "$main_wt" ]] || { say "SKIP cannot find the main worktree"; exit 50; }
g() { git -C "$main_wt" "$@"; }

# ---- detect -----------------------------------------------------------------------------
claude_worktrees() {
  git worktree list --porcelain | awk '/^worktree /{print substr($0,10)}' | grep -c '/\.claude/worktrees/' || true
}
if [[ "$cmd" == "detect" ]]; then
  n="$(claude_worktrees)"
  echo "MAIN_REFRESH_WORKTREES: $n"
  exit 0
fi

# ---- preconditions ------------------------------------------------------------------------
g remote get-url origin >/dev/null 2>&1 || { say "SKIP no origin remote"; exit 50; }
g show-ref --verify --quiet refs/heads/main || { say "SKIP no local main branch"; exit 50; }
main_branch="$(g branch --show-current 2>/dev/null || true)"
if [[ "$main_branch" != "main" ]]; then
  say "SKIP main worktree is on '$main_branch', not main"
  exit 50
fi

# Stale lock: a crashed process leaves an empty .git/index.lock and every later git write
# fails. Report it, never remove it: deciding that is the person's call.
common_dir="$(g rev-parse --git-common-dir)"
[[ "$common_dir" = /* ]] || common_dir="$main_wt/$common_dir"
lock="$common_dir/index.lock"
if [[ -e "$lock" ]]; then
  now=$(date +%s)
  mtime=$(stat -f %m "$lock" 2>/dev/null || stat -c %Y "$lock" 2>/dev/null || echo "$now")
  age=$(( now - mtime ))
  if (( age > 3600 )) && ! pgrep -x git >/dev/null 2>&1; then
    say "LOCKED $lock is $(( age / 60 )) minutes old with no git process running"
    fix "/bin/rm -f '$lock'   # then rerun: $self_path $cmd"
    exit 40
  fi
fi

local_sha="$(g rev-parse HEAD)"
remote_sha="$(g rev-parse origin/main 2>/dev/null || true)"
[[ -n "$remote_sha" ]] || { say "SKIP origin/main not fetched yet"; exit 50; }

if [[ "$local_sha" == "$remote_sha" ]]; then
  $quiet || say "UP_TO_DATE main is at origin/main ${remote_sha:0:9}"
  exit 0
fi

# DIVERGED: local main has commits origin/main does not. check and apply stop here and point
# at park; park continues, branches the local-only commits off, and resets main.
diverged=false
ahead=0
if ! g merge-base --is-ancestor HEAD origin/main; then
  diverged=true
  ahead=$(g rev-list --count origin/main..HEAD)
  if [[ "$cmd" != "park" ]]; then
    say "DIVERGED local main has $ahead commit(s) origin/main does not"
    fix "$self_path park   # branches the local-only commits off to wip/main-<date>-<n>, then resets main to origin/main"
    exit 30
  fi
fi

behind=$(g rev-list --count HEAD..origin/main)

# ---- collision analysis -------------------------------------------------------------------
# Every path list is NUL-delimited (-z) and lives in a file: git C-quotes a path with a space, a
# quote or a control character in line output, and $(...) drops NULs. Rename detection is off
# everywhere, so a rename is a deletion plus an addition and both names are compared.
tmpd="$(mktemp -d "${TMPDIR:-/tmp}/main-refresh.XXXXXX")" || { say "FAILED could not create a temporary directory"; exit 1; }
trap '/bin/rm -rf "$tmpd"' EXIT

# Upstream paths: everything the fast-forward would write or remove.
if ! g diff --name-only -z --no-renames HEAD origin/main >"$tmpd/upstream"; then
  say "FAILED could not list the paths upstream changed"; exit 1
fi
# One status pass: dirty tracked records and untracked files (not ignored). Linked worktrees live
# under .claude/worktrees/ inside the main checkout; they are other checkouts, not local work, and
# scanning them file by file is slow, so they are left out. A submodule whose only change is its
# own dirty contents is left out too: neither a reset nor a fast-forward touches its files.
if ! g status --porcelain -z --no-renames --untracked-files=all --ignore-submodules=dirty \
      -- . ':(exclude).claude/worktrees' >"$tmpd/status"; then
  say "FAILED could not read the status of the main checkout"; exit 1
fi

# One set comparison, in one perl pass. A local path collides with a set when it is in the set,
# when it is a directory above a path in the set (untracked file foo, upstream adds foo/bar), or
# when a directory above it is in the set (untracked foo/bar, upstream adds the file foo).
#   blocking_tracked    dirty tracked paths that collide with upstream            (check, apply)
#   blocking_untracked  untracked paths that collide with upstream                (check, apply)
#   capture_untracked   untracked paths that collide with upstream or with a dirty tracked path,
#                       plus every path deleted in the index that is still a file on disk (git rm
#                       --cached; status hides it when the file is now ignored). park carries
#                       these: reset --hard would delete or overwrite them.
#   capture_nested      capture paths that are nested repositories (status prints them as dir/)
# With core.ignorecase (the default on macOS and Windows) paths are compared case-folded (ASCII), so
# an untracked Up.TXT collides with an upstream up.txt: on such a filesystem they are one file.
# Prints five counts: dirty, blocking_tracked, blocking_untracked, capture, nested.
ignorecase="$(g config --bool core.ignorecase 2>/dev/null || true)"
counts="$(perl -e '
  use strict; use warnings; no warnings "newline";
  my ($d, $ic, $mw) = @ARGV; local $/ = "\0";
  sub rd { open(my $h, "<", $_[0]) or die "$_[0]: $!\n"; my @a = <$h>; chomp @a; close $h; @a }
  sub wr { my $f = shift; open(my $h, ">", "$d/$f") or die "$f: $!\n"; print $h map { "$_\0" } @_; close $h or die "$f: $!\n" }
  sub key { my $p = shift; $p =~ s{/\z}{}; $ic eq "true" ? lc($p) : $p }
  sub ups { my $p = shift; my @u; push @u, $p while $p =~ s{/[^/]*\z}{}; @u }
  sub idx { my (%e, %dirs); for (@_) { my $k = key($_); $e{$k} = 1; $dirs{$_} = 1 for ups($k) } [\%e, \%dirs] }
  sub hit { my ($s, $p) = @_; my $k = key($p); return 1 if $s->[0]{$k} || $s->[1]{$k}; for (ups($k)) { return 1 if $s->[0]{$_} } 0 }
  my @up = rd("$d/upstream");
  my (@dirty, @untracked, @unindexed, %indexed);
  for (rd("$d/status")) {
    my ($xy, $p) = (substr($_, 0, 2), substr($_, 3));
    if ($xy eq "??") { push @untracked, $p; next }
    push @dirty, $p;
    # Deleted in the index, but a file or symlink is still on disk: the reset would overwrite it.
    if (substr($xy, 0, 1) eq "D") { push @unindexed, $p if lstat("$mw/$p") && !-d _ }
    else { $indexed{lc $p} = 1 }
  }
  # With core.ignorecase, a case-only rename (D Case.txt, A case.txt) finds the new file under
  # the old name: that file is in the index already, so it is not an unindexed file.
  @unindexed = grep { !$indexed{lc $_} } @unindexed if $ic eq "true";
  my $u = idx(@up);
  my $ut = idx(@up, @dirty);
  my @bt = grep { hit($u, $_) } @dirty;
  my @bu = grep { hit($u, $_) } @untracked;
  my %seen;
  my @cu = grep { !$seen{$_}++ } (grep { hit($ut, $_) } @untracked), @unindexed;
  my @nested = grep { m{/\z} } @cu;
  wr("dirty", @dirty); wr("blocking_tracked", @bt); wr("blocking_untracked", @bu);
  wr("capture_untracked", @cu); wr("capture_nested", @nested);
  print join(" ", scalar(@dirty), scalar(@bt), scalar(@bu), scalar(@cu), scalar(@nested)), "\n";
'  "$tmpd" "${ignorecase:-false}" "$main_wt")" || { say "FAILED could not compare local paths with upstream (perl)"; exit 1; }
read -r n_dirty n_bt n_bu n_capture n_nested <<<"$counts"

blocked=$(( n_bt + n_bu ))

# show <path>: a path for a MAIN_REFRESH line. Ordinary paths, spaces included, print raw. A path
# with a newline or another control character prints shell-quoted, so it stays on one line.
show() {
  case "$1" in
    *[[:cntrl:]]*) printf '%q' "$1" ;;
    *) printf '%s' "$1" ;;
  esac
}
# each <file> <prefix>: one line per NUL-delimited path in the file.
each() {
  local p
  while IFS= read -r -d '' p; do
    echo "$2$(show "$p")"
  done <"$1"
}

report_blocked() {
  say "BLOCKED main is $behind behind origin/main; $blocked local path(s) sit where upstream wrote"
  each "$tmpd/blocking_tracked" "MAIN_REFRESH_BLOCKING: dirty tracked  "
  each "$tmpd/blocking_untracked" "MAIN_REFRESH_BLOCKING: untracked      "
  fix "$self_path park   # moves these into their own worktree, then fast-forwards main"
}

if [[ "$cmd" == "check" ]]; then
  if (( blocked > 0 )); then report_blocked; exit 20; fi
  say "SAFE main is $behind behind origin/main; fast-forward touches no local file"
  fix "$self_path apply"
  exit 0
fi

# ---- apply --------------------------------------------------------------------------------
do_ff() {
  if g merge --ff-only --quiet origin/main 2>/dev/null; then
    say "APPLIED main fast-forwarded $behind commit(s) to ${remote_sha:0:9}"
    return 0
  fi
  if [[ -e "$lock" ]]; then
    # A lock younger than an hour, or one with some git process alive somewhere on the
    # machine, is not called stale above. If the merge still failed, the lock is the reason.
    say "LOCKED $lock is present and the fast-forward could not take the index"
    fix "/bin/rm -f '$lock'   # only if no git command of yours is running; then rerun: $self_path $cmd"
    return 40
  fi
  say "FAILED fast-forward did not complete; run the check for detail"
  fix "$self_path check"
  return 1
}

if [[ "$cmd" == "apply" ]]; then
  if (( blocked > 0 )); then report_blocked; exit 20; fi
  do_ff; exit $?
fi

# ---- park ---------------------------------------------------------------------------------
# park never copies files one by one. It captures main's working tree straight into a commit
# through a temporary index (main's own index is never written), checks that copy, and only then
# clears main. Until the copy is checked, main's HEAD, index and files stay exactly as they were.
if [[ "$cmd" == "park" ]]; then
  if [[ "$diverged" == false && "$n_dirty" -eq 0 && "$blocked" -eq 0 ]]; then
    say "NOTHING_TO_PARK main has no dirty tracked files and no colliding untracked files"
    do_ff; exit $?
  fi
  day="$(date -u +%Y-%m-%d)"
  n=1
  while g show-ref --verify --quiet "refs/heads/wip/main-$day-$n" || [[ -e "$main_wt/.claude/worktrees/wip-main-$day-$n" ]]; do
    n=$((n+1))
  done
  branch="wip/main-$day-$n"
  wt_dir="$main_wt/.claude/worktrees/wip-main-$day-$n"

  # first_err: the first error line git wrote to $tmpd/err (warnings come first), for a FAILED line.
  first_err() {
    local l
    l="$(grep -E '^(error|fatal):' "$tmpd/err" 2>/dev/null | head -1)"
    [[ -n "$l" ]] || l="$(tail -1 "$tmpd/err" 2>/dev/null)"
    show "${l:-no detail}"
  }
  # failed <reason>: stop before main is touched.
  failed() { say "FAILED $*; main left untouched"; exit 1; }
  # discard: remove the branch and worktree this run made, when its copy did not check out.
  # Main still holds every byte, so the copy is not needed.
  discard() {
    g worktree remove --force "$wt_dir" >/dev/null 2>&1
    g branch -D "$branch" >/dev/null 2>&1
  }

  if (( n_nested > 0 )); then
    IFS= read -r -d '' p <"$tmpd/capture_nested"
    failed "$(show "$p") is a nested git repository in the way of upstream; park cannot carry it as files. Move it out of the checkout by hand, then rerun: $self_path park"
  fi

  index_src="$(g rev-parse --git-path index)"
  [[ "$index_src" = /* ]] || index_src="$main_wt/$index_src"

  # build_tree <n>: copy main's index, stage every tracked change (add -u: edits, deletions,
  # mode changes, symlinks, moved submodule pointers) and every capture path into the copy,
  # then print the tree id.
  # - cp -p keeps the index file's mtime (to the nanosecond on APFS). git trusts an entry's stat
  #   data only when the file is older than the index file; a fresh mtime on the copy would turn
  #   off that "racily clean" check, and a same-size edit made in the second the index was written
  #   would be missed.
  # - assume-unchanged is cleared in the copy only: add -u skips such entries, but reset --hard
  #   overwrites them. skip-worktree entries stay as they are: reset leaves those files alone.
  build_tree() {
    local idx="$tmpd/index.$1"
    /bin/cp -p "$index_src" "$idx" 2>"$tmpd/err" || return 1
    GIT_INDEX_FILE="$idx" git -C "$main_wt" ls-files -v -z >"$tmpd/tags.$1" 2>"$tmpd/err" || return 1
    perl -e 'local $/ = "\0"; while (<STDIN>) { chomp; my $t = substr($_, 0, 1); print substr($_, 2), "\0" if $t =~ /[a-z]/ && $t ne "s" }' \
      <"$tmpd/tags.$1" >"$tmpd/assumed.$1" 2>"$tmpd/err" || return 1
    if [[ -s "$tmpd/assumed.$1" ]]; then
      GIT_INDEX_FILE="$idx" git -C "$main_wt" update-index -z --no-assume-unchanged --stdin \
        <"$tmpd/assumed.$1" >/dev/null 2>"$tmpd/err" || return 1
    fi
    GIT_INDEX_FILE="$idx" git --literal-pathspecs -C "$main_wt" add -u >/dev/null 2>"$tmpd/err" || return 1
    if (( n_capture > 0 )); then
      GIT_INDEX_FILE="$idx" git --literal-pathspecs -C "$main_wt" add -f \
        --pathspec-from-file="$tmpd/capture_untracked" --pathspec-file-nul >/dev/null 2>"$tmpd/err" || return 1
    fi
    GIT_INDEX_FILE="$idx" git -C "$main_wt" write-tree 2>"$tmpd/err"
  }

  tree="$(build_tree 1)" || failed "could not capture main's files: $(first_err)"
  head_tree="$(g rev-parse "$local_sha^{tree}")" || failed "could not read main's HEAD tree"
  # The parked paths, from the trees themselves: PARKED and the commit message count these, so the
  # count is always the number of paths the parked commit really changes.
  if ! g diff-tree -r -z --no-renames "$head_tree" "$tree" >"$tmpd/parked" 2>"$tmpd/err"; then
    failed "could not list the parked paths: $(first_err)"
  fi
  moved=$(( $(tr -cd '\000' <"$tmpd/parked" | wc -c) / 2 ))
  if [[ "$tree" == "$head_tree" ]]; then
    # Not diverged and nothing to carry: the branch would hold nothing main does not already have.
    [[ "$diverged" == true ]] || failed "nothing to commit for $wt_dir"
    commit="$local_sha"
  else
    # Based at the CURRENT local HEAD so, when diverged, every local-only commit is reachable.
    commit="$(g -c user.name="${GIT_AUTHOR_NAME:-$(g config user.name || echo main-refresh)}" \
          -c user.email="${GIT_AUTHOR_EMAIL:-$(g config user.email || echo main-refresh@localhost)}" \
          commit-tree "$tree" -p "$local_sha" -m "wip: parked from local main on $day

Moved by main-refresh park so main could fast-forward. $moved path(s)." 2>"$tmpd/err")" \
      || failed "could not write the parked commit: $(first_err)"
  fi
  # Hooks are off for this one checkout, as they are for the commit: a failing post-checkout hook
  # would make worktree add exit non-zero after it made the worktree. The branch name and the
  # directory were both free before this call, so what is there now is this run's own.
  if ! g -c core.hooksPath=/dev/null worktree add --quiet -b "$branch" "$wt_dir" "$commit" >/dev/null 2>"$tmpd/err"; then
    discard; failed "could not create worktree $wt_dir: $(first_err)"
  fi

  # Check the copy byte for byte: every path the parked commit changes must read back in the
  # parked worktree exactly as it reads in main. This catches a lossy clean filter, such as
  # mixed line endings under core.autocrlf. A path the commit deletes must hold no file in main
  # either (a directory is fine: its files are listed on their own), or the reset would overwrite
  # bytes that are on no branch. With core.ignorecase a file whose name differs only in case from
  # a parked path is that path (a case-only rename).
  perl -e '
    use strict; use warnings; no warnings "newline"; use File::Compare;
    my ($m, $w, $list, $out, $ic) = @ARGV; local $/ = "\0";
    open(my $h, "<", $list) or die "$list: $!\n";
    my (@rec, %kept);
    while (defined(my $hdr = <$h>)) {
      chomp $hdr;
      my $p = <$h>; die "short diff-tree record\n" unless defined $p; chomp $p;
      my $mode = (split / /, substr($hdr, 1))[1];
      push @rec, [$mode, $p];
      $kept{lc $p} = 1 if $mode ne "000000";
    }
    open(my $o, ">", $out) or die "$out: $!\n";
    my $bad = 0;
    for (@rec) {
      my ($mode, $p) = @$_;
      my ($a, $b) = ("$m/$p", "$w/$p");
      my $ok;
      if    ($mode eq "000000") {
        $ok = ($ic eq "true" && $kept{lc $p})
          || (!-l $b && (!-e $b || -d $b) && !-l $a && (!-e $a || -d $a));
      }
      elsif ($mode eq "160000") { $ok = 1 }
      elsif ($mode eq "120000") { $ok = -l $a && -l $b && readlink($a) eq readlink($b) }
      else  { $ok = !-l $a && -f $a && !-l $b && -f $b && compare($a, $b) == 0 }
      next if $ok;
      print $o "$p\0"; $bad++;
    }
    close $o or die "$out: $!\n";
    exit($bad ? 1 : 0);
  ' "$main_wt" "$wt_dir" "$tmpd/parked" "$tmpd/mismatch" "${ignorecase:-false}"
  rc=$?
  if (( rc == 1 )); then
    IFS= read -r -d '' p <"$tmpd/mismatch"
    discard; failed "the parked copy of $(show "$p") does not match main's bytes (a clean filter or line-ending setting changed it)"
  elif (( rc != 0 )); then
    discard; failed "could not compare the parked copy with main (perl)"
  fi

  # Build the tree a second time, right before clearing: main must not have changed meanwhile.
  tree2="$(build_tree 2)" || { discard; failed "could not capture main's files a second time: $(first_err)"; }
  if [[ "$tree2" != "$tree" ]]; then
    discard; failed "main's files changed while park ran"
  fi

  # Now clear main. The bytes are checked and safe in the parked commit. Captured untracked files
  # go first (with any directory they leave empty), then the tracked changes.
  while IFS= read -r -d '' p; do
    if ! /bin/rm -f "$main_wt/$p" 2>/dev/null; then
      say "FAILED could not remove $(show "$p") from main; every parked byte is on branch $branch at $wt_dir"
      exit 1
    fi
    d="$p"
    while [[ "$d" == */* ]]; do d="${d%/*}"; rmdir "$main_wt/$d" 2>/dev/null || break; done
  done <"$tmpd/capture_untracked"
  if ! g reset --quiet --hard "$local_sha" >/dev/null 2>"$tmpd/err"; then
    say "FAILED could not clear main's tracked changes: $(first_err); every parked byte is on branch $branch at $wt_dir"
    exit 1
  fi
  if [[ "$diverged" == true ]]; then
    # A fast-forward is impossible when diverged. The local-only commits are reachable from
    # $branch, so resetting main is lossless.
    if ! g reset --quiet --hard origin/main >/dev/null 2>&1; then
      say "FAILED could not reset main to origin/main; local commits are on $branch at $wt_dir"; exit 1
    fi
    say "PARKED $moved path(s) and $ahead commit(s) on branch $branch at $wt_dir"
    say "APPLIED main reset to origin/main ${remote_sha:0:9}"
    say "WARNING the $ahead local-only commit(s) are now only on branch $branch; main no longer has them. Open a pull request from $branch to keep them."
    fix "git -C '$wt_dir' push -u origin $branch   # then open a pull request from $branch"
    exit 0
  fi
  say "PARKED $moved path(s) on branch $branch at $wt_dir"
  do_ff; exit $?
fi
