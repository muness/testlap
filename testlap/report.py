"""A lap's result as text for the terminal, and as a hardware row for the pull request.

Aurora's readiness bot counts a line as a hardware row when one sentence in it names the Mac, the commit and a good
result. So only a clear pass may be worded like that, and "failed" or "no clear result" must stand on that same line.
"""
import os
import pwd
import re
import socket

from .checks import modules

WORDS = {"pass": "PASSED", "fail": "FAILED", "inconclusive": "NO CLEAR RESULT"}
ENDINGS = {
    "limit": "The time limit ended the lap before all checks were done.",
    "reset": "The Mac restarted by itself before the checks were done.",
    "error": "Testlap itself stopped before the checks were done.",
}
STATUS = {"pass": "passed", "fail": "FAILED", "inconclusive": "no clear result", "skip": "not run"}


def verdict(result, lap):
    """("pass", "fail" or "inconclusive", the reason in one sentence). Anything unexpected is never a pass."""
    checks = {c["name"]: c for c in result.get("checks", [])}
    states = {name: checks.get(name, {}).get("status") for name in lap["checks"]}
    own = own_checks(lap)
    if not result.get("reached_linux"):
        return "inconclusive", "The test kernel did not get as far as Linux. Your Mac started its normal system instead."
    if result.get("identity") != "ok" or result.get("commit") != lap["source"]["commit"] or result.get("release") != lap["release"]:
        return "inconclusive", "The Mac was not running exactly the build you approved, so the results say nothing about it."
    if failed := [title(checks, n) for n in states if states[n] == "fail"]:
        return "fail", f"What went wrong: {'; '.join(failed)}."
    if result.get("ended_by") != "checks":
        return "inconclusive", ENDINGS.get(result.get("ended_by"), "The lap ended before all checks were done.")
    if unclear := [title(checks, n) for n in states if states[n] not in ("pass", "skip")]:
        return "inconclusive", f"No clear answer from: {'; '.join(unclear)}."
    if states.get("dock") == "skip":
        return "inconclusive", "The requested pre-login dock exercise did not run."
    if any(states[n] != "pass" for n in states if n not in own) or not states:
        return "inconclusive", "The general check of the Mac could not run."
    if own and all(states[n] == "skip" for n in own):
        return "inconclusive", "The Mac is fine with this kernel, but the check for what the change does could not run."
    if not own:
        return "pass", "General check only: Testlap has no check for what this change does."
    if "dock" in states:
        return "pass", "Both external outputs passed the pre-login scanout check, not a physical reconnect test."
    return "pass", "The Mac works with this kernel, and the check for this change passed."


def own_checks(lap):
    """The checks chosen for what this pull request changes, not the general ones that always run."""
    general = {n for n, m in modules().items() if m.PATHS == ()}
    return [n for n in lap["checks"] if n not in general]


def title(checks, name):
    return checks[name]["title"] if name in checks else name


def not_tested(result, lap):
    """What a reader could wrongly take as covered."""
    if not result.get("reached_linux"):
        return ["Everything: the test kernel did not run any check."]
    checks = {c["name"]: c for c in result.get("checks", [])}
    missing = []
    for name in lap["checks"]:
        check = checks.get(name)
        if not check:
            missing.append(f"{name}: there is no result.")
        elif check["status"] == "skip":
            missing.append(f"{check['title']}: {check['summary']}")
        else:
            missing += [f"{check['title']}: {thing}." for thing in check.get("facts", {}).get("not_covered", [])]
    if not own_checks(lap):
        missing.append("What the change itself does.")
    if lap.get("stay"):
        missing.append("Manual observations after the automatic checks. Record those separately.")
    return missing + ["A second boot, daily use, or power use."]


_FAST_NOTE = "Built locally with Aurora's distribution configuration, not the broader CI configuration."


def text(result, lap):
    status, reason = verdict(result, lap)
    source = lap["source"]
    what = f"#{source['pr']}" if source.get("pr") else "commit"
    lines = [f"{WORDS[status]}: {what} at {source['commit'][:12]}. {reason}", ""]
    if source.get("fast"):
        lines += [_FAST_NOTE, ""]
    lines += [f"  {STATUS.get(c['status'], 'no clear result')}: {c['title']}. {c['summary']}" for c in result.get("checks", [])]
    lines += ["", "Not tested:"] + [f"  - {thing}" for thing in not_tested(result, lap)]
    if status != "pass" and result.get("reached_linux"):
        lines += ["", "New kernel errors, if any, are in kernel-new-errors.txt. Read it before you share it: it can hold private names."]
    return "\n".join(lines)


def row(result, lap):
    """The Markdown comment. Free text goes through public(); everything else is chosen field by field."""
    status, reason = verdict(result, lap)
    source, machine = lap["source"], lap["machine"]
    word = {"pass": "**passed**" if own_checks(lap) else "**passed, general check only**", "fail": "**failed**",
            "inconclusive": "**no clear result**, please don't count this one"}[status]
    lines = [f"**Hardware row:** {mac(machine)} at `{source['commit'][:12]}`: {word}.", "", public(reason), ""]
    if source.get("fast"):
        lines += [_FAST_NOTE, ""]
    if result.get("checks"):
        lines += ["| Check | Result | Details |", "|---|---|---|"]
        lines += [f"| {cell(c['title'])} | {STATUS.get(c['status'], 'no clear result')} | {cell(c['summary'])} |"
                  for c in result["checks"]] + [""]
    lines += ["**Not tested:**", ""] + [f"- {public(thing)}" for thing in not_tested(result, lap)]
    built = "by the project's CI" if source.get("origin") == "ci" else "on the tester's Mac"
    if source.get("run_url"):
        built += f" ([run]({source['run_url']}))"
    lines += ["", "<details><summary>Setup</summary>", "",
              f"- Kernel `{public(lap['release'])}`, built {built} from exactly this commit, with nothing added.",
              f"- Compared with the Mac's normal kernel, `{public(machine['normal']['release'])}`.",
              f"- Firmware {machine.get('os_firmware') or 'unknown'}, "
              f"system firmware {machine.get('system_firmware') or 'unknown'}, "
              f"Aura {machine.get('loader', {}).get('stage2_version') or 'unknown'}."]
    if options := switches(machine["normal"]["cmdline"]):
        lines.append(f"- Kernel settings: `{' '.join(options)}`.")
    mode = "interactive lap requested; automatic checks only" if lap.get("stay") else "with nobody at the Mac"
    lines += [f"- One boot with Testlap, {mode}.", "", "</details>"]
    return "\n".join(lines)


def mac(machine):
    """J414c (T6021, MacBook Pro (…)), from the device tree's names."""
    board, soc = (machine[k].split(",")[-1] for k in ("board", "soc"))
    return f"{board[:1].upper()}{board[1:]} ({soc.upper()}, {machine['model'].removeprefix('Apple ')})"


def switches(cmdline):
    """Only settings that are a number, on or off: the others can name disks, addresses or hosts."""
    return [w for w in cmdline.split() if re.fullmatch(r"[\w-]+(\.[\w-]+)?=(\d{1,6}|on|off|yes|no|[YNyn])", w)
            and not w.startswith(("rd.", "systemd.", "vt.", "loglevel="))]


def cell(words):
    return re.sub(r"\s+", " ", public(words)).replace("|", "\\|")


PRIVATE = re.compile(
    r"\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b"                  # network and Bluetooth addresses
    r"|\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b"       # partition and file system IDs
    r"|\b(?:\d{1,3}\.){3}\d{1,3}\b"
    r"|(?<![\w:])(?=[0-9a-f]*:[0-9a-f]*:)[0-9a-f:]{6,}"       # IPv6
    r"|/home/[^\s/]+"
    r"|(?-i:\b(?=[A-Z]*\d)(?=\d*[A-Z])[A-Z0-9]{10,17}\b)",    # serial numbers
    re.I)


def public(words):
    """Checks should not put private things in a summary. This is the net under them."""
    words = PRIVATE.sub("[removed]", words)
    for name in private_names():
        words = re.sub(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", "[removed]", words)
    return words


def private_names():
    host = socket.gethostname()
    user = pwd.getpwuid(os.getuid()).pw_name
    return sorted({n for n in (host, host.split(".")[0], user) if len(n) > 2 and n not in ("localhost", "root")}, key=len, reverse=True)
