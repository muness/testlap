"""Offer a measured, running trial to an explicitly named daily boot manager, as the caller."""
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import zlib

from . import bundle, itinerary, machine, report
from .common import Refuse, lap_dir, read_json, require, run, sha256, write_json

ROOT = Path("/")
RETAINED = "This promoted daily kernel is protected. Use your boot manager to retire it before removal."


def _final(state, manifest, commit):
    name = state.name
    for other in state.parent.iterdir():
        if other.is_dir():
            try:
                (other / "pending.json").stat()
            except FileNotFoundError:
                continue
            raise Refuse(f"{other.name} is still armed. Check testlap resume before changing the daily kernel.")
    queue = state / "queue.json"
    if queue.exists():
        link = read_json(queue)
        require(link["next"] is None and link["order"][-1] == name and link["index"] == len(link["order"]) - 1
                and link["manifests"][name] == manifest and link["uid"] == os.getuid(),
                "This is not the final lap of your approved queue. Check testlap resume.")
    plan = itinerary.load()
    require(not plan or (next(reversed(plan)) == name and plan[name]["commit"] == commit),
            "This is not the final lap of your plan. Check testlap resume.")


def _handoff(state, data, boot):
    name, release = state.name, data["release"]
    require(data["stay"] is True and (state / "started").is_file() and not (state / "once").exists()
            and not (state / "called-off.json").exists() and (state / "staying.json").is_file()
            and read_json(state / "staying.json")["boot_id"] == boot,
            "This boot has not completed its --stay handoff. Check testlap resume.")
    # The alarm only issues staying.json after checking these receipts. They are normally
    # root-only; the boot manager must revalidate them under its lock before making changes.
    for filename, expected in (("reached.json", {"boot_id": boot, "release": release}),
                               ("returned.json", {"restored_boot_id": boot, "esp": data["machine"]["esp"]["partuuid"],
                                                  "trial_path": data["machine"]["trial_path"]})):
        path = state / filename
        try:
            receipt = read_json(path)
        except PermissionError:
            require(path.is_file() and path.stat().st_uid == 0, f"Cannot verify {path}.")
        else:
            require(expected.items() <= receipt.items() and (filename != "returned.json" or receipt["boot_id"] != boot),
                    f"{filename} does not match this boot.")
    result = read_json(state / "results/result.json")
    checks = result["checks"]
    require(result["schema"] == 1 and result["id"] == name and result["commit"] == data["source"]["commit"]
            and result["reached_linux"] is True and result["identity"] == "ok" and result["release"] == release
            and result["finished"] and result["ended_by"] == "checks" and checks
            and [c["name"] for c in checks] == data["checks"]
            and all(c["status"] in report.STATUS and isinstance(c.get("facts", {}), dict)
                    and not c.get("facts", {}).get("check_error") for c in checks),
            "The checks did not finish on this exact kernel. Check testlap report.")
    return report.verdict(result, data)


def _installed(local, state, boot):
    name = local.name
    lib = ROOT / "usr/local/lib/testlap" / name
    note = read_json(state / "install.json")
    raw = (lib / "lap.json").read_bytes()
    require(note["complete"] is True and note["manifest"] == hashlib.sha256(raw).hexdigest()
            == sha256(local / "bundle/lap.json"), "The installed and prepared manifests do not match the installation.")
    data = json.loads(raw)
    commit, release = data["source"]["commit"], data["release"]
    require(data["schema"] == 1 and data["id"] == name and re.fullmatch("[0-9a-f]{40}", commit)
            and name.endswith("-" + commit[:8]) and bundle.RELEASE.fullmatch(release)
            and release == note["release"] == (ROOT / "proc/sys/kernel/osrelease").read_text().strip(),
            "The installed lap, commit or running kernel does not match.")
    require((ROOT / "usr/lib/modules" / release / "modules.dep").is_file(), "The kernel's modules are missing.")
    files = data["files"]
    require(sha256(lib / "testlap-boot") == files["testlap-boot"]
            and all(sha256(lib / path) == digest for path, digest in files.items() if path.startswith("testlap/")),
            "The installed Testlap files are damaged.")
    _final(state, note["manifest"], commit)
    verdict, reason = _handoff(state, data, boot)
    print(f"{name}: {release} at {commit}\nAutomatic checks: {report.WORDS[verdict]}. {reason}", flush=True)
    return data, note


def _stage2(local, state, data, out):
    profile = data["machine"]
    compatible = f"{profile['board']}\0{profile['soc']}\0".encode()
    require((ROOT / "proc/device-tree/compatible").read_bytes().startswith(compatible),
            "The installed board and SoC do not match this Mac.")
    require(profile["loader"]["config_lines"] == [], "Cannot promote a trial with extra Aura settings.")
    stage = (state / "stage2.bin").read_bytes()
    require(hashlib.sha256(stage).hexdigest() == data["files"]["stage2.bin"], "The installed trial Stage 2 changed.")
    dtb = (local / "build/board.dtb").read_bytes()
    require(dtb.startswith(b"\xd0\x0d\xfe\xed") and struct.unpack_from(">I", dtb, 4)[0] == len(dtb)
            and compatible in dtb and stage.count(dtb) == 1, "The board device tree does not match trial Stage 2.")
    start = stage.index(dtb)
    aura = stage[:start]
    require(aura.endswith(b"STACKBOT") and aura.count(b"##aura_ver##") == 1, "Expected a plain Aura prefix in Stage 2.")
    loader = zlib.decompressobj(wbits=31)
    uboot = loader.decompress(stage[start + len(dtb):])
    require(loader.eof and loader.unused_data == f"chosen.testlap,lap={local.name}\n".encode()
            and f"/testlap-{local.name}.efi ".encode() in uboot, "Unexpected U-Boot or Aura settings in trial Stage 2.")
    (out / "aura.bin").write_bytes(aura)
    (out / "board.dtb").write_bytes(dtb)
    return hashlib.sha256(dtb).hexdigest()


def _cmdline(data, out):
    # Never filter the running command line into a daily one. Recover the saved normal
    # line, then prove exactly what Testlap added to it, both on disk and at boot.
    normal = data["machine"]["normal"]["cmdline"]
    forbidden = {"watchdog.open_timeout", "panic", "console", "systemd.unit", "rd.systemd.unit", "testlap,lap"}
    require(isinstance(normal, str) and normal.strip() and normal.isascii() and normal.isprintable() and '"' not in normal
            and all(arg != "--" and arg.partition("=")[0].replace("-", "_") not in forbidden for arg in normal.split()),
            "The saved normal command line contains unsupported trial or console settings.")
    trial = f"{normal} panic=10 watchdog.open_timeout={bundle.STARTUP_MAX}\n".encode()
    require(hashlib.sha256(trial).hexdigest() == data["files"]["cmdline"] and (ROOT / "proc/cmdline").read_bytes() == trial,
            "The running command line does not match the approved trial.")
    daily = (normal + "\n").encode()
    (out / "cmdline").write_bytes(daily)
    return daily


def _measure(path, daily_cmdline=None):
    require(path.stat().st_size <= bundle.UKI_MAX, "The UKI is too large for U-Boot.")
    image = path.read_bytes()
    # Keep views, not a second copy of the kernel and initrd, while hashing all sections.
    sections = bundle.pe_sections(memoryview(image))[2]
    pe = struct.unpack_from("<I", image, 0x3c)[0]
    require(len(sections) == struct.unpack_from("<H", image, pe + 6)[0] and sections.get(".initrd"),
            "The UKI has duplicate sections or no initramfs.")
    if daily_cmdline is not None:
        # GNU objcopy can retain the old PE section's virtual size when it shrinks.
        # As in assemble_uki, accept zero fill only, never leftover trial arguments.
        cmd = sections[".cmdline"]
        size = len(daily_cmdline)
        require(cmd[:size] == daily_cmdline and not any(cmd[size:]),
                "objcopy did not store the exact daily command line.")
        sections[".cmdline"] = cmd[:size]
    return hashlib.sha256(image).hexdigest(), {k: hashlib.sha256(v).hexdigest() for k, v in sections.items()}


def _daily_uki(data, note, out):
    trial = ROOT / f"boot/testlap-{data['id']}.efi"
    digest, sections = _measure(trial)
    files = data["files"]
    require(digest == note["uki"] and sections[".linux"] == files["Image"] and sections[".cmdline"] == files["cmdline"]
            and sections[".uname"] == hashlib.sha256(data["release"].encode()).hexdigest(),
            "The installed UKI, kernel or command line does not match the approved lap.")
    daily = out / "daily.efi"
    cmdline = _cmdline(data, out)
    sections[".cmdline"] = hashlib.sha256(cmdline).hexdigest()
    run(machine.OBJCOPY, "-p", "--update-section", f".cmdline={out / 'cmdline'}", trial, daily)
    digest, made = _measure(daily, cmdline)
    require(made == sections, "objcopy did not preserve the UKI with only the daily command line changed.")
    return digest, sections[".cmdline"]


def _prepare(name, out):
    local = lap_dir(name)
    state = ROOT / "var/lib/testlap" / name
    boot = (ROOT / "proc/sys/kernel/random/boot_id").read_text().strip()
    chosen = ROOT / "proc/device-tree/chosen/testlap,lap"
    require(boot and chosen.is_file() and chosen.read_bytes().rstrip(b"\0") == name.encode(),
            "Name the running --stay lap. Check testlap resume.")
    data, note = _installed(local, state, boot)
    dtb = _stage2(local, state, data, out)
    uki, cmdline = _daily_uki(data, note, out)
    commit = data["source"]["commit"]
    _final(state, note["manifest"], commit)
    write_json(out / "promotion.json", {
        "schema": 1, "lap": name, "release": data["release"], "commit": commit, "boot_id": boot,
        "manifest": note["manifest"], "trial_uki": note["uki"], "uki": uki, "stage2": data["files"]["stage2.bin"],
        "dtb": dtb, "image": data["files"]["Image"], "cmdline": cmdline, "board": data["machine"]["board"]})


def promote(args):
    require(args.manager.is_absolute() and args.manager.is_file() and os.access(args.manager, os.X_OK),
            "--manager must be an absolute path to an executable you trust.")
    require(args.name.strip() and args.name.isprintable() and not args.name.startswith("-"),
            "Give --name a configuration name for your boot manager.")
    with tempfile.TemporaryDirectory(prefix="testlap-promote-") as folder:
        out = Path(folder).absolute()
        try:
            _prepare(args.lap, out)
        except (KeyError, TypeError, ValueError, IndexError, struct.error, zlib.error, ZeroDivisionError) as problem:
            raise Refuse(f"Invalid lap record or boot image: {problem}") from problem
        command = [args.manager, "--candidate", out, "--name", args.name]
        if args.check:
            command.append("--check")
        subprocess.run(command, check=True)
    return 0
