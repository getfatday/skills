# Changelog

## 0.1.0

- First release. `memory_census.py` (read-only census: pressure level, swap, APFS free disk,
  footprint per app from `top -l 1 -o mem` grouped by the kernel's responsible process, WebKit
  attribution with the unattributed remainder reported, Zoom meeting and Chrome-pilot detection) and
  `memory_reclaim.py` (the only code that stops anything: dry run by default, sheds in the policy's
  `shed_order`, re-measures and re-checks the guards before every step, stops at `stop_when`,
  ledgers each action with before and after numbers, `status` and `record` subcommands).
- Safari, a kept app, is restarted rather than quit, and only with a recorded human decision and
  over 4 GB of web content. The tab list is saved first. The SKILL records the measured returns:
  a restart freed 9 GB of web content and 2.6 GB of swap; closing tabs and stopping the idle speech
  servers returned little.
