"""Is everything that works on the normal kernel still there and quiet on this one?"""
import re
import time

from . import Result
from ._tools import driver, read

NAME = "health"
TITLE = "The Mac starts and its hardware is there"
PATHS = ()
SECONDS = 40
SLOW_DEVICES = 20    # seconds that a device may take to appear
EARLIER_BOOTS = 5

KEY_A, KEY_SPACE, ABS_MT_POSITION_X = 30, 57, 0x35

# The kernel's own fixed wording for a crash, a warning, a stall or a hang.
FAULT = re.compile(r"^(WARNING|BUG|Oops|Kernel panic|INFO: task .* blocked for more than)\b|Unable to handle kernel|"
                   r"Internal error: |SError Interrupt|^rcu: .*stall|soft lockup|hard LOCKUP|blocked for more than \d+ seconds")
VARIABLE = (
    # Which processor and program met the fault is chance; what and where is the fault.
    (re.compile(r"CPU: \d+ (UID: \d+ )?PID: \d+ (Comm: \S+ )?|,? CPU#\d+: .*|^\[ *\d+\.\d+\] "), ""),
    (re.compile(r"\b([0-9a-f]{2}:){5}[0-9a-f]{2}\b", re.I), "N"),
    (re.compile(r"0x[0-9a-f]+|\b[0-9a-f]{8,}\b|\b(?=[a-f]*\d)[0-9a-f]{4,}\b", re.I), "N"),
    (re.compile(r"\d+"), "N"),
)


def available(ctx):
    return None


def baseline(ctx):
    facts = look(ctx)
    # Earlier starts of the same kernel know errors that this one has not met yet, such as those of a sleep.
    for boot in range(-1, -1 - EARLIER_BOOTS, -1):
        faults, errors, _ = kernel_log(ctx, boot, facts["release"])
        facts["faults"] += faults
        facts["errors"] += errors
    return {**facts, "faults": distinct(facts["faults"]), "errors": distinct(facts["errors"])}


def run(ctx):
    before, start = ctx.baseline, time.monotonic()
    now = look(ctx)
    while before and lost(before["devices"], now["devices"]) and time.monotonic() < start + SLOW_DEVICES:
        time.sleep(1)
        now["devices"] = devices(ctx)
    (ctx.out / "failed-units.txt").write_text("".join(u + "\n" for u in now["failed_units"]))

    known = {normal(line) for line in before["errors"] + before["faults"]} if before else set()
    new = {kind: [line for line in now[kind] if normal(line) not in known] for kind in ("faults", "errors")}
    (ctx.out / "kernel-new-errors.txt").write_text("".join(line + "\n" for line in new["faults"] + new["errors"]))
    now["new_faults"], now["new_errors"] = distinct(new["faults"])[:50], distinct(new["errors"])[:50]
    now["lost"] = lost(before["devices"], now["devices"]) if before else []
    old = {normal(u) for u in before["failed_units"]} if before else set()    # some names hold a process number
    now["new_failed_units"] = [u for u in now["failed_units"] if normal(u) not in old] if before else []
    now["errors"], now["faults"] = len(now["errors"]), len(now["faults"])    # the full lines are in the files
    return judge(ctx, before, now)


def judge(ctx, before, now):
    bad, unsure = [], []
    if now["lost"]:
        bad.append("Missing, but there on the normal kernel: " + "; ".join(now["lost"]) + ".")
    if now["new_faults"]:
        known = " that the normal kernel did not" if before and before["log_read"] else ""
        bad.append(f"The kernel reported {count(now['new_faults'], 'serious fault')} (crash, warning or hang)"
                   f"{written_by(ctx, now['new_faults'])}{known}.")
    if now["new_failed_units"]:
        bad.append(f"{count(now['new_failed_units'], 'background service')} failed that did not on the normal system: "
                   + ", ".join(now["new_failed_units"][:5]) + ".")
    if not now["log_read"]:
        unsure.append("The kernel log could not be read, so errors in it would have been missed.")
    if before is None:
        unsure.append("There are no facts from the normal kernel, so missing hardware would have gone unnoticed.")
    elif now["new_errors"] and before["log_read"]:
        unsure.append(f"The kernel logged {count(now['new_errors'], 'error')}{written_by(ctx, now['new_errors'])} that the "
                      "normal kernel did not. Someone who knows this part has to say whether they matter.")
    elif now["new_errors"]:
        unsure.append(f"The kernel logged {count(now['new_errors'], 'error')}{written_by(ctx, now['new_errors'])}. The normal "
                      "kernel's log could not be read, so they may not be new.")
    if bad or unsure:
        return Result("fail" if bad else "inconclusive", " ".join(bad + unsure), now)
    absent = [name for key, name, _ in DEVICES if not now["devices"][key]]
    return Result("pass", "All hardware found on the normal kernel is there, with no new kernel errors and no newly failed "
                          "services." + (f" On neither kernel: {', '.join(absent)}." if absent else ""), now)


def look(ctx):
    faults, errors, log_read = kernel_log(ctx)
    units = ctx.sh(["systemctl", "--failed", "--no-legend", "--plain"]).stdout.splitlines()
    return {
        "release": read(ctx.path("proc/sys/kernel/osrelease")),
        "board": read(ctx.path("proc/device-tree/compatible")).split("\0")[0],
        "devices": devices(ctx),
        "faults": faults, "errors": errors, "log_read": log_read,
        # Testlap's own units, and login sessions it ends when the lap starts, say nothing about the kernel.
        "failed_units": sorted(u.split()[0] for u in units if u.strip() and not re.match(r"testlap-|session-.*\.scope", u)),
    }


# Kernel log

def kernel_log(ctx, boot=0, release=None):
    """Fault lines, other error lines, and whether the log could be read; of an earlier boot only if it ran `release`.
    The journal still has what a busy kernel's own buffer has dropped, but an ordinary user may only be allowed to
    read one of the two."""
    sources = [(["journalctl", "-k", "-b", str(boot), "--no-pager", "-q", "-o", "cat"], ["-p", "err"])]
    if boot == 0:
        sources.append((["dmesg", "-k", "-t"], ["-l", "emerg,alert,crit,err"]))
    for everything, errors in sources:
        lines = ctx.sh(everything).stdout.splitlines()
        if release and not any(s.startswith(f"Linux version {release} ") for s in lines):
            continue
        if lines:
            faults = [s for s in lines if FAULT.search(s)]
            return faults, [s for s in ctx.sh(everything + errors).stdout.splitlines() if s.strip() and not FAULT.search(s)], True
    return [], [], False


def normal(line):
    for pattern, replacement in VARIABLE:
        line = pattern.sub(replacement, line)
    return line.strip()


def distinct(lines):
    return list({normal(line): line for line in lines}.values())


def written_by(ctx, lines):
    """Which drivers wrote the lines. Only names the kernel knows: the lines themselves can hold private things."""
    names = {re.split(r"[ :]", line)[0] for line in lines}
    known = sorted(n for n in names if n and re.fullmatch(r"[\w-]+", n) and (
        ctx.path("sys/module/" + n.replace("-", "_")).is_dir() or list(ctx.path("sys/bus").glob(f"*/drivers/{n}"))))
    return f" from {', '.join(known[:5])}" if known else ""


def count(things, name):
    return f"{len(things)} {name}{'' if len(things) == 1 else 's'}"


# Hardware. Each function lists what is there by class or driver, leaving out things that can be unplugged.

def built_in(path):
    real = path.resolve()
    if re.search(r"/usb\d+/|/virtual/|/bluetooth/hci\d+/", str(real)):
        return False
    return not any(read(p / "removable") == "removable" for p in real.parents if (p / "removable").exists())


def in_class(ctx, pattern):
    return [p for p in sorted(ctx.path("sys/class").glob(pattern)) if built_in(p)]


def gpu(ctx):
    return [driver(p / "device") for p in in_class(ctx, "drm/renderD*")]


def panel(ctx):
    return [p.name.split("-", 1)[1] for p in in_class(ctx, "drm/card*-*")
            if re.search(r"-(eDP|DSI|LVDS)-", p.name) and read(p / "status") == "connected"]


def wifi(ctx):
    return [p.name for p in in_class(ctx, "net/*") if (p / "phy80211").exists() or (p / "wireless").exists()]


def bluetooth(ctx):
    return [p.name for p in in_class(ctx, "bluetooth/hci*") if ":" not in p.name]


def sound(ctx):
    return [read(p / "id") for p in in_class(ctx, "sound/card*")]


def ssd(ctx):
    return [p.name for p in in_class(ctx, "nvme/nvme*") if read(p / "state") in ("live", "")]


def has_bit(path, bit):
    words = read(path).split()    # 64-bit words, the highest first
    return len(words) > bit // 64 and int(words[-1 - bit // 64], 16) >> bit % 64 & 1 == 1


def keyboard(ctx):
    return [read(p / "name") for p in in_class(ctx, "input/input*")
            if has_bit(p / "capabilities/key", KEY_A) and has_bit(p / "capabilities/key", KEY_SPACE)]


def trackpad(ctx):
    return [read(p / "name") for p in in_class(ctx, "input/input*")
            if has_bit(p / "properties", 0) and has_bit(p / "capabilities/abs", ABS_MT_POSITION_X)]


def usb(ctx):
    bound = list(ctx.path("sys/bus/platform/drivers").glob("dwc3*/*")) + list(ctx.path("sys/bus/pci/drivers").glob("xhci_hcd/*"))
    return sorted(p.name for p in bound if p.is_symlink() and p.name != "module" and built_in(p))


def battery(ctx):
    return [p.name for p in in_class(ctx, "power_supply/*") if read(p / "type") == "Battery" and read(p / "scope") != "Device"]


def backlight(ctx):
    return [p.name for p in in_class(ctx, "backlight/*") + in_class(ctx, "leds/*kbd_backlight")]


def processors(ctx):
    names = []
    for part in read(ctx.path("sys/devices/system/cpu/online")).split(","):
        first, _, last = part.partition("-")
        names += [f"cpu{n}" for n in range(int(first), int(last or first) + 1)] if first else []
    return names


def cpufreq(ctx):
    return [p.name for p in sorted(ctx.path("sys/devices/system/cpu/cpufreq").glob("policy*")) if read(p / "scaling_cur_freq")]


def temperatures(ctx):
    # Kinds, not single sensors: which sensors are listed changes from one kernel version to the next.
    zones = any(read(p) for p in ctx.path("sys/class/thermal").glob("thermal_zone*/temp"))
    chips = {read(p.parent / "name") for p in ctx.path("sys/class/hwmon").glob("hwmon*/temp*_input") if read(p)}
    return ["thermal zones"] * zones + ["system controller"] * any("smc" in name for name in chips)


DEVICES = (
    ("gpu", "graphics", gpu), ("panel", "built-in display", panel), ("wifi", "Wi-Fi", wifi),
    ("bluetooth", "Bluetooth", bluetooth), ("sound", "sound cards", sound), ("ssd", "SSD", ssd),
    ("keyboard", "built-in keyboard", keyboard), ("trackpad", "built-in trackpad", trackpad),
    ("usb", "USB controllers", usb), ("battery", "battery", battery), ("backlight", "backlight controls", backlight),
    ("processors", "processor cores", processors), ("cpufreq", "processor speed control", cpufreq),
    ("temperatures", "temperature sensors", temperatures),
)


def devices(ctx):
    return {key: find(ctx) for key, _, find in DEVICES}


def lost(before, now):
    """Counted, not matched by name: a driver may be renamed, and interfaces are numbered in the order they appear."""
    return [f"{name} ({len(now[key])} of {len(before[key])})" for key, name, _ in DEVICES
            if len(now[key]) < len(before.get(key, []))]
