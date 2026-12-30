---
name: testlap
description: Test an Aurora Linux pull request or local commit on an Apple silicon Mac. Use for automatic or interactive one-shot kernel trials, preparing or reading a lap, or writing a hardware row.
---

# Testlap

A lap boots one kernel once, checks it and returns to the normal system.

1. `testlap onboard` once per Mac. If it lists problems, stop and explain them.
2. `testlap pr NUMBER --approve FULL_COMMIT` prepares a lap. First show the user the title, author and commit, and get
   their approval for that exact commit. It is someone else's code with full control of their Mac.
   For a local kernel use `testlap rev REV --source CHECKOUT --approve FULL_COMMIT` with the exact agreed revision.
   Only committed changes are built. Add `--stay` to either preparation command for a hands-on trial.
   `pr` prefers exact CI builds unless given `--build-here` or `--fast`. On either command, `--fast` opts into
   a local Aurora distribution build with narrower coverage than CI. Use the printed `prNUMBER-dist-HASH` or
   `rev-dist-HASH` name. Keep the same profile and cache across comparisons. `--compiler-cache ccache` or
   `--compiler-cache sccache` uses a trusted installed wrapper only for local builds; `--jobs N` sets parallelism.
3. Give each prepared `--stay` lap a specific task, including the starting setup and what to observe:
   `bin/testlap prompt LAP --message 'Check both displays before and after reconnecting the dock.'`
   For a comparison, use `testlap plan 'FIRST=Control' 'SECOND=Fix'` with the actual lap IDs.
   Show `testlap plan` before arming. It lists only the selected boots, what each needs and when to restart.
   The user runs `testlap run LAP` in their own terminal, because it asks for their password, and restarts when ready.
   Each run arms one boot, not a queue. Never restart the Mac or run the root part yourself.
   With `--stay`, sign in and wait for “Ready for manual testing” in the plan window or `testlap status`.
   Until then the Mac can restart automatically. Reopen the window with `testlap plan --show`.
   After the user restarts, sign in to the normal kernel for the next step. A plan doesn't chain boots.
4. After they are back: `testlap report LAP`. Tell them what passed, what failed and what was not tested.
5. `testlap report LAP --row` prints the hardware row. Show it and post it only after they approve the text.

Rules:

- Never call a result a pass if any check failed or was inconclusive.
- Reports only cover automatic checks. Record manual observations separately; never infer video from connector status.
- A lap runs once. To repeat it, remove it and prepare it again.
- Don't edit files under `/var/lib/testlap`, `/usr/local/lib/testlap`, `/boot` or the EFI partition by hand.
- `testlap status` lists laps, `testlap cancel LAP` calls one off, `testlap remove LAP` deletes its kernel.
