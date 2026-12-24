"""Does the Bluetooth chip sleep when it is switched off and in light sleep, and does it work again afterwards?

Which of the two a kernel does depends on the kernel and the chip, so staying awake is reported, and is a failure
only where this kernel says it puts the chip to sleep. Bluetooth that stops working is always a failure.
"""
import contextlib
import re
import time

from . import Result
from ._tools import deep_sleep_missing, driver, read, sleep_once, wait_for, wake_clock

NAME = "bluetooth_sleep"
TITLE = "Bluetooth sleeps when switched off, and works again"
PATHS = ("drivers/bluetooth/hci_bcm4377*",)
SECONDS = 200

ROUNDS = 10
IDLE = 30     # switched on but unused before a sleep, so that the chip's own power saving has started
SLEEP = 10
CHIPS = {"0x5fa0": "BCM4377", "0x5f69": "BCM4378", "0x5f71": "BCM4387", "0x5f72": "BCM4388"}
ERROR = re.compile(r"(hci_bcm4377|Bluetooth: hci\d).*(timeout|timed out|fail|error|reset recovery|rebinding the driver)", re.I)


def adapter(ctx):
    """The PCI device of the Mac's own Bluetooth."""
    return next((a / "device" for a in adapters(ctx) if driver(a / "device") == "hci_bcm4377"), None)


def adapters(ctx):
    return [a for a in sorted(ctx.path("sys/class/bluetooth").glob("hci*")) if ":" not in a.name]


def available(ctx):
    wait_for(lambda: adapter(ctx), 10)
    if not adapter(ctx):
        return "Linux found no built-in Bluetooth that uses the changed driver (hci_bcm4377)."
    if len(adapters(ctx)) > 1:
        return "A second Bluetooth adapter is plugged in, so the test could use the wrong one. Unplug it and try again."
    if ctx.sh(["bluetoothctl", "--version"]).returncode == 127:
        return "bluetoothctl is not installed."
    return None


def baseline(ctx):
    device = adapter(ctx)
    return {"sleeps_when_off": sleeps_when_off(device)} if device else {}


def run(ctx):
    device = adapter(ctx).resolve()
    facts = {"chip": CHIPS.get(read(device / "device"), "unknown"), "revision": read(device / "revision"), "sleeps": []}
    if not wait_for(lambda: powered(ctx) is not None, 20, 0.5):
        return Result("inconclusive", "The Bluetooth service did not answer, so Bluetooth could not be tested.", facts)
    with radio_restored(ctx), sleep_state_logged(ctx):
        facts["on"] = switch(ctx, "on")
        facts["heard_before"] = scan(ctx)
        switch_off_and_on(ctx, device, facts)
        if "stuck_in_round" not in facts:
            sleeps(ctx, device, facts)
            facts["heard_after"] = scan(ctx) or scan(ctx)
    return judge(ctx, facts)


def switch_off_and_on(ctx, device, facts):
    mark = marked(ctx, "switching off and on")
    facts["rounds"] = facts["asleep_when_off"] = 0
    for n in range(1, ROUNDS + 1):
        off = switch(ctx, "off")
        if off:
            # The driver waits 2 s before it lets the chip sleep. After one miss, more waiting shows nothing new.
            seconds = 5 if facts["asleep_when_off"] == n - 1 else 0
            facts["asleep_when_off"] += wait_for(lambda: read(device / "power_state") == "D3hot", seconds)
        if not (off and switch(ctx, "on")):
            facts["stuck_in_round"] = n
            break
        facts["rounds"] = n
    facts["kernel_says_it_sleeps_when_off"] = sleeps_when_off(device) or facts["asleep_when_off"] > 0
    facts["errors_switching"] = len(errors_since(ctx, mark))
    ctx.log(f"bluetooth_sleep: {facts['rounds']} rounds, asleep in {facts['asleep_when_off']}")


def sleeps(ctx, device, facts):
    kinds = []
    if not wake_clock(ctx):
        facts["no_sleep"] = "this Mac has no clock that can wake it"
        return
    if "freeze" in read(ctx.path("sys/power/state")).split():
        kinds.append(("light", "freeze"))
    if not deep_sleep_missing(ctx):
        kinds.append(("deep", "mem"))    # last, as the sleep most likely to end the lap
    for kind, mode in kinds:
        for state in ("on", "off"):
            ready = switch(ctx, state)
            time.sleep(IDLE if (kind, state) == ("light", "on") else 3)
            mark = marked(ctx, f"{kind} sleep with Bluetooth {state}")
            reason = sleep_once(ctx, mode, SLEEP)
            blamed = read(ctx.path("sys/power/suspend_stats/last_failed_dev")).splitlines()[:1] == [device.name]
            works = wait_for(lambda: powered(ctx) == (state == "on"), 10, 0.5) and switch(ctx, "on")
            lines = ctx.sh(["dmesg"]).stdout.rsplit(mark, 1)[-1].splitlines()
            found = [m[1] for s in lines if device.name in s and (m := re.search(r"PCI PM: (?:Sleep|Suspend) power state: (\S+)", s))]
            facts["sleeps"].append({
                "kind": kind, "bluetooth": state, "ready": ready, "slept": reason is None, "reason": reason,
                "bluetooth_refused": bool(reason and blamed), "chip_state": found[-1] if found else None,
                "works": works, "errors": len([s for s in lines if ERROR.search(s)])})
            ctx.log(f"bluetooth_sleep: {facts['sleeps'][-1]}")


def judge(ctx, facts):
    bad, unsure, good = [], [], []
    rounds, asleep = facts["rounds"], facts["asleep_when_off"]
    offered = facts["kernel_says_it_sleeps_when_off"]
    if not facts["on"]:
        bad.append("Bluetooth could not be switched on.")
    if "stuck_in_round" in facts:
        bad.append(f"Switching Bluetooth off and on stopped working in round {facts['stuck_in_round']} of {ROUNDS}.")
    elif offered and asleep < rounds:
        bad.append(f"The chip went to sleep in only {asleep} of {rounds} rounds with Bluetooth switched off.")
    elif offered:
        good.append(f"Switched off and on {rounds} times; the chip slept each time it was off.")
    elif (ctx.baseline or {}).get("sleeps_when_off"):
        bad.append("With Bluetooth switched off the chip stays awake. On the normal kernel it sleeps.")
    else:
        good.append(f"Switched off and on {rounds} times. This kernel does not let the chip sleep while it is switched off.")
    if facts["errors_switching"]:
        bad.append(f"The driver logged errors while switching ({facts['errors_switching']} lines).")

    for s in facts["sleeps"]:
        name = f"{s['kind']} sleep with Bluetooth {s['bluetooth']}"
        if s["bluetooth_refused"]:
            bad.append(f"Bluetooth stopped the Mac from going into {name}.")
        elif not s["slept"]:
            unsure.append(f"The Mac did not go into {name}: {s['reason']}.")
        elif not (s["ready"] and s["works"]) or s["errors"]:
            bad.append(f"Bluetooth had trouble around {name} ({s['errors']} error lines).")
        elif s["kind"] == "deep":
            good.append(f"Works after {name}.")
        elif s["chip_state"]:
            good.append(f"In {name} the chip {'slept' if s['chip_state'] == 'D3hot' else 'stayed awake'} ({s['chip_state']}).")
        else:
            unsure.append(f"The kernel did not say whether the chip slept in {name}.")
    if "heard_after" in facts:
        if facts["heard_after"]:
            good.append(f"A scan afterwards heard {facts['heard_after']} devices.")
        elif facts["heard_before"]:
            bad.append(f"A scan heard {facts['heard_before']} devices at first and none after the sleeps.")
        else:
            unsure.append("No Bluetooth devices were in range, so a scan could not show that the radio works.")
    if not (bad or unsure or offered or any(s["chip_state"] == "D3hot" for s in facts["sleeps"])):
        unsure.append("Bluetooth works, but the chip was never seen asleep, so a change that should make it sleep has not shown an effect.")

    done = {s["kind"] for s in facts["sleeps"] if s["slept"]}
    facts["not_covered"] = (
        ["a connected Bluetooth device, or one waking the Mac"]
        + [f"Bluetooth across {kind} sleep" for kind in ("light", "deep") if kind not in done]
        + ["whether this saves power"])
    status = "fail" if bad else "inconclusive" if unsure else "pass"
    chip = facts["chip"] if facts["chip"] != "unknown" else "Unknown chip"
    return Result(status, " ".join([f"{chip} revision {facts['revision']}."] + bad + unsure + good), facts)


def sleeps_when_off(device):
    """Whether the driver has set up a delay after which the idle chip may sleep. Otherwise the file gives an error."""
    return read(device / "power/control") == "auto" and read(device / "power/autosuspend_delay_ms") != ""


# The radio

def powered(ctx):
    found = re.search(r"Powered: (yes|no)", ctx.sh(["bluetoothctl", "show"], timeout=10).stdout)
    return found and found[1] == "yes"


def switch(ctx, state):
    ctx.sh(["bluetoothctl", "power", state])
    return wait_for(lambda: powered(ctx) == (state == "on"), 5, 0.3)


def scan(ctx):
    """How many devices are heard now. `bluetoothctl devices` would also count ones remembered from before."""
    out = ctx.sh(["bluetoothctl", "--timeout", "8", "scan", "on"], timeout=15).stdout
    return len(set(re.findall(r"Device ((?:[0-9A-F]{2}:){5}[0-9A-F]{2}) (?:RSSI|ManufacturerData)", out)))


@contextlib.contextmanager
def radio_restored(ctx):
    """Lift a software block while testing, and leave the block and the switch as they were."""
    was_on = powered(ctx)
    blocks = [p for a in adapters(ctx) for p in a.glob("rfkill*/soft") if read(p) == "1"]
    try:
        for block in blocks:
            block.write_text("0")
        yield
    finally:
        switch(ctx, "on" if was_on else "off")
        for block in blocks:
            block.write_text("1")


# The kernel log

@contextlib.contextmanager
def sleep_state_logged(ctx):
    """Have the kernel log the state each PCI device is put in for a sleep. Not every kernel can."""
    control = ctx.path("proc/dynamic_debug/control")
    if not control.exists():
        yield
        return
    query = 'file drivers/pci/pci-driver.c format "power state" '
    control.write_text(query + "+p")
    try:
        yield
    finally:
        control.write_text(query + "-p")


def marked(ctx, text):
    mark = f"testlap: {text} ({time.monotonic():.3f})"
    ctx.path("dev/kmsg").write_text(mark + "\n")
    return mark


def errors_since(ctx, mark):
    # If the mark is gone, newer lines have pushed it out of the buffer, and all that is left is newer.
    return [s for s in ctx.sh(["dmesg"]).stdout.rsplit(mark, 1)[-1].splitlines() if ERROR.search(s)]
