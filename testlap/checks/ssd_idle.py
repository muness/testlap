"""Does the SSD controller still switch itself off when idle after a deep sleep?

The power domain switches off and on by itself in hardware, which Linux's own bookkeeping (pm_genpd in debugfs)
does not see. So this reads the domain's state word, as the kernel's driver does. It never writes to it.
"""
import contextlib
import ctypes
import os
import re
import time

from . import Result
from ._tools import deep_sleep_missing, driver, read, sleep_once, wake_clock

NAME = "ssd_idle"
TITLE = "The SSD controller rests when idle, also after deep sleep"
PATHS = ("drivers/soc/apple/sleep*", "drivers/nvme/host/apple*")
SECONDS = 140

SETTLE, SAMPLES, PAUSE = 10, 750, 0.02    # wait 10 s, then look for 15 s
SLEEP = 10
BUSY = 10    # disk requests a second; above this the disk was in use, not idle


def available(ctx):
    if reason := deep_sleep_missing(ctx):
        return reason
    if not wake_clock(ctx):
        return "This Mac has no clock that can wake it from sleep."
    try:
        find(ctx)
    except LookupError as e:
        return str(e)
    return None


def run(ctx):
    controller, address = find(ctx)
    try:
        with state_word(ctx, address) as word:
            steps = [measure(ctx, controller, word, "before sleep")]
            for n in (1, 2):    # twice, so that one lucky reading cannot decide it
                os.sync()
                if reason := sleep_once(ctx, "mem", SLEEP):
                    return Result("inconclusive", f"The Mac did not go into deep sleep: {reason}.", {"steps": steps})
                steps.append(measure(ctx, controller, word, f"after deep sleep {n}"))
    except (PermissionError, FileNotFoundError):
        return Result("inconclusive", "The kernel does not allow reading the SSD controller's power state.")
    return judge(steps)


def judge(steps):
    facts = {"steps": steps, "not_covered": ["the SSD under load"]}
    first, *after = [s["on_percent"] for s in steps]
    numbers = f"It was on {first}% of the time before deep sleep, then {after[0]}% and {after[1]}% after two deep sleeps."
    if any(s["requests_per_second"] > BUSY for s in steps):
        return Result("inconclusive", f"Something was using the disk, so this does not show how it idles. {numbers}", facts)
    if first > 50:
        return Result("inconclusive", f"The SSD controller hardly rested even before sleep, so there is nothing to compare. {numbers}", facts)
    if max(after) > first + 30:
        return Result("fail", f"After deep sleep the SSD controller no longer rests. {numbers}", facts)
    return Result("pass", f"The SSD controller still rests after deep sleep. {numbers}", facts)


def find(ctx):
    """The SSD controller and where its power domain's state word is, by following the device tree's links."""
    controller = next((c for c in sorted(ctx.path("sys/class/nvme").glob("nvme*")) if driver(c / "device") == "nvme-apple"), None)
    if not controller:
        raise LookupError("Linux found no Apple SSD controller.")
    node = controller / "device/of_node"
    names = read(node / "power-domain-names").split("\0")
    domains = (node / "power-domains").read_bytes() if (node / "power-domains").exists() else b""
    unknown = "This Mac describes its SSD's power in a way this check does not know."
    if "ans" not in names or len(domains) != 4 * len(names):
        raise LookupError(unknown)
    at = 4 * names.index("ans")
    for device in ctx.path("sys/bus/platform/drivers/apple-pmgr-pwrstate").glob("*:*"):
        phandle = device / "of_node/phandle"    # only domains that something refers to have one
        if phandle.exists() and phandle.read_bytes() == domains[at:at + 4]:
            # The kernel names the parent after its physical address; the domain's "reg" is the offset in it.
            base = re.match(r"([0-9a-f]+)\.", device.name)
            if base:
                return controller, int(base[1], 16) + int.from_bytes((device / "of_node/reg").read_bytes()[:4], "big")
    raise LookupError(unknown)


def measure(ctx, controller, word, step):
    os.sync()
    time.sleep(SETTLE)
    before, start, on = requests(controller), time.monotonic(), 0
    for _ in range(SAMPLES):
        on += word() >> 4 & 0xf == 0xf    # bits 4-7: the state it is in now; 0xf is on
        time.sleep(PAUSE)
    seconds = time.monotonic() - start
    found = {"step": step, "on_percent": round(100 * on / SAMPLES, 1),
             "requests_per_second": round((requests(controller) - before) / seconds, 1)}
    ctx.log(f"ssd_idle: {found}")
    return found


def requests(controller):
    """Reads and writes so far, over all of the controller's disks."""
    stats = [read(p).split() for p in controller.glob("nvme*n*/stat")]
    return sum(int(s[0]) + int(s[4]) for s in stats)


@contextlib.contextmanager
def state_word(ctx, address):
    """A function that reads the register with one 32-bit load, which device memory needs."""
    page, libc = os.sysconf("SC_PAGE_SIZE"), ctypes.CDLL(None, use_errno=True)
    libc.mmap.restype = ctypes.c_void_p
    libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_long]
    libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    fd = os.open(ctx.path("dev/mem"), os.O_RDONLY | os.O_SYNC)
    try:
        at = libc.mmap(None, page, 1, 1, fd, address // page * page)    # PROT_READ, MAP_SHARED
        if at == ctypes.c_void_p(-1).value:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        try:
            word = ctypes.c_uint32.from_address(at + address % page)
            yield lambda: word.value
        finally:
            libc.munmap(at, page)
    finally:
        os.close(fd)
