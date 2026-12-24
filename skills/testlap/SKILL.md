---
name: testlap
description: Test an Aurora Linux pull request on this Apple silicon Mac by booting it once and coming back. Use when asked to try, test or validate a kernel pull request on real hardware, to prepare or read a lap, or to write a hardware row.
---

# Testlap

A lap boots one pull request's kernel once, checks it and returns to the normal system.

1. `testlap onboard` once per Mac. If it lists problems, stop and explain them.
2. `testlap pr NUMBER --approve FULL_COMMIT` prepares a lap. First show the user the title, author and commit, and get
   their approval for that exact commit. It is someone else's code with full control of their Mac.
3. The user runs `testlap run LAP` in their own terminal, because it asks for their password, and restarts when ready.
   Never restart the Mac or run the root part yourself.
4. After they are back: `testlap report LAP`. Tell them what passed, what failed and what was not tested.
5. `testlap report LAP --row` prints the hardware row. Show it and post it only after they approve the text.

Rules:

- Never call a result a pass if any check failed or was inconclusive.
- A lap runs once. To repeat it, remove it and prepare it again.
- Don't edit files under `/var/lib/testlap`, `/usr/local/lib/testlap`, `/boot` or the EFI partition by hand.
- `testlap status` lists laps, `testlap cancel LAP` calls one off, `testlap remove LAP` deletes its kernel.
