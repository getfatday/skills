# Changelog

## 0.2.1

- Fix (data loss): `park` lost local edits to files whose path git quotes (a space, a quote, a
  non-ASCII byte, a control character). It read `git status --porcelain` line by line and used the
  quoted path, so the copy failed, the error was ignored, and `git reset --hard` then removed the
  edit while the script printed PARKED and APPLIED. Every path is now read NUL-delimited (`-z`),
  with rename detection off.
- `park` now builds the parked commit from main's working tree through a temporary index (main's
  own index is never written) instead of copying files one by one. This carries edits, deletions,
  renames, mode changes, symlinks and a moved submodule pointer. Before it clears main it checks the
  copy: every parked path must read back in the parked worktree with main's bytes, and a second
  capture must give the same tree. If any path cannot be captured or checked, park prints
  `MAIN_REFRESH: FAILED ...; main left untouched`, exits 1, prints no PARKED or APPLIED line, and
  leaves main's HEAD, index and files as they were. A branch or worktree it made for the failed copy
  is removed. The exit status of the reset that clears main is no longer ignored.
- `park` also carries untracked files that a reset would delete: an untracked file at a path upstream
  changes, an untracked `foo` where upstream adds `foo/bar` (and the reverse), an untracked
  directory that replaced a tracked file, and a file removed from the index but edited on disk. A
  colliding nested git repository cannot be carried as files, so park refuses with FAILED.
- Fix: with `core.ignorecase` (the macOS and Windows default) paths are compared case-folded, so an
  untracked `Up.TXT` where upstream adds `up.txt` is a collision. A diverged park used to overwrite it.
- Fix: park skips a `wip-main-<date>-<n>` name whose worktree directory already exists. Its one
  `git worktree add` runs with hooks off (`core.hooksPath=/dev/null`), as the commit already did, so
  a failing post-checkout hook no longer stops every park. If the add still fails, park removes the
  worktree and the branch it made.
- Fix: the temporary index keeps main's index mtime (`cp -p`, to the nanosecond on APFS). A plain
  copy got a newer mtime, which turned off git's racily-clean check. A same-size edit made in the
  second the index was written was then not captured when status could not refresh main's index
  (`GIT_OPTIONAL_LOCKS=0`, or a briefly held `index.lock`), and the reset removed it.
- Fix: assume-unchanged entries are cleared in the temporary index only, so `add -u` captures their
  edits. `reset --hard` overwrites those files. skip-worktree entries are left as they are.
- Fix: a path deleted in the index that is still a file on disk (`git rm --cached`) is always
  captured, even when the file is now ignored and status shows only `D  <path>`.
- Fix: PARKED and the commit message count the paths the parked commit really changes. They used to
  count status records, so `D  f` plus `?? f` counted as 2.
- Fix: a path the parked commit deletes must hold no file in main either, or park stops with FAILED.
  A case-only rename under `core.ignorecase` is not refused any more.
- Fix: perl no longer prints an unprefixed "Unsuccessful stat on filename containing newline"
  warning for a path that ends in a newline.
- Fix: `check` and `apply` missed collisions for paths with spaces (the dirty list used the last
  word, the untracked list the second) and for file/directory collisions. A local edit to a file
  upstream renamed is now seen too.
- Faster: the collision check is one set comparison in one perl pass, not one `grep` per local path.
  With 13,000 incoming and 19,200 untracked files, `check` takes about 0.8 s (it did not finish in
  120 s before).
- A path with a newline or another control character is printed shell-quoted, so every line still
  starts with `MAIN_REFRESH`. A submodule whose only change is its own dirty contents no longer
  counts as a dirty tracked path.
