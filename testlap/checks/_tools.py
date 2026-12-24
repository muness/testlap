"""Small helpers that several checks use."""
import time


def read(path):
    """The file's text without the line end, or "" if it cannot be read."""
    try:
        return path.read_text(errors="replace").strip("\0\n ")
    except OSError:
        return ""


def wait_for(condition, seconds, step=0.2):
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() >= end:
            return False
        time.sleep(step)
    return True


def driver(device):
    link = device / "driver"
    return link.resolve().name if link.exists() else ""


def wake_clock(ctx):
    """The clock that can wake the Mac again. A Mac can have a second clock that cannot."""
    return next((c.name for c in sorted(ctx.path("sys/class/rtc").glob("rtc*")) if (c / "wakealarm").exists()), None)


def deep_sleep_missing(ctx):
    """Why deep sleep is not used here, or None. The kernel makes it the default only on Macs it was tested on;
    Testlap never turns it on itself."""
    offered = read(ctx.path("sys/power/mem_sleep"))
    if "deep" not in offered:
        return "This kernel does not offer deep sleep on this Mac."
    if "[deep]" not in offered:
        return "This kernel does not use deep sleep by default on this Mac, and Testlap does not turn it on."
    return None


def sleep_once(ctx, mode, seconds):
    """Sleep and wake by the clock. `mode` is freeze (light sleep) or mem. Returns why it did not happen, or None."""
    stats = ctx.path("sys/power/suspend_stats")
    before = int(read(stats / "success"))
    done = ctx.sh(["rtcwake", "-d", wake_clock(ctx), "-m", mode, "-s", seconds], timeout=seconds + 40)
    if int(read(stats / "success")) == before + 1:
        return None
    step = read(stats / "last_failed_step").splitlines()
    return f"the kernel stopped at the step \"{step[0]}\"" if step and step[0] else f"rtcwake exit code {done.returncode}"
