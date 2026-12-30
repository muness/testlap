# Testlap design

Testlap boots an unreleased build once on an Apple silicon Mac running Aurora Linux, checks it, returns to the
normal system and reports. One boot of one build is a *lap*.

## Rules that every part keeps

1. The normal system is never modified: not its kernel, boot image (`m1n1/boot.bin`), boot menu, default entry or macOS.
2. Nothing is assumed about the Mac. Board, SoC, partitions, file systems, firmware and devices are detected and
   recorded by `onboard`. No model name, partition ID, user name or device address appears in the code.
   Whatever is unusual about one Mac is a value in that Mac's profile.
3. Testlap builds only the exact commit the user approved, and records it. A local revision resolves to a commit
   before approval; uncommitted edits are not included. Local builds of `rev` never fall back to GitHub.
4. A lap is armed at most once. Every interruption ends on the normal system.
5. The root part uses only files it has copied to root-owned places and checked against the approved manifest digest.
   No boot service reads from a home folder.
6. An unknown or unsupported state is refused with a plain reason. A check that cannot run says so; it never passes.
7. Python 3 standard library only, plus tools the distribution already has. No network access in the root part.

## Files

| Path | Holds |
| --- | --- |
| `testlap/cli.py` | Commands; thin, calls the modules below |
| `testlap/common.py` | `Refuse`, digests, paths, `run()` |
| `testlap/machine.py` | `detect()`, `load()`, `save()`: the Mac's profile |
| `testlap/source.py` | Pull request to exact commit; download a CI build or build locally |
| `testlap/bundle.py` | Trial boot image, manifest, everything root will install |
| `testlap/report.py` | Result text and hardware row |
| `testlap/promotion.py` | Verify a final interactive lap and export its daily candidate as the calling user |
| `testlap/checks/` | One module per check |
| `root/testlap-root` | One authorization to stage and arm a queue; cancel and remove |
| `root/testlap-boot` | Runs on the trial boot: return, checks, reboot |
| `root/*.service` | Units for `testlap-boot` |

The user's `boot-plan.json` names the selected laps in order, pinned to their commits. Each manual task
lives in `manual.txt` beside `plan.json`, outside the boot bundle. Neither is a privileged input.
The returning agent reads `testlap resume` for the current boot, evidence and next step. Session
restoration belongs to the agent. Like `status`, this requires `staying.json` with this boot ID for
interactive readiness. A saved result alone is insufficient. No login hook is needed. The only GUI
is the explicitly requested `plan --show` view. It cannot arm, restart or change a verdict.

User state is `${XDG_DATA_HOME:-~/.local/share}/testlap`, called `$STATE`:

- `$STATE/machine.json`
- `$STATE/laps/<id>/plan.json`: the approved commit and the chosen checks; `baseline.json`: facts from the normal kernel
- `$STATE/laps/<id>/build/`: `Image`, `modules.tar.zst`, `board.dtb`, `config`, `build.json`
- `$STATE/laps/<id>/bundle/`: what `testlap-root install` takes, with `lap.json`
- `$STATE/laps/<id>/results/`: copied from `/var/lib/testlap/<id>/results` by `report`

System paths, all root-owned:

- `/usr/local/lib/testlap/<id>/`: `testlap-boot`, the `testlap` package, `lap.json`
- `/var/lib/testlap/<id>/`: state files and `results/` (readable by the installing user's group)
- `/boot/testlap-<id>.efi`: the lap's UKI
- `<ESP>/<machine.trial_path>`: the trial boot image, only while armed
- `/usr/lib/modules/<release>`: the build's modules; refused if the release is already installed

`<id>` is `pr<number>-<first 8 of commit>`, or `rev-<first 8>`: `[a-z0-9-]`, at most 24 characters.
The default local profile inserts `dist-` before the hash and gives the kernel a distinct release.
`--full` and downloaded CI builds use the unsuffixed profile. Both profiles share
a source checkout but keep separate objects: `objects` for `aurora_defconfig`, `objects-dist` for the approved
commit's `aurora_dist_defconfig asahi.config aurora-dist.config`. The manifest records the build's profile;
older manifests without `source.fast` count as broad builds.

## machine.json

    {"schema": 1,
     "model": "Apple MacBook Pro (…)", "board": "apple,…", "soc": "apple,…",
     "os_firmware": "…", "system_firmware": "…", "boot_security": "off",
     "esp":  {"mount": "…", "partuuid": "…", "partnum": 4, "fstype": "vfat", "free": 0},
     "boot": {"mount": "/boot", "partuuid": "…", "partnum": 5, "fstype": "ext4", "free": 0},
     "loader": {"aura": "/usr/lib/asahi-boot/m1n1.bin", "uboot": "/usr/lib/asahi-boot/u-boot-nodtb.bin",
                "stage2_version": "…", "config_lines": ["chosen.…=…"]},
     "normal": {"release": "…", "cmdline": "…"},
     "trial_path": "m1n1/testlap.bin"}

`loader.takes_trials` accepts a trial-capable Aura first stage or a running `aurora,trial`.
A pre-Aura first stage can instead load an intermediate Aura reader. The machine's boot manager
must identify that reader in `/etc/testlap/chainloader.json`. Testlap reads this file; it never
creates it or infers the boot chain from the board or a second-stage version. The file and its
`/etc/testlap` directory must be root-owned and not writable by group or others. Schema 1 has
exactly these fields (replace the placeholders with the installed values):

    {"schema": 1, "esp": "<partuuid>", "selector": "m1n1/boot.bin",
     "selector_sha256": "<64 lowercase hex>", "flag": "aurora,example-selector",
     "fallback": "m1n1/example-stock.bin", "fallback_sha256": "<64 lowercase hex>"}

`esp` is the mounted internal EFI partition's lowercase PARTUUID. Both paths are relative to
that partition, without links or traversal. They must differ from each other and the trial path
even ignoring case. The `aurora,` flag must read `1` under `/proc/device-tree/chosen`. Both hashes
cover the **entire** files, including the selector's required final two lines (each LF-terminated):

    chosen.<flag>=1
    chainload=<esp>;<fallback>

The boot manager must update the pins when either image changes. Missing, unreadable, malformed
or mismatched evidence cannot establish one-time boot support.

`trial_path` can be set by hand with `testlap onboard --trial-path`. It is needed on a Mac whose own boot menu only
recognises certain trial names.

## Boot path

1. The trial boot image is the installed Aura, this Mac's device tree from the build, and the installed U-Boot, joined
   as `update-m1n1` joins them, followed by the same config lines and
   `chosen.testlap,lap=<id>`. U-Boot's built-in environment is edited in place, same length: only `bootcmd` changes and
   unused variables make room. It loads `/testlap-<id>.efi` from the boot partition and starts it; if that fails it resets.
2. `<ESP>/aura-try` is `armed\n<trial_path>\n`. Aura rewrites `armed` to `spent` on the disk before it loads the image,
   so an attempt that never reaches Linux is followed by the normal system.
   A `uboot.env` saved on the ESP would override this, so `arm` refuses if there is one. U-Boot reads partition numbers
   as hexadecimal.
3. The UKI is systemd-stub, the build's `Image`, an initramfs for its modules, and the normal command line plus
   `panic=10 watchdog.open_timeout=180`: a start that gets stuck before the alarm runs is reset by the hardware.
4. On the lap's boot, `testlap-return.service` puts back the exact marker that was there before arming (or removes it if
   there was none) and deletes the trial image, before any check runs. On any other boot it does the same if a lap is
   left over, and records that the lap did not reach Linux.
5. `testlap-alarm.service` feeds the hardware watchdog. Unless an interactive handoff succeeds, it requests a restart
   60 s after the lap's limit, counted from the kernel's start, and forces it 30 s later.
6. `testlap-lap.service` checks identity (lap ID in the device tree, kernel release), runs the checks, saves results and
   logs, and normally restarts. With `--stay`, a confirmed return path and completed checks allow a handoff to the
   desktop. A failed hardware check is still a finding; a crashed or timed-out check is not a completed check.
   Only the alarm can confirm that it disarmed the watchdog. `testlap status` requires its `staying.json` for the
   **current boot** before saying the desktop is ready. Until a successor is armed, restart returns to normal.

## Batches

The user approves an ordered list, not a directory of builds. Testlap captures the baseline on the normal
kernel and submits all selected manifest digests to one privileged invocation. Only the first boot is armed.
An automatic lap can advance after a confirmed return and a complete result, even if a hardware finding was
negative. A missed boot, interrupted check or mismatched identity must not advance.

For a hands-on lap, the watchdog hands off first. The installing user can then acknowledge the next
approved ID with `testlap next`. That acknowledgement doesn't select a kernel or restart the machine.
The root-owned queue, checked installation and actual boot determine the only permitted successor.
For a new batch from a completed manual trial, Testlap keeps the original boot profile but verifies the
health baseline against the kernel running when the first trial was armed, not the version seen during
onboarding. Each successor carries that release in its boot receipt. For older receipts where the baseline
differs from the profile, the kernel journal for the exact arming boot must confirm the baseline.
Boot services never run a command from the user plan. Each successor still uses Aura's one-shot marker.

## lap.json

    {"schema": 1, "id": "…", "limit": 300, "stay": false,
     "source": {"repo": "…", "pr": 7648, "commit": "<40>", "title": "…", "base": "<40>", "files": ["…"],
                "origin": "ci" | "local", "run_url": "…", "fast": false},
     "machine": { …machine.json… },
     "release": "…", "checks": ["health", "…"],
     "files": {"<path in bundle>": "<sha256>", …}}

The manifest digest is the SHA-256 of `lap.json`; `run` shows it and passes it to `testlap-root`.
For `rev`, `repo` and `pr` are null, `base` is the first parent (null for a root commit), and `files` lists
changes against that parent. Older manifests without `stay` request an automatic restart.

## Checks

A check module defines:

    NAME = "bluetooth_sleep"
    TITLE = "Bluetooth sleeps when switched off"
    PATHS = ("drivers/bluetooth/hci_bcm4377*",)   # pull request files that select it; () = always
    SECONDS = 60                                  # its share of the limit
    def available(ctx) -> str | None              # a plain reason it cannot run on this Mac, or None
    def run(ctx) -> Result                        # Result(status, summary, facts)

`status` is `pass`, `fail`, `skip` or `inconclusive`. `ctx` has `machine`, `lap`, `out` (a folder), `log(text)`,
`root` (`Path("/")`, or a fake root in tests), `sh(argv, timeout)` and `baseline` (facts the same check saved on the
normal kernel before the lap, or None). Checks find devices by driver, class or compatible string, never by address.

## Results

`results/result.json`:

    {"schema": 1, "id": "…", "commit": "…", "release": "…", "reached_linux": true, "identity": "ok",
     "started": "…", "finished": "…", "ended_by": "checks" | "limit" | "reset" | "error",
     "checks": [{"name": "…", "title": "…", "status": "…", "summary": "…", "facts": {}, "seconds": 0}]}

plus `kernel.log`, `kernel-new-errors.txt` and `failed-units.txt`.

## Promotion

Only `promote` invokes an explicitly named external manager. It never runs the manager as root:
`MANAGER --candidate DIR --name NAME [--check]`. `--check` may prepare files but must not change the boot
setup. The private directory lasts only for the call. It contains `daily.efi` (same PE sections except
`.cmdline`), `cmdline`, `board.dtb`, `aura.bin` and `promotion.json`. Schema 1 names `lap`, `commit`,
`release`, `board`, `boot_id` and SHA-256 digests `manifest`, `trial_uki`, `stage2` (trial), `image`
(kernel), `dtb`, `uki` (daily) and `cmdline` (daily). The actual checks are reported, not reclassified.

The manager owns authorization, loader configuration, safe fallback and first-boot verification.
Before switching, hold the same exclusive `/var/lib` directory lock as `testlap-root`. Revalidate
the running handoff, restored marker, installed manifest and artifacts against root-owned state.
Treat the candidate as untrusted data. Verify the daily image and preserve the running modules.
Atomically publish a root-owned `/var/lib/testlap/LAP/promoted.json` with `schema`, `release`, `commit`,
`manifest` and `uki` from the verified export before making it selectable. Keep the receipt until
the manager has retired all uses of the release under that lock. A retained release cannot be
overwritten, armed or removed by Testlap. A normal boot can have the same release as a lap;
only the trial carries `chosen.testlap,lap`.

## Known limits

- No bundled daily boot manager. Promotion currently needs a plain Aura payload without extra loader settings.
- Rehearsal in an emulator and trials of boot loader, U-Boot or graphics changes are not there yet.
- mkinitcpio is the only initramfs tool supported.
- Device tree overlays that a distribution adds to its normal boot image are not applied to the lap's device tree.
- If the power fails after Linux has started but before the first note is saved, the lap is reported as never reaching
  Linux.
