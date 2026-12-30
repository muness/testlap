"""The testlap command. Each command says what it did and what to do next."""
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time

from . import bundle, checks, itinerary, machine, promotion, report, source
from .common import Refuse, lap_dir, read_json, require, sha256, state_dir, write_json

HOME = Path(__file__).resolve().parent.parent
ROOT_TOOL = HOME / "root/testlap-root"
REPO = "aurora-silicon/linux"
RESULTS = Path("/var/lib/testlap")


def as_root(reason, *args):
    """One authorization for the whole operation; never ask for credentials on an agent's stdin."""
    command = ["/usr/bin/python3", "-I", str(ROOT_TOOL), *map(str, args)]
    desktop = os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")
    if desktop and shutil.which("pkexec"):
        if shutil.which("omarchy-shell"):
            subprocess.run(["omarchy-shell", "-q", "omarchy.polkit", "expect", " ".join(command), reason],
                           stdin=subprocess.DEVNULL, check=True)
        argv = ["pkexec", "--disable-internal-agent", *command]
    else:
        require(shutil.which("sudo"), "No system authorization available. Nothing was installed.")
        argv = ["sudo", "-n", "--", *command]
    sys.stdout.flush()
    done = subprocess.run(argv, stdin=subprocess.DEVNULL)
    require(done.returncode == 0, "Authorization or staging stopped. Check testlap status before restarting.")


def laps():
    """Lap folders, newest first."""
    base = state_dir() / "laps"
    found = [p for p in base.iterdir() if (p / "plan.json").is_file()] if base.is_dir() else []
    return sorted(found, key=lambda p: (p / "plan.json").stat().st_mtime, reverse=True)


def pick(name, ready=False):
    """The lap that was named, or the newest one."""
    if name:
        path = lap_dir(name)
        require(path.is_dir(), f"There is no lap called {name}. See: testlap status")
        return path
    for path in laps():
        if not ready or (path / "bundle/lap.json").is_file():
            return path
    raise Refuse("There is no lap yet. Start with: testlap pr NUMBER or testlap rev REV")


def install_skill():
    """Link the agent skill into the skill folders this user already has."""
    done = []
    for base in (Path.home() / ".agents/skills", Path.home() / ".claude/skills"):
        link = base / "testlap"
        if base.is_dir() and not os.path.lexists(link):
            link.symlink_to(HOME / "skills/testlap")
        if link.is_symlink() and link.resolve() == HOME / "skills/testlap":
            done.append(str(link))
    return done


def onboard(args):
    profile = machine.detect(trial_path=args.trial_path, aura=args.aura, uboot=args.uboot)
    print(f"{profile['model']}, {profile['board']}, firmware {profile['os_firmware']}")
    print(f"Normal kernel: {profile['normal']['release']}")
    problems = machine.problems(profile)
    if problems:
        print("\nTestlap can't be used here yet:")
        for reason in problems:
            print(" -", reason)
        return 1
    machine.save(profile)
    for link in install_skill():
        print("Agent skill:", link)
    print("\nThis Mac is ready. Nothing was changed outside your home folder.\nNext: testlap pr NUMBER or testlap rev REV")
    return 0


def prepare(args):
    profile = machine.load()
    require(60 <= args.limit <= 3600, "The time limit has to be between 60 and 3600 seconds.")
    require(args.jobs is None or args.jobs > 0, "--jobs must be positive.")
    local = args.command == "rev"
    if local:
        found = source.resolve_local(args.source, args.revision)
        prefix = "rev"
        print(f"Local commit: {found['title']}\nOnly committed files are built.")
    else:
        found = source.resolve(args.number, args.repo)
        require(found["state"] == "OPEN" or args.any_state, f"Pull request {args.number} is {found['state'].lower()}.")
        prefix = f"pr{args.number}"
        print(f"#{args.number} {found['title']}\nby {found['author']}")
    commit = found["commit"]
    names = checks.select(found["files"])
    if args.dock:
        names.insert(0, "dock")
        modules = checks.modules()
        # Include shutdown grace, plus margin for startup and saving results before the alarm.
        minimum = sum(modules[n].SECONDS + checks.GRACE for n in names) + 30
        require(args.limit >= minimum, f"These dock checks need --limit {minimum} or more.")
        bundle.dock_cmdline(profile["normal"]["cmdline"])
    print(f"Commit: {commit}\nChecks: {', '.join(names)}")
    require(args.approve is None or args.approve == commit, "The commit is not the full SHA you approved.")
    # Exact CI artifacts use the broad lap name. Resolve that before choosing
    # the local profile, but don't query Actions for an unapproved preview.
    lap = lap_dir(f"{prefix}-{commit[:8]}")
    build = None
    fast = args.fast is not False
    if not local and not args.build_here and args.fast is not True:
        if (lap / "build/build.json").is_file():
            fast = False
        elif args.approve or (lap / "plan.json").is_file():
            build = source.find_build(found["repo"], commit)
            fast = fast and build is None
    if fast:
        lap = lap_dir(f"{prefix}-dist-{commit[:8]}")
    plan = lap / "plan.json"
    if plan.is_file():
        previous = read_json(plan)["source"]
        require(previous["commit"] == commit and previous["repo"] == found["repo"],
                f"{lap.name} already names another source. Its files were not changed.")
    elif not args.approve:
        print("\nThe kernel has full control of this Mac during the lap. Building locally also runs its scripts as you.")
        raise Refuse(f"Review this commit first. To approve it, repeat with --approve {commit}")
    require(not (lap / "bundle/lap.json").is_file(), f"{lap.name} is already prepared. See: testlap status")
    record = lap / "build/build.json"
    cached = read_json(record) if record.is_file() else None
    if cached is not None:
        require(cached["commit"] == commit == cached.get("built_commit", commit),
                f"The cached build for {lap.name} is not of the commit you chose.")
        require(cached.get("fast", False) is fast,
                f"The cached build for {lap.name} uses a different build profile.")
    if fast:
        print("Fast build: Aurora's distribution config covers fewer drivers. Use --full for the broad config.")
    write_json(plan, {
        "source": {k: found[k] for k in ("repo", "pr", "commit", "title", "base", "files")},
        "checks": names, "stay": args.stay})
    if cached is None:
        if build:
            source.fetch(lap, build)
        else:
            cache = args.compiler_cache
            if cache is None:
                cache = next((name for name in ("sccache", "ccache") if shutil.which(name)), None)
                if not cache:
                    print("No sccache or ccache on PATH. Building without a compiler cache.")
            elif cache == "none":
                cache = None
            print("Building the kernel on this Mac. This takes a while.")
            source.build_local(lap, commit, source=args.source, jobs=args.jobs, repo=found["repo"],
                               fast=fast, compiler_cache=cache)
        cached = read_json(record)
    release = cached["release"]
    require(not source.release_installed(release),
            f"A kernel called {release} is already installed. If it is from an earlier lap, remove that lap first.")
    source.pick_dtb(lap, profile["board"])
    bundle.make(lap, profile, args.limit)
    print(f"\n{lap.name} is prepared. Nothing is installed yet.")
    if args.stay:
        print("Interactive lap: wait for 'ready for manual testing' in testlap status before using the desktop.")
    elif args.dock:
        print(itinerary.DOCK_SETUP)
    print(f"Next: testlap run {lap.name}")
    return 0


def run(args):
    """Stage the selected, unrun suffix in one privileged operation. Never infer a queue from build dates."""
    current = running_lap()
    selected = itinerary.load()
    planned = bool(selected)
    if not selected:
        require(args.lap, "Name a prepared lap or select an ordered plan first.")
        selected = itinerary.selection([args.lap], None)
    view = boot_plan(selected)
    print(itinerary.text(view))
    pending = next((s for s in view["steps"] if s["phase"] == "pending"), None)
    if pending and args.lap in (None, pending["id"]):
        print("A restart is already pending. Nothing changed.")
        return 0
    first = view["to_arm"]
    require(first and args.lap in (None, first), "Not the next planned run. Check testlap resume.")
    steps = [s for s in view["steps"] if s["phase"] == "planned"]
    items = []
    facts = {}
    if current:
        require(current == view["running"] and args.lap == first and manual_ready(RESULTS / current),
                "Finish the manual lap, then explicitly name the new first lap. See testlap resume.")
        items.extend(("--from-stay", current, Path("/proc/sys/kernel/random/boot_id").read_text().strip()))
        facts = read_json(RESULTS / current / "baseline.json")
        facts.pop("dock", None)
        release = facts.get("health", {}).get("release")
        require(release, "The saved health baseline is missing.")
        print(f"Reusing the {release} baseline. The system will verify its origin and the completed handoff.")
    for step in steps:
        lap = lap_dir(step["id"])
        manifest = lap / "bundle/lap.json"
        digest = sha256(manifest)
        data = read_json(manifest)
        require(data["source"]["commit"] == step["commit"], "Build changed. Review the plan again.")
        print(f"{lap.name}: {step['commit']} · {step['release']}\nManifest: {digest}")
        baseline = lap / "baseline.json"
        missing = [name for name in data["checks"] if name not in facts]
        if current:
            modules = checks.modules()
            require(not any(n != "dock" and hasattr(modules[n], "baseline") for n in missing),
                    "A new check needs a fresh daily baseline. Return to your normal kernel first.")
            if "dock" in missing:
                from .checks import dock
                facts["dock"] = dock.snapshot(Path("/")) | {"reference_release": view["kernel"]}
                print(f"Matching dock and display identities against the current setup on {view['kernel']}.")
        elif missing:
            facts.update(checks.baseline(missing, data["machine"], Path("/")))
        if "dock" in data["checks"]:
            from .checks import dock
            require(dock.valid_baseline(facts.get("dock")),
                    "Connect the Thunderbolt dock and exactly two external DP displays on one card. "
                    "Testlap needs readable monitor and router identities. Nothing armed.")
        write_json(baseline, {k: facts[k] for k in data["checks"] if k in facts})
        items.extend(("--item", lap.name, manifest.parent, digest, baseline))
    order = " → ".join(s["id"] for s in steps)
    print(f"Install: {order}. Arm only {first}. Automatic trials restart themselves. Interactive trials wait for you.")
    as_root(f"Testlap: install {order} and arm {first} for one boot. No restart now.", "queue", first, *items)
    if not planned:
        try:
            write_json(state_dir() / "last-run.json", selected)
        except OSError as err:
            print(f"Could not save the handoff: {err}. After restart: testlap resume {first}", file=sys.stderr)
    print(f"READY. Next boot: {first}.")
    if steps[0]["boot_setup"]:
        print(f"Before restarting: {steps[0]['boot_setup']}")
    print(f"Unlock the disk promptly if asked. To cancel before restarting: testlap cancel {first}")
    return 0


def advance(args):
    """Only acknowledge a preauthorized successor, never supply a new kernel or reboot."""
    current = running_lap()
    require(current, "No trial is running. See testlap resume.")
    view = boot_plan(itinerary.load() or {current: {}})
    require(view["advance"] == args.lap, "No matching successor ready. Check testlap resume.")
    request = f"{Path('/proc/sys/kernel/random/boot_id').read_text().strip()} {args.lap}\n"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(60)
            # The watchdog publishes readiness just before the lap service opens its listener.
            deadline = time.monotonic() + 3
            while True:
                try:
                    client.connect(str(RESULTS / current / "next.sock"))
                    break
                except (FileNotFoundError, ConnectionRefusedError):
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.1)
            client.sendall(request.encode("ascii"))
            with client.makefile("rb") as reply:
                answer = reply.readline(4096)
    except OSError as err:
        raise Refuse(f"Could not confirm the next boot: {err}. Check testlap resume before restarting.") from err
    if answer != b"READY\n":
        reason = answer.decode("utf-8", "replace").strip() or "No confirmation from the queue."
        raise Refuse(f"{reason} Check testlap resume before restarting.")
    print(f"READY. Next boot: {args.lap}.")
    print(boot_plan(itinerary.load())["next"])
    return 0


def show_report(args):
    lap = pick(args.lap, ready=True)
    data = read_json(lap / "bundle/lap.json")
    out = RESULTS / lap.name / "results"
    require((out / "result.json").is_file(), f"{lap.name} has no result yet. See: testlap status")
    shutil.copytree(out, lap / "results", dirs_exist_ok=True)
    result = read_json(out / "result.json")
    if args.row:
        baseline = out.parent / "baseline.json"
        saved = read_json(baseline) if baseline.is_file() else {}
        print(report.row(result, data, saved.get("health", {}).get("release")))
    else:
        print(report.text(result, data))
    if not args.row:
        print(f"\nLogs: {lap / 'results'}\nHardware row to review: testlap report {lap.name} --row")
        if (out.parent / "promoted.json").exists():
            print(promotion.RETAINED)
        elif running_lap() == lap.name:
            print("Restart into your normal system before removing this kernel.")
        else:
            print(f"Remove the test kernel: testlap remove {lap.name}")
    return 0


def running_lap():
    chosen = Path("/proc/device-tree/chosen/testlap,lap")
    return chosen.read_bytes().rstrip(b"\0").decode("ascii") if chosen.is_file() else None


def manual_ready(state):
    """Only the alarm's acknowledgement from this boot releases the desktop."""
    ready = state / "staying.json"
    return (ready.is_file() and
            read_json(ready).get("boot_id") == Path("/proc/sys/kernel/random/boot_id").read_text().strip())


def boot_plan(selected):
    return itinerary.snapshot(selected, running_lap(), RESULTS, manual_ready)


def resume(args):
    """Give an already resumed agent live facts, never a command to start an agent."""
    current = running_lap()
    selected = itinerary.load()
    if args.lap:
        selected = {args.lap: {}}
    elif not selected:
        last = state_dir() / "last-run.json"
        selected = read_json(last) if last.is_file() else {}
        if current and current not in selected:
            selected = {current: {}}
    require(selected, "No active plan or saved run. Use testlap status, then testlap resume LAP.")
    view = itinerary.snapshot(selected, current, RESULTS, manual_ready)
    release = view["kernel"]
    for step in view["steps"]:
        if step["current"]:
            require(step["release"] == release,
                    f"Running kernel {release} does not match {step['id']}. Stop and investigate.")
    if args.note is not None:
        step = next((s for s in view["steps"] if s["current"]), None)
        require(step and step["phase"] == "ready" and step.get("started"),
                "Only record observations on the current ready lap with a result.")
        text = args.note.strip()
        require(text and text.isprintable(), "Write the observation on one line.")
        step["observations"].append(text)
        write_json(lap_dir(current) / "observations/notes.json",
                   {"started": step["started"], "notes": step["observations"]})
    view["agent"] = itinerary.review(view)
    print(json.dumps(view, ensure_ascii=False) if args.json else itinerary.handoff(view))
    return 0


def plan(args):
    current = running_lap()
    if args.clear or args.entries:
        require(not itinerary.live_queue(current, RESULTS),
                "A batch is active. Finish it or cancel the pending boot before changing the plan.")
    if args.clear:
        require(not args.entries and not args.show, "Use --clear on its own.")
        itinerary.path().unlink(missing_ok=True)
        print("Plan cleared. This does not cancel an armed boot.")
        return 0
    selected = itinerary.selection(args.entries, current) if args.entries else itinerary.load()
    if not selected and current:
        selected = {current: {}}
    require(selected, "No plan yet. Use testlap plan LAP [LAP ...]. See: testlap status")
    view = boot_plan(selected)
    if args.entries:
        write_json(itinerary.path(), selected)
    print(itinerary.text(view), flush=True)
    if args.show:
        from . import window
        if not window.show(lambda: boot_plan(selected)):
            print("No GTK desktop available. Use testlap plan to see these steps again.", file=sys.stderr)
    return 0


def prompt(args):
    current = running_lap()
    name = args.lap or current
    require(name, "No lap is running. Use testlap prompt LAP --message TEXT to set a reminder.")
    lap = pick(name)
    manifest = lap / "bundle/lap.json"
    require(manifest.is_file(), f"{name} is not prepared yet.")
    data = read_json(manifest)
    changes = {key: value.strip() for key, value in (
        ("boot_setup", args.before_boot), ("return_setup", args.before_return)) if value is not None}
    message = args.message.strip() if args.message is not None else None
    if message is not None or "return_setup" in changes or not changes:
        require(data.get("stay"), f"{name} restarts automatically. Only --stay laps have a manual step.")
    for text in (message, *changes.values()):
        if text is not None:
            require(text and text.isprintable(), "Write each instruction on one line.")
    if changes:
        write_json(lap / "setup.json", itinerary.setup(lap) | changes)
        print(f"Saved boot conditions for {name}.")
    if message is not None:
        (lap / "manual.txt").write_text(message, encoding="utf-8")
        print(f"Manual check for {name}: {message}")
    if changes or message is not None:
        return 0
    require(name == current, f"{name} is not running. See: testlap status")
    require(manual_ready(RESULTS / name), "Not ready yet. The Mac may restart automatically. Check testlap status.")
    print(f"{name} is ready for manual testing.\n{itinerary.instruction(lap)}")
    return 0


def status(args):
    found = laps()
    current = running_lap()
    selected = itinerary.load()
    if selected:
        print(itinerary.text(boot_plan(selected)))
        found = [lap for lap in found if lap.name not in selected]
        if not found:
            return 0
        print("\nOther laps (not in the plan):")
    elif current:
        print(f"Current run: {current}\nKernel: {os.uname().release}")
    if not found:
        print("No laps yet. Start with: testlap pr NUMBER or testlap rev REV")
    for lap in found:
        plan = read_json(lap / "plan.json")
        state = RESULTS / lap.name
        if current == lap.name:
            if plan.get("stay") and manual_ready(state):
                print(f"{lap.name:20} ready for manual testing; restart when done. No other lap is queued.\n"
                      f"  {itinerary.instruction(lap)}\n  Automatic results: testlap report {lap.name}")
                continue
            label = "running; may restart automatically"
        elif (state / "results/result.json").is_file():
            label = "has a result"
        elif state.is_dir():
            label = "installed, no result yet"
        elif (lap / "bundle/lap.json").is_file():
            label = "prepared (interactive)" if plan.get("stay") else "prepared"
        else:
            label = "not finished preparing"
        print(f"{lap.name:20} {label:24} {plan['source']['title']}")
    return 0


def root_action(name, done):
    def action(args):
        lap = pick(args.lap, ready=True)
        if name == "remove":
            require(not (RESULTS / lap.name / "promoted.json").exists(), promotion.RETAINED)
        as_root(f"Testlap: {name} {lap.name}", name, lap.name)
        print(done.format(lap.name))
        return 0
    return action


def main(argv=None):
    parser = argparse.ArgumentParser(prog="testlap", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name, action, text):
        p = sub.add_parser(name, help=text, description=text)
        p.set_defaults(action=action)
        return p

    p = command("onboard", onboard, "Look at this Mac and say whether Testlap can be used on it")
    p.add_argument("--trial-path", help="name of the trial boot image on the EFI partition")
    p.add_argument("--aura", help="Aura file to use instead of the installed one")
    p.add_argument("--uboot", help="U-Boot file to use instead of the installed one")
    pr = command("pr", prepare, "Get a pull request's kernel ready")
    pr.add_argument("number", type=int)
    pr.add_argument("--repo", default=REPO)
    pr.add_argument("--build-here", action="store_true", help="build it even if a finished build can be downloaded")
    pr.add_argument("--source", help="a kernel checkout to take history from; it is not changed")
    pr.add_argument("--any-state", action="store_true", help="also accept a merged or closed pull request")
    rev = command("rev", prepare, "Build a committed revision from a local Linux checkout")
    rev.add_argument("revision", metavar="REV", help="commit, branch or tag; uncommitted changes are ignored")
    rev.add_argument("--source", default=".", help="local kernel checkout (default: current directory)")
    for p in (pr, rev):
        p.add_argument("--approve", metavar="COMMIT", help="full commit approved for this build")
        p.add_argument("--jobs", type=int)
        profile = p.add_mutually_exclusive_group()
        profile.add_argument("--fast", action="store_true", default=None,
                             help="force a local Aurora distribution build (default for local builds)")
        profile.add_argument("--full", action="store_false", dest="fast",
                             help="use the broader CI configuration instead of the local distribution default")
        p.add_argument("--compiler-cache", choices=("sccache", "ccache", "none"),
                       help="local C builds default to sccache, then ccache if installed. Use none to disable")
        p.add_argument("--limit", type=int, default=300, metavar="SECONDS", help="longest time the checks may take")
        mode = p.add_mutually_exclusive_group()
        mode.add_argument("--stay", action="store_true", help="stay on the test kernel after checks until you restart")
        mode.add_argument("--dock", action="store_true",
                          help="cycle two external DisplayPort outputs before login, then restart automatically")
    p = command("next", advance, "Finish an interactive check and arm its already approved successor")
    p.add_argument("lap", help="expected next lap ID")
    p = command("promote", promotion.promote, "Offer the running final --stay lap to your daily boot manager")
    p.add_argument("lap", help="exact ID of the running lap")
    p.add_argument("--manager", required=True, type=Path, help="absolute path to the trusted promotion executable")
    p.add_argument("--name", required=True, help="configuration name for your daily boot manager")
    p.add_argument("--check", action="store_true", help="prepare and validate only; do not change the boot setup")
    for name, action, text in (
            ("run", run, "Stage the remaining planned laps together, or one named lap without a plan"),
            ("cancel", root_action("cancel", "{0} is cancelled. The next start is your normal system.\n"
                                             "To use it again later, first: testlap remove {0}"),
             "Call off a lap that has not started"),
            ("remove", root_action("remove", "{0}'s kernel is removed. Its results are kept."),
             "Delete a lap's kernel and files")):
        command(name, action, text).add_argument("lap", nargs="?")
    p = command("report", show_report, "Show a lap's result")
    p.add_argument("lap", nargs="?")
    p.add_argument("--row", action="store_true", help="print only the comment for the pull request")
    command("status", status, "List laps")
    p = command("resume", resume, "Brief a returning agent on this boot, evidence and next checks")
    p.add_argument("lap", nargs="?", help="one specific lap instead of the active plan")
    p.add_argument("--json", action="store_true", help="print the handoff as structured data")
    p.add_argument("--note", help="record a physical observation for the current ready lap, separate from checks")
    p = command("plan", plan, "Show or replace the boot plan. This never arms a kernel.")
    p.add_argument("entries", metavar="LAP[=LABEL]", nargs="*", help="prepared laps in test order, with optional names")
    p.add_argument("--show", action="store_true", help="open the desktop boot plan")
    p.add_argument("--clear", action="store_true", help="forget the plan without cancelling a boot")
    p = command("prompt", prompt, "Set reboot conditions or show the current manual check")
    p.add_argument("lap", nargs="?")
    p.add_argument("--before-boot", help="physical setup before arming and through the trial boot")
    p.add_argument("--before-return", help="setup before restarting from a --stay trial to the normal kernel")
    p.add_argument("--message", help="what to do when this lap is ready, on one line")

    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        print("Run testlap as yourself. It asks for your password when it needs it.", file=sys.stderr)
        return 1
    try:
        return args.action(args)
    except (Refuse, OSError, subprocess.CalledProcessError) as why:
        print(f"testlap: {why}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130
