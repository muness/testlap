"""The Mac's profile: found once by `testlap onboard`, without root, and used by everything after it."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from . import bundle
from .common import Refuse, read_json, require, state_dir, write_json

SCHEMA = 1
TRIAL_PATH = "m1n1/testlap.bin"
# What a normal start loads; a trial image must never take one of these names.
NORMAL_IMAGES = ("m1n1/boot.bin", "m1n1/boot-ctxr.bin", "aurora/stage2.bin")
ESP_TYPE = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
STUB = "/usr/lib/systemd/boot/efi/linuxaa64.efi.stub"
OBJCOPY = "/usr/bin/objcopy"
ZSTD = "/usr/bin/zstd"
MIB = 1 << 20
ESP_ROOM = bundle.STAGE2_MAX + 8 * MIB
BOOT_ROOM = bundle.UKI_MAX + 32 * MIB
MODULES_ROOM = 1024 * MIB

# Aura's version labels: 1.0.0b18, 1.0.0b18-g<commit>, 1.0.0b14-3-g<commit>, any of them -dirty.
AURA_VERSION = re.compile(r"(?:aura[- v]?)?v?(\d+)\.(\d+)\.(\d+)(?:b(\d+))?(?:\.\d+)?"
                          r"(?:-(?:\d+-)?g[0-9a-f]+)?(?:-dirty)?")


def _text(path):
    try:
        return path.read_bytes().decode("utf-8", "replace").rstrip("\0\n")
    except OSError:
        return ""


def _mounts(root):
    """Mount point -> (device number, file system type, whether the whole file system is mounted there)."""
    found = {}
    for line in _text(root / "proc/self/mountinfo").splitlines():
        left, _, right = line.partition(" - ")
        fields = left.split()
        point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
        found[point] = (fields[2], right.split()[0], fields[3] == "/")
    return found


def _wake_automounts(root):
    """systemd can leave /boot and the EFI partition unmounted until something looks inside."""
    for point, (_, fstype, _) in _mounts(root).items():
        if fstype == "autofs" and point in ("/boot", "/efi", "/boot/efi"):
            try:
                os.listdir(root / point[1:])
            except OSError:
                pass


def _free(path):
    try:
        room = os.statvfs(path)
    except OSError:
        return 0
    return room.f_bavail * room.f_frsize


def _partition(root, point, mount):
    """A mounted partition and its GPT type, or (None, "") when it is not a whole partition."""
    device, fstype, whole = mount
    block = root / "sys/dev/block" / device
    uevent = dict(l.split("=", 1) for l in _text(block / "uevent").splitlines() if "=" in l)
    if not whole or "PARTN" not in uevent or "PARTUUID" not in uevent:
        return None, ""
    kind = re.search(r"^E:ID_PART_ENTRY_TYPE=(\S+)$", _text(root / "run/udev/data" / f"b{device}"), re.M)
    disk = block.resolve().parent
    return {"mount": point, "partuuid": uevent["PARTUUID"].lower(), "partnum": int(uevent["PARTN"]),
            "fstype": fstype, "free": _free(root / point[1:]),
            # U-Boot calls the first namespace of Apple's own SSD "nvme 0". Nothing else can be started from.
            "internal": _text(disk / "nsid") == "1" and _text(disk / "device/transport") == "apple-nvme",
            }, kind[1].lower() if kind else ""


def mounted(root, partuuid):
    """The folder where this partition is mounted, or None."""
    _wake_automounts(root)
    for point, mount in _mounts(root).items():
        part, _ = _partition(root, point, mount)
        if part and part["partuuid"] == partuuid:
            return root / point[1:]
    return None


def _esp(root, mounts, wanted):
    """The mounted EFI partition Aura starts from; without a name for it, the only one that is mounted."""
    found = {}
    for point, mount in mounts.items():
        part, kind = _partition(root, point, mount)
        if part and kind == ESP_TYPE and part["fstype"] == "vfat" and wanted in ("", part["partuuid"]):
            found.setdefault(part["partuuid"], part)
    return next(iter(found.values())) if len(found) == 1 else None


def _boot(root, mounts):
    return _partition(root, "/boot", mounts["/boot"])[0] if "/boot" in mounts else None


def _updater_paths(root):
    """Loader files the owner chose for the distribution's own updater, where they are plain paths."""
    chosen = {}
    for name in ("update-m1n1", "update-aura"):
        for line in _text(root / "etc/default" / name).splitlines():
            found = re.fullmatch(r"\s*(?:export\s+)?(AURA|M1N1|U_BOOT|CONFIG)=([\"']?)(/[^\s\"'$`]+)\2\s*", line)
            if found:
                chosen["M1N1" if found[1] == "AURA" else found[1]] = found[3]
    return chosen


def _first_file(root, *paths):
    return next((p for p in paths if p and (root / p.lstrip("/")).is_file()), None)


def _config_lines(root, path):
    """The lines update-m1n1 would append, chosen by the same rule."""
    lines = [l.strip() for l in _text(root / path.lstrip("/")).splitlines()] if path else []
    return [l for l in lines if re.match(r"(chosen\.[^=]*|display|mitigations)=", l)]


def _takes_trials(chosen):
    """Whether Aura's first stage, the one that reads aura-try, is known to read it.

    Having started from a trial proves it too: that covers a boot chain of the owner's own."""
    if chosen("aurora,trial"):
        return True
    named = chosen("aura,stage1-version")
    version = named or chosen("aurora,aura-stage1-version") or chosen("asahi,m1n1-stage1-version")
    found = AURA_VERSION.fullmatch(version)
    # Asahi's m1n1 has higher numbers (1.6.1) and does not read aura-try.
    if not found or not (named or version.startswith(("aura", "1.0.0", "v1.0.0"))):
        return False
    return tuple(map(int, found.group(1, 2, 3))) > (1, 0, 0) or found[4] is None or int(found[4]) >= 4


def _chain_fields(pairs):
    """Reject duplicate or unexpected pins instead of silently using the last value."""
    fields = dict(pairs)
    if len(fields) != len(pairs) or fields.keys() != {
            "schema", "esp", "selector", "selector_sha256", "flag", "fallback", "fallback_sha256"}:
        raise ValueError("Invalid chainloader fields")
    return fields


def _plain_file(path):
    return os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")


def _pinned_image(base, name, digest, suffix=b""):
    """Check the suffix and full digest on the same open image, never a link."""
    path = base
    for part in name.split("/"):
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", part) or part.endswith("."):
            return False
        path /= part
        if path.is_symlink():
            return False
    with _plain_file(path) as image:
        info = os.fstat(image.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size <= len(suffix):
            return False
        if suffix:
            image.seek(-len(suffix), os.SEEK_END)
            if image.read() != suffix:
                return False
            image.seek(0)
        return hashlib.file_digest(image, "sha256").hexdigest() == digest


def _chained_reader(root, chosen, esp, trial_path):
    """The boot manager, not a board name or stage-two version, identifies the reader."""
    if not esp or not esp["internal"]:
        return False
    path = root / "etc/testlap/chainloader.json"
    owner = 0 if root == Path("/") else os.geteuid()
    try:
        folder = path.parent.lstat()
        if not stat.S_ISDIR(folder.st_mode) or folder.st_uid != owner or folder.st_mode & 0o022:
            return False
        with _plain_file(path) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022:
                return False
            pins = json.load(source, object_pairs_hook=_chain_fields)
        if not isinstance(pins, dict) or type(pins["schema"]) is not int or pins["schema"] != 1:
            return False
        if not all(isinstance(v, str) for k, v in pins.items() if k != "schema"):
            return False
        flag, selector, fallback = pins["flag"], pins["selector"], pins["fallback"]
        if (pins["esp"] != esp["partuuid"] or not re.fullmatch(r"aurora,[A-Za-z0-9][A-Za-z0-9._-]*", flag)
                or len({selector.lower(), fallback.lower(), trial_path.lower(), "aura-try"}) != 4
                or chosen(flag) != "1"):
            return False
        base = root / esp["mount"][1:]
        config = f"chosen.{flag}=1\nchainload={esp['partuuid']};{fallback}\n".encode()
        return (_pinned_image(base, selector, pins["selector_sha256"], config)
                and _pinned_image(base, fallback, pins["fallback_sha256"]))
    except (OSError, ValueError, RecursionError):
        return False


def _uboot_problem(root, path, partnum):
    if not path:
        return None
    try:
        bundle.edit_uboot((root / path.lstrip("/")).read_bytes(), "pr1-00000000", partnum)
    except Refuse as problem:
        return str(problem)
    return None


def check_trial_path(path):
    """Aura's own rule for a name in aura-try, and never the name of a normal boot image."""
    require(re.fullmatch(r"[!-~]{1,127}", path) and not set(path) & set(";\\")
            and all(part not in ("", ".", "..") for part in path.split("/")),
            f"{path!r} cannot be a trial path. Use a name such as {TRIAL_PATH}, with no spaces.")
    require(path.lower() not in NORMAL_IMAGES + ("aura-try",),
            f"{path} belongs to your normal system. Choose another trial path.")
    return path


def detect(root=Path("/"), trial_path=None, aura=None, uboot=None):
    root = Path(root)
    tree = root / "proc/device-tree"

    def chosen(name):
        return _text(tree / "chosen" / name)

    _wake_automounts(root)
    mounts = _mounts(root)
    compatible = _text(tree / "compatible").split("\0")
    owner = _updater_paths(root)
    aura = _first_file(root, *([str(aura)] if aura else
                               [owner.get("M1N1"), "/usr/lib/aurora-boot/aura.bin", "/usr/lib/asahi-boot/m1n1.bin"]))
    uboot = _first_file(root, *([str(uboot)] if uboot else
                                [owner.get("U_BOOT"), "/usr/lib/aurora-boot/u-boot-nodtb.bin",
                                 "/usr/lib/asahi-boot/u-boot-nodtb.bin"]))
    config = _first_file(root, owner.get("CONFIG"), "/etc/aura.conf", "/etc/m1n1.conf")
    esp = _esp(root, mounts, (chosen("aurora,efi-system-partition") or chosen("asahi,efi-system-partition")).lower())
    boot = _boot(root, mounts)
    return {
        "schema": SCHEMA,
        "model": _text(tree / "model"),
        "board": compatible[0] if "apple,arm-platform" in compatible else "",
        "soc": next((c for c in compatible if re.fullmatch(r"apple,t[0-9a-f]{4}", c)), ""),
        "os_firmware": chosen("aurora,os-fw-version") or chosen("asahi,os-fw-version"),
        "system_firmware": chosen("aurora,system-fw-version") or chosen("asahi,system-fw-version"),
        "boot_security": chosen("aurora,boot-security/policy") or "unknown",
        "esp": esp,
        "boot": boot,
        "loader": {
            "aura": aura, "uboot": uboot,
            "stage1_version": (chosen("aura,stage1-version") or chosen("aurora,aura-stage1-version")
                               or chosen("asahi,m1n1-stage1-version")),
            "stage2_version": chosen("aurora,aura-stage2-version") or chosen("asahi,m1n1-stage2-version"),
            "takes_trials": _takes_trials(chosen) or _chained_reader(root, chosen, esp, trial_path or TRIAL_PATH),
            "uboot_problem": _uboot_problem(root, uboot, boot["partnum"] if boot else 1),
            "config_lines": _config_lines(root, config)},
        "normal": {"release": _text(root / "proc/sys/kernel/osrelease"),
                   # A boot menu adds these for the files it loads itself.
                   "cmdline": re.sub(r"(^|\s)(BOOT_IMAGE|initrd)=\S*", "", _text(root / "proc/cmdline")).strip()},
        "tools": {"stub": _first_file(root, STUB), "objcopy": _first_file(root, OBJCOPY), "zstd": _first_file(root, ZSTD),
                  "initramfs": bundle.initramfs_tool(root)},
        "modules_free": _free(root / "usr/lib/modules"),
        "running_lap": chosen("testlap,lap") or None,
        "trial_path": check_trial_path(trial_path or TRIAL_PATH)}


def problems(profile):
    """Why this Mac cannot be used yet, in plain words; empty when it can."""
    return installation_problems(profile, None)


def installation_problems(profile, running):
    """Only the privileged queue installer can supply a verified current lap."""
    if not profile["board"] or not profile["soc"]:
        return ["This is not an Apple silicon Mac running Linux."]
    loader, esp, boot, tools = (profile[k] for k in ("loader", "esp", "boot", "tools"))
    found = []

    def check(good, reason):
        if not good:
            found.append(reason)

    check(profile["running_lap"] == running,
          "The running lap changed during installation." if running else
          f"This Mac is in the middle of a lap ({profile['running_lap']}). Restart into your normal system first.")
    if profile["boot_security"] == "unknown":
        found.append("Aura does not say whether boot security is on, so it is not safe to go on. "
                     "Update Aura and restart, then try again.")
    else:
        check(profile["boot_security"] in ("off", "audit"),
              "Boot security is on. This Mac only starts signed boot images, and a test build is not signed.")
    check(loader["aura"], "Aura's boot file was not found. Install your distribution's Aura package, "
                          "or name the file with --aura.")
    check(loader["uboot"], "The U-Boot file was not found. Install your distribution's U-Boot package, "
                           "or name the file with --uboot.")
    check(not loader["uboot_problem"], loader["uboot_problem"])
    check(loader["takes_trials"],
          f"Testlap cannot verify one-time boots on this Mac (first stage: {loader['stage1_version'] or 'version unknown'}). "
          "Use Aura 1.0.0b4 or later as the first stage, or have your boot manager check "
          "/etc/testlap/chainloader.json and the images on the EFI partition.")
    if not esp:
        found.append("The EFI partition this Mac starts from is not mounted. Mount it (usually at /boot/efi) "
                     "and try again.")
    else:
        check(esp["internal"], "The EFI partition is not on the Mac's own disk. Testlap only works with the built-in disk.")
        check(esp["free"] >= ESP_ROOM, _room("The EFI partition", esp["free"], ESP_ROOM))
    if not boot:
        found.append("/boot is not a partition of its own, so U-Boot cannot find a test kernel there.")
    else:
        check(boot["internal"], "/boot is not on the Mac's own disk. Testlap only works with the built-in disk.")
        check(boot["fstype"] in ("ext4", "vfat"),
              f"/boot uses {boot['fstype']}, which U-Boot cannot read. It has to be ext4 or FAT.")
        # On some Macs /boot is the EFI partition, which then has to hold both files.
        need = BOOT_ROOM + (ESP_ROOM if esp and esp["partuuid"] == boot["partuuid"] else 0)
        check(boot["free"] >= need, _room("/boot", boot["free"], need))
    check(profile["modules_free"] >= MODULES_ROOM, _room("The system disk", profile["modules_free"], MODULES_ROOM))
    check(tools["stub"], f"systemd's EFI stub ({STUB}) is missing. Install your distribution's systemd-boot package.")
    check(tools["objcopy"], f"{OBJCOPY} is missing. Install the binutils package.")
    check(tools["zstd"], f"{ZSTD} is missing. Install the zstd package.")
    check(tools["initramfs"], bundle.NO_INITRAMFS)
    check(profile["normal"]["cmdline"], "The normal system's kernel command line could not be read.")
    return found


def _room(place, free, need):
    return f"{place} has {free // MIB} MB free. A lap needs {need // MIB} MB there."


def _path():
    return state_dir() / "machine.json"


def load():
    require(_path().is_file(), "Testlap does not know this Mac yet. Run: testlap onboard")
    profile = read_json(_path())
    require(profile.get("schema") == SCHEMA, "This Mac's profile is from another Testlap version. Run: testlap onboard")
    return profile


def save(profile):
    write_json(_path(), profile)
