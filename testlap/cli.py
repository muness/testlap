"""The testlap command. Each command says what it did and what to do next."""
import argparse
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

from . import bundle, checks, itinerary, machine, report, source, window
from .common import Refuse, lap_dir, read_json, require, sha256, state_dir, write_json

HOME = Path(__file__).resolve().parent.parent
ROOT_TOOL = HOME / "root/testlap-root"
REPO = "aurora-silicon/linux"
RESULTS = Path("/var/lib/testlap")


def confirm(question):
    if not sys.stdin.isatty():
        raise Refuse("This needs your answer, so run it in a terminal.")
    return input(question + " Type yes to go on: ").strip().lower() == "yes"


def as_root(*args):
    """Run the root part. sudo asks for the password in this terminal."""
    done = subprocess.run(["sudo", "--", sys.executable, "-I", str(ROOT_TOOL), *map(str, args)])
    if done.returncode:
        raise Refuse("The root part stopped, for the reason above.")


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
    if args.fast:
        prefix += "-dist"
        print("Fast build: Aurora's distribution config covers fewer drivers than the broad CI build.")
    lap = lap_dir(f"{prefix}-{commit[:8]}")
    plan = lap / "plan.json"
    names = checks.select(found["files"])
    print(f"Commit: {commit}\nChecks: {', '.join(names)}")
    require(args.approve is None or args.approve == commit, "The commit is not the full SHA you approved.")
    if plan.is_file():
        previous = read_json(plan)["source"]
        require(previous["commit"] == commit and previous["repo"] == found["repo"],
                f"{lap.name} already names another source. Its files were not changed.")
    elif not args.approve:
        print("\nThe kernel has full control of this Mac during the lap. Building locally also runs its scripts as you.")
        require(confirm("Allow exactly this commit?"), "Not approved; nothing was done.")
    require(not (lap / "bundle/lap.json").is_file(), f"{lap.name} is already prepared. See: testlap status")
    record = lap / "build/build.json"
    cached = read_json(record) if record.is_file() else None
    if cached is not None:
        require(cached["commit"] == commit == cached.get("built_commit", commit),
                f"The cached build for {lap.name} is not of the commit you chose.")
        require(cached.get("fast", False) is args.fast,
                f"The cached build for {lap.name} uses a different build profile.")
    write_json(plan, {
        "source": {k: found[k] for k in ("repo", "pr", "commit", "title", "base", "files")},
        "checks": names, "stay": args.stay})
    if cached is None:
        build = None if local or args.fast or args.build_here else source.find_build(found["repo"], commit)
        if build:
            source.fetch(lap, build)
        else:
            print("Building the kernel on this Mac. This takes a while.")
            source.build_local(lap, commit, source=args.source, jobs=args.jobs, repo=found["repo"],
                               fast=args.fast, compiler_cache=args.compiler_cache)
        cached = read_json(record)
    release = cached["release"]
    require(not source.release_installed(release),
            f"A kernel called {release} is already installed. If it is from an earlier lap, remove that lap first.")
    source.pick_dtb(lap, profile["board"])
    bundle.make(lap, profile, args.limit)
    print(f"\n{lap.name} is prepared. Nothing is installed yet.")
    if args.stay:
        print("Interactive lap: wait for 'ready for manual testing' in testlap status before using the desktop.")
    print(f"Next: testlap run {lap.name}")
    return 0


def run(args):
    selected = itinerary.load()
    require(not selected or args.lap, "Name the lap to arm. See: testlap plan")
    lap = pick(args.lap, ready=True)
    if selected:
        require(lap.name in selected, "That lap is outside the boot plan. Replace it or use testlap plan --clear.")
        require(not running_lap(), "Restart into your normal kernel before arming another lap.")
        view = boot_plan(selected)
        print(itinerary.text(view))
        require(view["to_arm"] == lap.name,
                "That is not the next planned test. Review testlap plan or use testlap plan --clear.")
    manifest = lap / "bundle/lap.json"
    data = read_json(manifest)
    digest = sha256(manifest)
    src = data["source"]
    print(f"{lap.name}: {src['title']}\ncommit {src['commit']}\nkernel {data['release']}\nfiles  {digest}")
    after = ("It restarts into your normal system by itself." if not data.get("stay") else
             "Sign in and wait for the desktop prompt or 'ready for manual testing' in testlap status.\n"
             "    Until then the Mac may restart automatically. Restart normally when done. No other lap will start.")
    print(f"""
What will happen:
 1. You type your password and Testlap installs the test kernel next to your normal one.
 2. You restart. This Mac starts the test kernel, once.
 3. It checks itself for up to {data['limit']} seconds after startup. If asked for your disk password,
    type it as usual, or it gives up after about 3 minutes.
 4. {after}
If the screen stays dark for more than 10 minutes, hold the power button until the Mac turns off, then turn it on.
It starts your normal system.""")
    require(confirm("Save your work first."), "Nothing was installed.")
    names = data["checks"]
    write_json(lap / "baseline.json", checks.baseline(names, data["machine"], Path("/")))
    as_root("install", lap.name, "--bundle", manifest.parent, "--manifest", digest)
    as_root("arm", lap.name, "--baseline", lap / "baseline.json")
    if not selected:
        try:
            write_json(state_dir() / "last-run.json", {lap.name: {"commit": data["source"]["commit"]}})
        except OSError as err:
            print(f"Could not save the handoff: {err}. After restart: testlap resume {lap.name}", file=sys.stderr)
    if data.get("stay") or selected:
        register_prompt(lap)
    if selected:
        print(itinerary.text(boot_plan(selected)))
    print(f"\nREADY. Restart when you like. Have your agent run: testlap resume\nChanged your mind? testlap cancel {lap.name}")
    return 0


def show_report(args):
    lap = pick(args.lap, ready=True)
    data = read_json(lap / "bundle/lap.json")
    out = RESULTS / lap.name / "results"
    require((out / "result.json").is_file(), f"{lap.name} has no result yet. See: testlap status")
    shutil.copytree(out, lap / "results", dirs_exist_ok=True)
    result = read_json(out / "result.json")
    print(report.row(result, data) if args.row else report.text(result, data))
    if not args.row:
        print(f"\nLogs: {lap / 'results'}\nHardware row to review: testlap report {lap.name} --row")
        if running_lap() == lap.name:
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


def login_entry(lap):
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config / "autostart" / f"testlap-{lap.name}.desktop"


def register_prompt(lap):
    """User session only. A missing desktop must not obscure the fact that the Mac is already armed."""
    entry = login_entry(lap)
    program = str(HOME / "bin/testlap")
    if not program.isprintable():
        print("Desktop prompt unavailable. After signing in, check testlap status.", file=sys.stderr)
        return
    # Exec is a desktop entry, not a shell. No commit title or user message goes into the command.
    program = re.sub(r'(["`$\\])', r'\\\1', program).replace("\\", "\\\\").replace("%", "%%")
    try:
        entry.parent.mkdir(parents=True, exist_ok=True)
        content = ("[Desktop Entry]\nType=Application\nName=Testlap boot plan\n"
                   f'Exec="{program}" prompt {lap.name} --on-login\n')
        if entry.is_file() and entry.read_text(encoding="utf-8") == content:
            return
        with entry.open("x", encoding="utf-8") as f:
            f.write(content)
    except (OSError, UnicodeError) as err:
        print(f"Could not set up the desktop prompt: {err}. After signing in, check testlap status.", file=sys.stderr)


def clear_prompt(lap):
    entry = login_entry(lap)
    try:
        if entry.is_file() and entry.read_text(encoding="utf-8").endswith(f'" prompt {lap.name} --on-login\n'):
            entry.unlink()
    except (OSError, UnicodeError) as err:
        print(f"Could not clean up {entry}: {err}", file=sys.stderr)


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
    release = os.uname().release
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
    view.update(kernel=release, agent=itinerary.review(view))
    print(json.dumps(view, ensure_ascii=False) if args.json else itinerary.handoff(view))
    return 0


def plan(args):
    current = running_lap()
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
        for step in view["steps"]:
            if step["current"] or step["phase"] == "pending":
                register_prompt(pick(step["id"]))
    print(itinerary.text(view), flush=True)
    if args.show and not window.show(lambda: boot_plan(selected)):
        print("No GTK desktop available. Use testlap plan to see these steps again.", file=sys.stderr)
    return 0


def prompt(args):
    current = running_lap()
    selected = itinerary.load()
    if args.on_login and current != args.lap:
        # The return service runs before login. Don't mistake a second login before reboot for a return.
        if current:
            return 0
        state = RESULTS / args.lap
        if not (state / "returned.json").is_file() or (state / "pending.json").exists():
            return 0
        lap = pick(args.lap)
        if args.lap in selected and not window.show(lambda: boot_plan(selected)):
            view = boot_plan(selected)
            notify(view["headline"], view["detail"] + "\nSee: testlap plan")
        clear_prompt(lap)
        return 0
    name = args.lap or current
    require(name, "No lap is running. Use testlap prompt LAP --message TEXT to set a reminder.")
    lap = pick(name)
    manifest = lap / "bundle/lap.json"
    require(manifest.is_file(), f"{name} is not prepared yet.")
    data = read_json(manifest)
    if args.on_login and not data.get("stay"):
        return 0
    require(data.get("stay"), f"{name} restarts automatically. Only --stay laps have a manual step.")
    if args.message is not None:
        message = args.message.strip()
        require(message and message.isprintable(), "Write the manual check on one line.")
        (lap / "manual.txt").write_text(message, encoding="utf-8")
        print(f"Manual check for {name}: {message}")
        if name != current:
            return 0
    require(name == current, f"{name} is not running. See: testlap status")
    state = RESULTS / name
    if args.on_login:
        # A login window can show the wait state, but never invites action until the alarm hands off.
        steps = selected if name in selected else {name: {}}
        if window.show(lambda: boot_plan(steps)):
            if name not in selected:
                clear_prompt(lap)
            return 0
        # A notification cannot update itself. Send it only after the same handoff.
        end = time.monotonic() + data["limit"] + 60
        while time.monotonic() < end and not manual_ready(state):
            time.sleep(1)
        # The desktop can start autostart applications before its notification server.
        if shutil.which("gdbus"):
            subprocess.run(["gdbus", "wait", "--session", "--timeout", "30", "org.freedesktop.Notifications"])
    require(manual_ready(state), "Not ready yet. The Mac may restart automatically. Check testlap status.")
    # Many desktops show only two lines. Keep the full instruction in status.
    body = itinerary.instruction(lap) + ("\nSee: testlap plan" if name in selected else "\nRestart when done. No lap queued.")
    print(f"{name} is ready for manual testing.\n{body}", flush=True)
    notify(f"Testlap: {name} is ready", body)
    if args.on_login and name not in selected:
        clear_prompt(lap)
    return 0


def notify(title, body):
    try:
        sent = subprocess.run(["notify-send", "-a", "Testlap", "-u", "critical", "-t", "0", "--",
                               title, html.escape(body, quote=False)], timeout=10)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise Refuse(f"Desktop prompt unavailable: {err}. Use testlap status.") from err
    require(sent.returncode == 0, "Could not show the desktop prompt. Use testlap status.")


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
        as_root(name, lap.name)
        clear_prompt(lap)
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
        p.add_argument("--approve", metavar="COMMIT", help="the full commit you approve, instead of being asked")
        p.add_argument("--jobs", type=int)
        p.add_argument("--fast", action="store_true",
                       help="build locally with Aurora's distribution config instead of the broader CI config")
        p.add_argument("--compiler-cache", choices=("ccache", "sccache"),
                       help="use an installed cache for local C compilation only; keeps CI downloads enabled. "
                            "Switching caches triggers a rebuild on the next local compile")
        p.add_argument("--limit", type=int, default=300, metavar="SECONDS", help="longest time the checks may take")
        p.add_argument("--stay", action="store_true", help="stay on the test kernel after checks until you restart")
    for name, action, text in (
            ("run", run, "Install a prepared lap; it starts at your next restart"),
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
    p = command("prompt", prompt, "Show the current manual check again or set one for a prepared interactive lap")
    p.add_argument("lap", nargs="?")
    p.add_argument("--message", help="what to do when this lap is ready, on one line")
    p.add_argument("--on-login", action="store_true", help=argparse.SUPPRESS)

    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        print("Run testlap as yourself. It asks for your password when it needs it.", file=sys.stderr)
        return 1
    try:
        return args.action(args)
    except Refuse as why:
        print(f"testlap: {why}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130
