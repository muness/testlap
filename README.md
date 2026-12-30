# Testlap

**Try an Aurora Linux kernel on your Apple silicon Mac for one boot, without replacing your everyday kernel.**

If someone asks “Can you test this PR on your Mac?”, give Testlap the pull request number. It gets the kernel,
uses Aura to start it once, checks the hardware against your normal boot, and drafts a GitHub comment with your
Mac model, the exact commit and the results. You decide what to post.

One test boot is a **lap**. You can leave the checks to run on their own or sign in to try something yourself,
like reconnecting a dock. Testlap handles one boot at a time.

This is an early, independent harness for **`aurora-silicon/linux`**. It uses your installed Aura and U-Boot
to start the test kernel. It doesn't build or install pull requests from the Aura or U-Boot repositories.

## Can I use it?

Start from a working Aurora Linux installation on an Apple silicon Mac. Testlap currently targets Arch-based
systems such as Omarchy with systemd and `mkinitcpio`. You'll need Python 3.11 or newer, `sudo` access and,
for pull requests, a signed-in GitHub CLI (`gh`). The CLI needs no extra Python packages.

Use a coding agent that can read the [Testlap skill](skills/testlap/SKILL.md) and run local commands.
The agent guides each trial. You handle passwords, restarts and physical checks. Choose any agent or terminal.

From the top of your Testlap checkout, run these as your regular user:

```sh
bin/testlap onboard
gh auth status
```

`onboard` checks the Mac and saves its profile in your home directory. It doesn't change how the Mac boots.
If it lists problems, **stop there**. In particular:

- Aura's **first stage** must support one-time boots (1.0.0b4 or later). Updating the Linux package alone
  doesn't update the first stage.
- The trial image is unsigned. Testlap accepts boot security `off` or `audit`, not enforced or unknown.
  Don't lower your security settings just to run a test.
- The EFI partition must be mounted. `/boot` must be a partition on the internal disk, formatted as ext4 or FAT.
  It can be the EFI partition itself. Testlap checks the available space and boot tools.

If `gh` isn't signed in, use `gh auth login`. For a local Git commit, [skip GitHub entirely](#build-a-local-commit).

## Continuing with an agent

After a restart, continue with your usual agent or start a different one. The test plan and evidence live
on the Mac, not in the chat. Give a new agent this prompt from the Testlap checkout:

> Read `skills/testlap/SKILL.md`, run `bin/testlap resume`, check the evidence and guide the next step.

The agent checks the kernel, results and logs before asking for a physical action or confirmation.
The agent gives you one action at a time and ready-to-paste commands when needed. Testlap never opens
windows or sends notifications automatically. The terminal commands below also work without an agent.

`bin/testlap resume --json` gives any agent the same handoff. On a ready interactive boot,
`bin/testlap resume --note 'Both displays returned after one replug.'` saves an observation for this run.
Notes stay local, separate from automatic verdicts and public hardware rows.

## Test a pull request

### 1. Choose what you want to learn

Read the PR and the author's test instructions. Replace `NUMBER` with the number at the end of the Linux PR URL.
Choose **one** command:

```sh
# Check whether the Mac boots and the automatic checks pass.
bin/testlap pr NUMBER
```

```sh
# Or keep the test kernel running so you can try the change yourself.
bin/testlap pr NUMBER --stay
```

Testlap shows the author, commit and selected checks. **Only approve code you trust.** A local build runs the
commit's build scripts as your user. A kernel you boot has full control of the Mac. A one-time boot isn't a sandbox.

Testlap looks for a build of that exact commit from GitHub Actions. If it can't find one, it builds locally.
Allow **40 GiB free** for the first local build. See [build options](#build-options) if space or time is tight.

When you see `prepared`, nothing is installed. Note the printed lap name, for example `pr7347-8fb3820f`.
Use **your** name in place of `LAP` below. `bin/testlap status` lists your laps.

Save physical boot conditions separately from what to do after the kernel is ready. For example, when
testing a dock that must first be connected **after** an undocked boot:

```sh
bin/testlap prompt LAP --before-boot 'Unplug the dock. Leave it unplugged until the agent confirms readiness.' \
  --message 'Connect the dock and check both displays.' \
  --before-return 'Unplug the dock again and keep it disconnected through normal sign-in.'
```

Comparing builds? Put just those laps in order, with names the tester will recognize. Replace `FIRST` and
`SECOND` with the prepared lap IDs. Give each interactive lap its own instructions before starting.

```sh
bin/testlap plan 'FIRST=Control' 'SECOND=Reconnect fix'
```

**A plan is a checklist, not an automatic boot queue.** `bin/testlap plan` shows the current step, the next
restart and what each test needs. `bin/testlap plan --show` opens the same guide on the desktop. After each
lap the Mac returns to your normal kernel. Continue with your agent there or run `bin/testlap plan`. A completed boot
is not a hardware pass. `bin/testlap plan --clear` forgets the list without cancelling an armed boot.

### 2. Save your work and start the lap

Follow the lap's setup **before** running this command. Testlap records which devices are present for comparison.
`--before-boot` works for any lap. Only interactive laps take `--message` and `--before-return`.

```sh
bin/testlap run LAP
```

Check the commit again. After you confirm, Testlap asks for `sudo`, installs the trial kernel alongside your
normal one and sets up the next boot. **You restart the Mac** when you're ready. To change your mind before
restarting, run `bin/testlap cancel LAP`.

If prompted, unlock your disk promptly on the trial boot. You have about three minutes.

- **Automatic:** No sign-in needed. Leave the Mac alone. Checks may briefly put it to sleep or turn Bluetooth
  off and on. By default they get up to five minutes after startup. The Mac then restarts into your normal kernel.
- **With `--stay`:** Sign in and return to your agent. It checks readiness before asking you to act.
  On your own, use `bin/testlap status` and wait for **ready for manual testing**. Until then the Mac may
  restart automatically. The optional `bin/testlap plan --show` window requires GTK 4 and Python GObject.
  Once ready, perform the requested test, write down what happened and restart normally when you're done.

### If the screen stays black

Aura marks the trial as used before loading it, so the next start should use your normal kernel. If the screen
stays dark for more than 10 minutes with the default settings, hold the power button until the Mac turns off,
then turn it back on. If you had to force a restart, say so in your report. Don't count a missing result as a pass.

## Send the author a useful result

Back on your normal kernel, return to the Testlap directory:

```sh
bin/testlap report LAP
bin/testlap report LAP --row
```

The first command explains the result and shows where the logs are. The second prints a **hardware row**:
a Markdown comment you can review and paste into the original PR. Neither command posts anything.

Check the **Not tested** section. Every lap checks for missing hardware and new kernel problems. Some changes
also select a specific check, such as Bluetooth sleep or SSD idle after sleep. **A general check can pass
without testing the fix.** Skipped or inconclusive checks aren't evidence that a feature works.

For a hands-on test, add what you did and what you saw. For example, a display connector can be detected
while the screen is black. A useful observation would be:

> Both monitors showed a picture before I unplugged the dock. After reconnecting it, the ultrawide came back
> but the 4K panel stayed black on two of three attempts. On my normal kernel both came back three times.

Review logs for private information before sharing excerpts. If there's no result, include the lap name,
which screen you reached and how you got back to your normal system.

When you're finished, remove the installed trial kernel. Testlap keeps the results.

```sh
bin/testlap remove LAP
```

## Build a local commit

Use `rev` with a Git checkout of the Linux kernel. It builds the commit you approve, ignores uncommitted edits
and leaves your checkout alone. It selects checks from the difference against the commit's first parent.

```sh
bin/testlap rev HEAD --source ~/src/linux --stay
```

Then follow [step 2](#2-save-your-work-and-start-the-lap) with the printed lap name. For a before/after test of
a single commit, prepare `HEAD~1` and `HEAD` with the same options. Run the parent first, return to your normal
kernel, then run the change. Keep the hardware and test steps the same.

## Build options

Testlap reuses previous build work automatically. For local builds you'll need a kernel toolchain including
Clang/LLVM, Rust with `rust-src`, `bindgen` and `pahole`. Testlap lists missing tools before compiling.

| Option | When to use it |
| --- | --- |
| `pr NUMBER --build-here` | Build the PR locally even if GitHub has a matching build. |
| `--fast` | Build locally with that commit's smaller Aurora distribution configuration. It runs the same checks but includes fewer drivers than the broad CI configuration. It has a separate build cache and `-dist-` lap name. |
| `--compiler-cache sccache` or `--compiler-cache ccache` | Use an installed compiler cache for local C builds. This alone doesn't bypass GitHub builds. Keep the same wrapper across builds to avoid recompiling. |
| `--jobs 4` | Limit parallel build jobs on a busy Mac. |

For example, with `sccache` installed:

```sh
bin/testlap rev HEAD --source ~/src/linux --fast --compiler-cache sccache --stay
```

## For contributors

See the [boot and recovery design](docs/design.md), the [automatic checks](testlap/checks/) and the
[agent skill](skills/testlap/SKILL.md). Run the harness tests with `python3 -m unittest discover -s tests`.
