# Testlap

**Try an Aurora Linux kernel on your Apple silicon Mac for one boot, without replacing your everyday kernel.**

If someone asks “Can you test this PR on your Mac?”, give Testlap the pull request number. It gets the kernel,
uses Aura to start it once, checks the hardware against your normal boot, and drafts a GitHub comment with your
Mac model, the exact commit and the results. You decide what to post.

One test boot is a **lap**. You can leave the checks to run on their own or sign in to try something yourself,
like reconnecting a dock. Stage a batch once and the automatic laps run back to back, without a desktop login.

This is an early, independent harness for **`aurora-silicon/linux`**. It uses your installed Aura and U-Boot
to start the test kernel. It doesn't build or install pull requests from the Aura or U-Boot repositories.

## Can I use it?

Start from a working Aurora Linux installation on an Apple silicon Mac. Testlap currently targets Arch-based
systems such as Omarchy with systemd and `mkinitcpio`. You'll need Python 3.11 or newer, permission to install
kernels through polkit or `sudo` and,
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
The agent runs the commands below for you. You approve the builds and order, authorize installation once,
and handle physical checks and restarts when asked. No second terminal or typed `yes`. On Omarchy, the
system may ask for authentication. Headless agents need noninteractive sudo authorization.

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

Testlap shows the author, commit and selected checks. After you approve, the agent repeats the command with
`--approve FULL_COMMIT` using that exact SHA. **Only approve code you trust.** A local build runs the
commit's build scripts as your user. A kernel you boot has full control of the Mac. A one-time boot isn't a sandbox.

Testlap looks for a build of that exact commit from GitHub Actions. If it can't find one, it builds locally
with Aurora's smaller distribution configuration and an installed compiler cache.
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

`plan` selects the order without touching the boot disk. Review the list before staging: `run` installs
**all remaining laps in that plan** together. They share a baseline from the normal kernel. Use separate
plans if they need different baselines. No hardware changes between automatic boots: use `--stay` on
the preceding lap when someone needs to act. `plan --clear` forgets an inactive plan.

### Compare two dock fixes without signing in

Use `--dock` on `pr` or `rev` instead of `--stay`. With both screens attached, prepare the exact
commits you reviewed, put them in order, then stage the batch:

```sh
bin/testlap rev "$FIRST" --source ~/src/linux --approve "$FIRST" --dock
bin/testlap rev "$SECOND" --source ~/src/linux --approve "$SECOND" --dock
bin/testlap plan "rev-${FIRST:0:8}=First fix" "rev-${SECOND:0:8}=Second fix"
bin/testlap run
```

`FIRST` and `SECOND` are full commit hashes. Keep the Thunderbolt dock and exactly two external DP
monitors connected to the same graphics card throughout. Testlap matches their hashed identities
against the hardware present when you arm. It needs `libdrm` and `dmesg`. Only these trial images start in console mode.
The displays will blank briefly. Testlap enables the higher-numbered DP connector first, adds the
other, then cycles that output while checking the first stays active. It records the controller,
preferred mode, framebuffer, link state and kernel events. A failed modeset is useful evidence:
the next approved kernel runs automatically. The final restart returns to the daily kernel.

This checks kernel scanout, not visible pixels, the desktop's assignment policy or a cable replug.
Use a separate `--stay` lap to confirm those.

**Already finishing a `--stay` lap?** Keep it in the plan and append the fresh builds. After the manual
handoff, if no successor was previously approved, `bin/testlap run FIRST` authorizes that new batch
without a trip back through the daily kernel. Use the next lap ID shown by `resume`. Testlap checks
the restored boot marker and reuses the saved daily health baseline. It records the dock identities
from the current setup separately. If an approved successor exists, use `next` instead.

### 2. Save your work and start the lap

Follow the lap's setup **before** running this command. Testlap records which devices are present for comparison.
`--before-boot` works for any lap. Only interactive laps take `--message` and `--before-return`.

```sh
bin/testlap run
```

With no plan, use `bin/testlap run LAP` for a single build. With a plan, naming the first remaining lap
checks the starting point; it does not shorten the queue. Testlap installs all the kernels before arming the
first one. Only restart after **READY**. Before restarting you can cancel the pending boot with
`bin/testlap cancel LAP`. The daily kernel remains the fallback.

If prompted, unlock your disk promptly on the trial boot. You have about three minutes.

- **Automatic:** No sign-in needed. Leave the Mac alone. Checks may briefly put it to sleep or turn Bluetooth
  off and on. By default they get up to five minutes after startup. Completed checks, including negative findings,
  advance to the next approved boot. A broken check, timeout or missed boot stops the chain.
- **With `--stay`:** Sign in and return to your agent. It checks readiness before asking you to act.
  On your own, use `bin/testlap status` and wait for **ready for manual testing**. Until then the Mac may
  restart automatically. The optional `bin/testlap plan --show` window requires GTK 4 and Python GObject.
  Once ready, perform the requested test. After recording the observations and checking the next setup,
  the agent runs `bin/testlap next NEXT_LAP` to arm the approved successor without a second system prompt.
  Restart after **READY**. Without this step, restarting goes back to normal. The last lap always returns
  to your normal system on restart.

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

When you're finished, remove the installed trial kernel unless you promoted it. Testlap keeps the results.

```sh
bin/testlap remove LAP
```

## Keep a tested kernel as the default

This is optional and separate from a trial. It requires a [compatible boot manager](docs/design.md#promotion)
that you trust to install a daily configuration and keep a fallback. Testlap doesn't choose a loader or
edit your boot menu. From the final running `--stay` lap, use the manager's absolute path and a new name:

```sh
bin/testlap promote LAP --manager "$MANAGER" --name "$NAME" --check
```

Review the result. To change the default, repeat without `--check`. The daily image keeps the tested
kernel and initramfs but uses the normal command line, not the trial watchdog. This does not reboot.
Use the manager to verify the first ordinary boot and to retire the configuration before removing the lap.

## Build a local commit

Use `rev` with a Git checkout of the Linux kernel. It builds the commit you approve, ignores uncommitted edits
and leaves your checkout alone. It selects checks from the difference against the commit's first parent.

```sh
bin/testlap rev HEAD --source ~/src/linux --stay
```

Then follow [step 2](#2-save-your-work-and-start-the-lap) with the printed lap name. For a before/after test of
a single commit, prepare `HEAD~1` and `HEAD` with the same options. Plan the parent first and the change second.
Keep the hardware and test steps the same.

## Build options

Local builds default to Aurora's smaller distribution configuration (`-dist-` lap names).
They use `sccache` if installed, otherwise `ccache`, otherwise just Make's incremental objects.
The two profiles keep separate objects. Keep the profile and cache consistent across comparisons.
For local builds you'll need a kernel toolchain including
Clang/LLVM, Rust with `rust-src`, `bindgen` and `pahole`. Testlap lists missing tools before compiling.

| Option | When to use it |
| --- | --- |
| `pr NUMBER --build-here` | Build the PR locally even if GitHub has a matching build. |
| `--fast` | Force a local distribution build even when a PR has a matching GitHub build. |
| `--full` | Use broader CI coverage when the distribution configuration lacks the driver or the commit predates that configuration. |
| `--compiler-cache sccache`, `ccache` or `none` | Pin a cache for local C builds or explicitly disable it. This doesn't bypass GitHub builds. |
| `--jobs 4` | Limit parallel build jobs on a busy Mac. |

For example, to build a PR locally with the broader configuration and no compiler cache:

```sh
bin/testlap pr NUMBER --build-here --full --compiler-cache none
```

## For contributors

See the [boot and recovery design](docs/design.md), the [automatic checks](testlap/checks/) and the
[agent skill](skills/testlap/SKILL.md). Run the harness tests with `python3 -m unittest discover -s tests`.
