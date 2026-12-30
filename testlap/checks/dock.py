"""Compare a docked boot and a pre-login KMS exercise, not a physical cable replug."""
from hashlib import sha256
import re

from . import Result, _kms
from ._tools import read, wait_for
from ..common import LAP_ID

NAME = "dock"
TITLE = "Two external DisplayPort monitors before login"
PATHS = None
SECONDS = 90
SETTLE = 25

DP = re.compile(r"card[0-9]+-DP-[0-9]+")
# The host switch has route zero. Ignore domains, services and the host itself.
ROUTER = re.compile(r"[0-9]+-[1-9a-f][0-9a-f]*")
DIGEST = re.compile(r"[0-9a-f]{64}")


def available(ctx):
    if ctx.sh(["dmesg", "--version"], timeout=3).returncode == 127:
        return "dmesg is not installed, so boot and exercise events cannot be distinguished."
    return None


def _edid(path):
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    if len(raw) < 128 or len(raw) % 128 or not raw.startswith(b"\x00\xff\xff\xff\xff\xff\xff\x00"):
        return ""
    return sha256(raw).hexdigest()


def snapshot(root):
    monitors, routers = {}, {}
    for dp in sorted((root / "sys/class/drm").glob("card*-DP-*")):
        if DP.fullmatch(dp.name) and read(dp / "status") == "connected":
            monitors[dp.name] = _edid(dp / "edid")
    for router in (root / "sys/bus/thunderbolt/devices").glob("*-*"):
        if ROUTER.fullmatch(router.name):
            identity = read(router / "unique_id")
            routers[router.name] = sha256(identity.encode()).hexdigest() if identity.strip("0-") else ""
    return {"monitors": monitors, "routers": routers}


def baseline(ctx):
    if read(ctx.path("proc/device-tree/chosen/testlap,lap")):
        return {}
    return snapshot(ctx.root)


def valid_baseline(snapshot):
    if not isinstance(snapshot, dict):
        return False
    monitors, routers = snapshot.get("monitors"), snapshot.get("routers")
    return (isinstance(monitors, dict) and len(monitors) == 2
            and all(DP.fullmatch(name) for name in monitors)
            and len({name.split("-", 1)[0] for name in monitors}) == 1
            and isinstance(routers, dict) and bool(routers) and all(ROUTER.fullmatch(name) for name in routers)
            and all(isinstance(v, str) and DIGEST.fullmatch(v) for v in (*monitors.values(), *routers.values())))


def _trial(ctx):
    lap = ctx.lap
    args = read(ctx.path("proc/cmdline")).split()
    if "--" in args:
        args = args[:args.index("--")]
    units = [arg for arg in args if arg.startswith("systemd.unit=")]
    running = read(ctx.path("proc/device-tree/chosen/testlap,lap"))
    release = read(ctx.path("proc/sys/kernel/osrelease"))
    return (lap and NAME in lap.get("checks", ()) and not lap.get("stay") and units == ["systemd.unit=multi-user.target"]
            and LAP_ID.fullmatch(running) and running == lap.get("id") and release and release == lap.get("release"))


def _settle(ctx):
    # Card, connector, and Thunderbolt domain numbers can change across boots. Require
    # the same identities in two consecutive samples, including any duplicated EDIDs.
    current = None

    def ready():
        nonlocal current
        previous, current = current, snapshot(ctx.root)
        return (current == previous and valid_baseline(current)
                and all(sorted(current[key].values()) == sorted(ctx.baseline[key].values())
                        for key in ("routers", "monitors")))

    matched = wait_for(ready, SETTLE, 1)
    return current, matched


# Keep the counts and timing of these messages, not arbitrary device-supplied strings.
EVENTS = {
    "tb_add": ("Thunderbolt add", r"thunderbolt \d+-[0-9a-f]+: new device found"),
    "tb_remove": ("Thunderbolt disconnect", r"thunderbolt \d+-[0-9a-f]+: device disconnected"),
    "fault_22": ("DPTX fault 22", r"DPTX(?:Port)?: (?:firmware reports )?link fault 22\b"),
    "stale_route": ("stale route replacement", r"replacing stale display route"),
    "crtc_refusal": ("CRTC refusal", r"cannot follow its CRTC"),
    "port_restart": ("port restart", r"restarting (?:the )?port\b"),
    "connect_failed": ("DPTX failure", r"dcp_dptx_connect: failed|DPTX (?:re)?connect (?:for the DP tunnel )?failed"
                                       r"|DPTX port \d+: (?:connect|display request) failed"),
    "recovered": ("display retry succeeded", r"display retry: the display is back"),
}
EVENT = re.compile("|".join(f"(?P<{key}>{pattern})" for key, (_, pattern) in EVENTS.items()), re.I)


def _kernel(ctx):
    # The kernel ring is local to this boot. Unlike a journal query, reading it at the
    # KMS boundary doesn't put messages awaiting ingestion into the wrong phase.
    done = ctx.sh(["dmesg", "--kernel", "--color=never"], timeout=5)
    if done.returncode or not done.stdout:
        ctx.log(f"dock: no kernel log from dmesg (exit {done.returncode})")
        return ""
    return done.stdout


def _events(ctx, phase, text):
    counts = dict.fromkeys(EVENTS, 0)
    for line in text.splitlines():
        if match := EVENT.search(line):
            key = match.lastgroup
            counts[key] += 1
            if counts[key] <= 10:
                stamp = re.match(r"\[\s*[0-9.]+\]", line)
                ctx.log(f"dock {phase} {stamp[0] if stamp else ''}: {match[0]}")
    return counts


def _summary(kernel):
    parts = []
    for phase, counts in kernel.items():
        events = [f"{EVENTS[key][0]}: {n}" for key, n in counts.items() if n]
        parts.append(f"{phase}: {', '.join(events) or 'no matching events'}.")
    return " ".join(parts)


def run(ctx):
    facts = {"not_covered": ["Visible pictures, the desktop's layout or a physical dock reconnect",
                             "Whether both displays actually travel through the detected Thunderbolt router"]}
    if not _trial(ctx):
        return Result("inconclusive", "Not the opted-in pre-login trial kernel. No modeset attempted.", facts)
    if not valid_baseline(ctx.baseline):
        return Result("inconclusive", "No valid normal-boot dock and monitor identities. No modeset attempted.", facts)

    facts["before"] = ctx.baseline
    boot, matched = _settle(ctx)
    facts["boot"] = boot
    text = _kernel(ctx)
    kernel = facts["kernel"] = {"boot": _events(ctx, "boot", text)} if text else {}
    if not matched or snapshot(ctx.root) != boot:
        message = (f"Found {len(boot['routers'])} external Thunderbolt router(s) and {len(boot['monitors'])} DP monitor(s); "
                   "the reference dock and monitor pair did not settle. No modeset attempted.")
        return Result("inconclusive", f"{message} {_summary(kernel) or 'No kernel log.'}", facts)

    # Apple creates the primary connectors before their secondaries. Follow
    # connector order, not sink identity: the same two sinks can trade tunnels.
    names = sorted(boot["monitors"], key=lambda name: int(name.rsplit("-", 1)[1]))
    card = ctx.path("dev/dri") / names[0].split("-", 1)[0]
    connectors = [name.split("-", 1)[1] for name in names]
    ctx.log(f"dock: matched reference dock and monitors; exercising {card.name} secondary {connectors[1]} first, "
            f"cycling {connectors[0]}")
    kms = facts["kms"] = _kms.exercise(card, connectors, ctx.log)
    after = facts["after"] = snapshot(ctx.root)
    if reference := ctx.baseline.get("reference_release"):
        facts["not_covered"].append(f"Dock identity on the daily kernel: hardware reference taken on {reference}")
    full = _kernel(ctx)
    status, summary = kms["status"], kms["summary"]
    # Ring wrap means the old prefix is gone. Never count boot messages again as
    # exercise evidence, or turn a missing log into a clean bill of health.
    if text and full.startswith(text):
        kernel["exercise"] = _events(ctx, "exercise", full[len(text):])
    incomplete = "exercise" not in kernel or "Linux version " not in text
    interrupted = any(kernel.get("exercise", {}).get(key) for key in ("port_restart", "tb_remove", "tb_add"))
    if incomplete:
        summary += " Incomplete kernel log; boot and exercise cannot both be assessed."
    if after != boot or interrupted:
        summary += " Dock, port or monitor state changed during the check."
    if status == "pass" and (incomplete or interrupted or after != boot):
        status = "inconclusive"
    return Result(status, f"{summary} {_summary(kernel)}".strip(), facts)
