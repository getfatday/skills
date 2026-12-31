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
- Fix: park skips a `wip-main-<date>-<n>` name whose worktree directory already exists, and removes
  the branch it made if `git worktree add` fails, instead of leaving it behind.
- Fix: `check` and `apply` missed collisions for paths with spaces (the dirty list used the last
  word, the untracked list the second) and for file/directory collisions. A local edit to a file
  upstream renamed is now seen too.
- Faster: the collision check is one set comparison in one perl pass, not one `grep` per local path.
  With 13,000 incoming and 19,200 untracked files, `check` takes about 0.8 s (it did not finish in
  120 s before).
- A path with a newline or another control character is printed shell-quoted, so every line still
  starts with `MAIN_REFRESH`. A submodule whose only change is its own dirty contents no longer
  counts as a dirty tracked path.
