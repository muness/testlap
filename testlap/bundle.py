"""Everything the root part will install for one lap, and the boot image formats it needs.

make() and compose_stage2() run as the user. initramfs() and assemble_uki() run as root, from `testlap-root install`,
because they need the build's modules in place."""
import gzip
import os
from pathlib import Path
import re
import shutil
import struct

from .common import LAP_ID, read_json, require, run, sha256, write_json

RELEASE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._+~-]{0,63}")
HERE = Path(__file__).resolve().parent
ROOT_PARTS = HERE.parent / "root"
MIB = 1 << 20
# Macs from M4 on load the boot image into a 16 MiB slot. Every other Mac has far more room than it needs.
STAGE2_MAX = 16 * MIB
# What U-Boot sets aside at kernel_addr_r.
UKI_MAX = 128 * MIB
# Seconds a start may take until the alarm is running.
STARTUP_MAX = 180

# The built-in U-Boot environment starts with one of these.
STOCK_BOOTCMDS = (b"bootcmd=bootflow scan -b", b"bootcmd=run aurora_boot")
# A stock line that uses the commands and run-time addresses a lap needs. A U-Boot with it has them all.
STOCK_LOAD = (b"load nvme ${fw_dev_part} ${kernel_addr_r} EFI/BOOT/BOOTAA64.EFI && "
              b"bootefi ${kernel_addr_r} ${fdtcontroladdr}")
# Given up for room, in this order. They describe the board, or serve MTD and the disk scan a lap does not use.
SPARE = (b"arch", b"cpu", b"board", b"board_name", b"vendor", b"soc", b"mtdids", b"mtdparts", b"boot_targets")


def edit_uboot(uboot, lap_id, partnum):
    """U-Boot with bootcmd changed to start this lap from the boot partition, and every other byte in its place."""
    unknown = "This U-Boot is not one Testlap knows how to use for a single start: "
    require(LAP_ID.fullmatch(lap_id), f"not a lap name: {lap_id}")
    require(1 <= partnum <= 128, f"not a partition number: {partnum}")
    require(uboot[0x38:0x3c] == b"ARM\x64", unknown + "it is not a plain arm64 image.")
    start = uboot.find(b"bootcmd=")
    require(uboot.count(b"bootcmd=") == 1 and any(uboot.startswith(b + b"\0", start) for b in STOCK_BOOTCMDS),
            unknown + "its start command is not the usual one.")
    require(STOCK_LOAD in uboot, unknown + "it lacks the usual commands.")
    end = uboot.index(b"\0\0", start)
    stock = uboot[start:end].split(b"\0")
    entries = {entry.partition(b"=")[0]: entry for entry in stock}
    require(len(entries) == len(stock) and all(re.fullmatch(rb"\w+=.*", e) for e in stock),
            unknown + "its settings are laid out differently.")
    # U-Boot reads partition numbers as hexadecimal.
    entries[b"bootcmd"] = (f"bootcmd=load nvme 0:{partnum:x} ${{kernel_addr_r}} /testlap-{lap_id}.efi && "
                           "bootefi ${kernel_addr_r} ${fdtcontroladdr}; reset").encode()
    for name in SPARE:
        if len(b"\0".join(entries.values())) <= end - start:
            break
        entries.pop(name, None)
    settings = b"\0".join(entries.values())
    require(len(settings) <= end - start, unknown + "there is no room for the lap's start command.")
    # U-Boot stops reading at the first empty entry, so zeros can fill the rest.
    return uboot[:start] + settings.ljust(end - start, b"\0") + uboot[end:]


def compose_stage2(aura, dtb, uboot, config_lines, lap_id, partnum):
    """The trial boot image, in the order update-m1n1 writes it: Aura, device tree, gzipped U-Boot, settings."""
    require(aura.count(b"##aura_ver##") == 1 and aura.endswith(b"STACKBOT"),
            "The Aura file is not a plain Aura boot image.")
    require(dtb[:4] == b"\xd0\x0d\xfe\xed" and struct.unpack_from(">I", dtb, 4)[0] == len(dtb),
            "The build's device tree is damaged.")
    lines = [*config_lines, f"chosen.testlap,lap={lap_id}"]
    require(all(l.isprintable() and l.isascii() for l in lines), "Aura's settings file has characters Aura cannot read.")
    image = b"".join((aura, dtb, gzip.compress(edit_uboot(uboot, lap_id, partnum), mtime=0),
                      "".join(l + "\n" for l in lines).encode()))
    require(len(image) <= STAGE2_MAX, f"The trial boot image is {len(image) // MIB} MB. At most 16 MB can be started.")
    return image


def dock_cmdline(cmdline):
    """Limit only this trial to the console. Never override a user-selected boot target."""
    args = cmdline.split()
    require("--" not in args and not any(word.startswith("systemd.unit=") for word in args),
            "Cannot select a pre-login target: the normal kernel already specifies a target or init arguments.")
    return cmdline + " systemd.unit=multi-user.target"


def make(lap_dir, machine, limit):
    """Write bundle/ and its lap.json from build/ and plan.json; return the manifest digest."""
    lap_dir = Path(lap_dir)
    lap_id, build = lap_dir.name, lap_dir / "build"
    require(LAP_ID.fullmatch(lap_id), f"not a lap name: {lap_id}")
    require(60 <= limit <= 3600, "The time limit has to be between 60 and 3600 seconds.")
    plan, built = read_json(lap_dir / "plan.json"), read_json(build / "build.json")
    source, release = plan["source"], built["release"]
    # CI can also build a commit merged with its base; that is not the code that was approved.
    require(built["commit"] == source["commit"] == built.get("built_commit", source["commit"]),
            "The build is not of the commit you chose. Delete it and build again.")
    require(lap_id.endswith("-" + source["commit"][:8]), f"{lap_id} is not a lap of commit {source['commit'][:12]}.")
    # update-m1n1 takes the newest *-ARCH release's device trees for the normal boot image.
    require(RELEASE.fullmatch(release) and not release.endswith("-ARCH"),
            f"The build has a kernel release that Testlap cannot install next to your own: {release!r}")

    image = (build / "Image").read_bytes()
    require(image[:2] == b"MZ" and image[0x38:0x3c] == b"ARM\x64", "The build's kernel is not a plain arm64 EFI Image.")
    require(b"Linux version " + release.encode() + b" " in image, f"The build's kernel does not call itself {release}.")
    dtb = (build / "board.dtb").read_bytes()
    require(f"{machine['board']}\0{machine['soc']}\0".encode() in dtb,
            f"The build's device tree is not for this Mac ({machine['board']}).")
    loader = machine["loader"]
    stage2 = compose_stage2(Path(loader["aura"]).read_bytes(), dtb, Path(loader["uboot"]).read_bytes(),
                            loader["config_lines"], lap_id, machine["boot"]["partnum"])

    new = lap_dir / "bundle.new"
    shutil.rmtree(new, ignore_errors=True)
    new.mkdir()
    (new / "stage2.bin").write_bytes(stage2)
    # Aura starts a watchdog for a trial, and Linux keeps it quiet for the open_timeout. A start that gets stuck, even
    # one that waits for its disk for ever, is reset then; otherwise testlap-boot's alarm takes the watchdog over.
    cmdline = machine["normal"]["cmdline"]
    if "dock" in plan["checks"]:
        require(not plan.get("stay"), "A dock exercise needs an automatic pre-login boot.")
        cmdline = dock_cmdline(cmdline)
    (new / "cmdline").write_text(f"{cmdline} panic=10 watchdog.open_timeout={STARTUP_MAX}\n")
    for name in ("Image", "modules.tar.zst"):
        os.link(build / name, new / name)  # large, and the manifest catches any later change
    parts = {name: ROOT_PARTS / name for name in ("testlap-boot", "testlap-root")}
    parts |= {f"units/{p.name}": p for p in ROOT_PARTS.glob("*.service")}
    parts |= {f"testlap/{p.relative_to(HERE)}": p for p in HERE.rglob("*.py")}
    require(all(p.is_file() for p in parts.values()) and any(n.startswith("units/") for n in parts),
            "Testlap's own files are incomplete. Install Testlap again.")
    for name, path in parts.items():
        (new / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, new / name)
    files = {str(p.relative_to(new)): sha256(p) for p in sorted(new.rglob("*")) if p.is_file()}
    write_json(new / "lap.json", {
        "schema": 1, "id": lap_id, "limit": limit, "stay": plan.get("stay", False),
        "source": {**source, "origin": built["origin"], "run_url": built.get("run_url"),
                   "fast": built.get("fast", False)},
        "machine": machine, "release": release, "checks": plan["checks"], "files": files})
    shutil.rmtree(lap_dir / "bundle", ignore_errors=True)
    new.rename(lap_dir / "bundle")
    return sha256(lap_dir / "bundle/lap.json")


# --- Run as root by `testlap-root install`, with the build's modules in /usr/lib/modules/<release> ---

def _mkinitcpio(program, release, out):
    # Not the name on PATH, which can be a wrapper that asks questions, and not -c, which makes mkinitcpio skip
    # /etc/mkinitcpio.conf.d, where a distribution keeps the hooks that find and unlock the disk.
    # --nopost keeps other packages' hooks away from the normal boot files.
    run(program, "-k", release, "-g", out, "--nopost",
        env={"PATH": "/usr/bin", "LC_ALL": "C.UTF-8", "MKINITCPIO_CONF": "/etc/mkinitcpio.conf"})


# Another distribution's tool: its program, and a function(program, release, out) that writes the initramfs.
INITRAMFS = {"mkinitcpio": ("usr/bin/mkinitcpio", _mkinitcpio)}
NO_INITRAMFS = ("Testlap cannot make an initramfs on this distribution yet. It knows how to use: "
                + ", ".join(INITRAMFS) + ".")


def initramfs_tool(root=Path("/")):
    return next((name for name, (program, _) in INITRAMFS.items() if (root / program).is_file()), None)


def initramfs(release, out, root=Path("/")):
    tool = initramfs_tool(root)
    require(tool, NO_INITRAMFS)
    program, make_image = INITRAMFS[tool]
    make_image(root / program, release, out)


def pe_sections(data):
    """(first free address, alignment, {name: contents}) of a 64-bit EFI program."""
    pe = struct.unpack_from("<I", data, 0x3c)[0]
    require(data[:2] == b"MZ" and data[pe:pe + 4] == b"PE\0\0" and data[pe + 24:pe + 26] == b"\x0b\x02",
            "not a 64-bit EFI program")
    count, optional = struct.unpack_from("<H", data, pe + 6)[0], struct.unpack_from("<H", data, pe + 20)[0]
    base, align = struct.unpack_from("<QI", data, pe + 48)
    end, found = 0, {}
    for at in range(pe + 24 + optional, pe + 24 + optional + 40 * count, 40):
        name, size, address, stored, offset = struct.unpack_from("<8sIIII", data, at)
        end = max(end, address + max(size, stored))
        found[name.rstrip(b"\0").decode()] = data[offset:offset + min(size, stored)]
    return base + -(-end // align) * align, align, found


def assemble_uki(stub, parts, out, objcopy="/usr/bin/objcopy"):
    """systemd's stub plus parts {section name: file}, one after the other above the stub's own sections."""
    address, align, _ = pe_sections(Path(stub).read_bytes())
    argv = [objcopy, "-p"]
    for name, path in parts.items():
        argv += ["--add-section", f"{name}={path}", "--change-section-vma", f"{name}={address:#x}"]
        address += -(-Path(path).stat().st_size // align) * align
    run(*argv, stub, out)
    # Read it back: a section that is cut short or missing would only show as a lap that never starts.
    made = pe_sections(Path(out).read_bytes())[2]
    for name, path in parts.items():
        want = Path(path).read_bytes()
        got = made.get(name, b"")
        require(got[:len(want)] == want and not got[len(want):].strip(b"\0"), f"objcopy did not store {name} correctly.")
    require(Path(out).stat().st_size <= UKI_MAX, "The test kernel and its initramfs are too large for U-Boot (128 MB).")
