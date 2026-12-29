# Testlap

Try a kernel from a pull request or a local Git commit on your Apple silicon Mac, once.

Testlap is for people who run Aurora Linux and want to help test it. It gets the kernel for a pull request, starts your
Mac with it one time, checks that your hardware still works and that the change does what it says, restarts into your
normal system and gives you a result to post.

**Early version.** It handles one test boot at a time, on Arch-based systems such as Omarchy.

## Use it

    bin/testlap onboard        # once per Mac: looks at it, changes nothing outside your home folder
    bin/testlap pr 1234        # gets the kernel ready, after you approve the exact commit
    bin/testlap run            # installs it next to your normal kernel; asks for your password
                               # then restart, and leave the Mac alone for a few minutes
    bin/testlap report         # what passed, what failed and what was not tested
    bin/testlap report --row   # the comment for the pull request
    bin/testlap remove         # deletes the test kernel, keeps the results

`testlap cancel` calls off a lap that has not started. `testlap status` lists them.

If no finished build can be downloaded, the kernel is built on your Mac. That needs 40 GB of free space the first time.

## Try a local commit or test by hand

    bin/testlap rev HEAD --source ~/src/linux --stay
    bin/testlap status

`rev` builds the commit you approve, not uncommitted edits. It reads the checkout (default: the current directory)
without changing it. Checks are selected from the changes since the first parent. Use the lap name printed by
`rev` with `testlap run NAME`, especially if you have more than one build ready.

By default the Mac restarts automatically. Add `--stay` to **either** `pr` or `rev` when preparing a lap to test
something by hand. Sign in after restarting and run `testlap status`. **Wait for `ready for manual testing` before
starting work.** Until then, a timeout or a failed handoff can still restart the Mac. The limit applies to the
automatic checks, not the manual session.

For example, check both monitors, unplug and reconnect the dock, then check both pictures again. Restart normally
when done. `testlap report NAME` covers the automatic checks only; record your observations separately. A general
health check cannot tell whether a monitor displayed a picture.

## What it does to your Mac

- Your normal kernel, boot image, boot menu and macOS are not changed.
- The test kernel is set up for one start only. Aura, the boot loader, marks it as used before loading it, so if it
  hangs, the next start is your normal system.
- A pull request is someone else's code, and during the lap it controls the whole Mac. Look at who wrote it and what it
  changes before you approve it. Nothing can take back what a harmful kernel does while it runs.

## Tests

    python3 -m unittest discover -s tests

How it works: [docs/design.md](docs/design.md).
