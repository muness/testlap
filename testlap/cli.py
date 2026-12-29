"""The testlap command. Each command says what it did and what to do next."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys

from . import bundle, checks, machine, report, source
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
    lap = pick(args.lap, ready=True)
    manifest = lap / "bundle/lap.json"
    data = read_json(manifest)
    digest = sha256(manifest)
    src = data["source"]
    print(f"{lap.name}: {src['title']}\ncommit {src['commit']}\nkernel {data['release']}\nfiles  {digest}")
    after = ("It restarts into your normal system by itself." if not data.get("stay") else
             "Sign in and run testlap status. Wait for 'ready for manual testing' before doing any work:\n"
             "    until then the Mac may still restart automatically. Restart normally when you finish testing.")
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
    print(f"\nREADY. Restart when you like. Afterwards: testlap report {lap.name}\nChanged your mind? testlap cancel {lap.name}")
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


def status(args):
    found = laps()
    current = running_lap()
    if not found:
        print("No laps yet. Start with: testlap pr NUMBER or testlap rev REV")
    for lap in found:
        plan = read_json(lap / "plan.json")
        state = RESULTS / lap.name
        if current == lap.name:
            ready = state / "staying.json"
            if (plan.get("stay") and ready.is_file() and
                    read_json(ready)["boot_id"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip()):
                label = "ready for manual testing; restart when done"
            else:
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
