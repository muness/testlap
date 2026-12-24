# Testlap

Try a pull request's kernel on your Apple silicon Mac, once, and come back to your normal system by itself.

Testlap is for people who run Aurora Linux and want to help test it. It gets the kernel for a pull request, starts your
Mac with it one time, checks that your hardware still works and that the change does what it says, restarts into your
normal system and gives you a result to post.

**Early version.** So far it handles one kernel pull request at a time, on Arch-based systems such as Omarchy.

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

## What it does to your Mac

- Your normal kernel, boot image, boot menu and macOS are not changed.
- The test kernel is set up for one start only. Aura, the boot loader, marks it as used before loading it, so if it
  hangs, the next start is your normal system.
- A pull request is someone else's code, and during the lap it controls the whole Mac. Look at who wrote it and what it
  changes before you approve it. Nothing can take back what a harmful kernel does while it runs.

## Tests

    python3 -m unittest discover -s tests

How it works: [docs/design.md](docs/design.md).
