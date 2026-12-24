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
    raise Refuse("There is no lap yet. Start with: testlap pr NUMBER")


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
    print("\nThis Mac is ready. Nothing was changed outside your home folder.\nNext: testlap pr NUMBER")
    return 0


def pr(args):
    profile = machine.load()
    found = source.resolve(args.number, args.repo)
    require(found["state"] == "OPEN" or args.any_state, f"Pull request {args.number} is {found['state'].lower()}.")
    commit = found["commit"]
    lap = lap_dir(f"pr{args.number}-{commit[:8]}")
    names = checks.select(found["files"])
    print(f"#{args.number} {found['title']}\nby {found['author']}, commit {commit}")
    print("Checks:", ", ".join(names))
    if not (lap / "plan.json").is_file():
        print("\nThis is someone else's code. During the lap it has full control of this Mac. If there is no finished\n"
              "build to download, its build scripts also run here as you.")
        require(args.approve == commit or confirm("Allow exactly this commit?"), "Not approved; nothing was done.")
    require(not (lap / "bundle/lap.json").is_file(), f"{lap.name} is already prepared. Next: testlap run {lap.name}")
    write_json(lap / "plan.json", {
        "source": {"repo": args.repo, "pr": args.number, **{k: found[k] for k in ("commit", "title", "base", "files")}},
        "checks": names})
    if not (lap / "build/build.json").is_file():
        build = None if args.build_here else source.find_build(args.repo, commit)
        if build:
            source.fetch(lap, build)
        else:
            print("Building the kernel on this Mac. This takes a while.")
            source.build_local(lap, commit, source=args.source, jobs=args.jobs, repo=args.repo)
    release = read_json(lap / "build/build.json")["release"]
    require(not source.release_installed(release),
            f"A kernel called {release} is already installed. If it is from an earlier lap, remove that lap first.")
    source.pick_dtb(lap, profile["board"])
    bundle.make(lap, profile, args.limit)
    print(f"\n{lap.name} is prepared. Nothing is installed yet.\nNext: testlap run {lap.name}")
    return 0


def run(args):
    lap = pick(args.lap, ready=True)
    manifest = lap / "bundle/lap.json"
    data = read_json(manifest)
    digest = sha256(manifest)
    src = data["source"]
    print(f"{lap.name}: {src['title']}\ncommit {src['commit']}\nkernel {data['release']}\nfiles  {digest}")
    print(f"""
What will happen:
 1. You type your password and Testlap installs the test kernel next to your normal one.
 2. You restart. This Mac starts the test kernel, once.
 3. It checks itself for at most {data['limit'] // 60 + 1} minutes. The screen may go dark. Don't touch it,
    unless it asks for your disk password: type that as usual, or it gives up after about 3 minutes.
 4. It restarts into your normal system by itself.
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
        print(f"\nLogs: {lap / 'results'}\nHardware row to paste: testlap report {lap.name} --row"
              f"\nRemove the test kernel: testlap remove {lap.name}")
    return 0


def status(args):
    found = laps()
    if not found:
        print("No laps yet. Start with: testlap pr NUMBER")
    for lap in found:
        state = "prepared" if (lap / "bundle/lap.json").is_file() else "not finished preparing"
        if (RESULTS / lap.name / "results/result.json").is_file():
            state = "has a result"
        elif (RESULTS / lap.name).is_dir():
            state = "installed, no result yet"
        print(f"{lap.name:20} {state:24} {read_json(lap / 'plan.json')['source']['title']}")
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
    p = command("pr", pr, "Get a pull request's kernel ready")
    p.add_argument("number", type=int)
    p.add_argument("--repo", default=REPO)
    p.add_argument("--approve", metavar="COMMIT", help="the full commit you approve, instead of being asked")
    p.add_argument("--build-here", action="store_true", help="build it even if a finished build can be downloaded")
    p.add_argument("--source", help="a kernel checkout to take history from; it is not changed")
    p.add_argument("--jobs", type=int)
    p.add_argument("--limit", type=int, default=300, metavar="SECONDS", help="longest time the checks may take")
    p.add_argument("--any-state", action="store_true", help="also accept a merged or closed pull request")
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
