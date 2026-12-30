"""The root part on a fake root directory: a pretend Mac, with a pretend Aura that takes the marker."""
import contextlib
import io
import json
import os
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
import shutil
import sys
import tarfile
import tempfile
import time
import unittest
from unittest import mock

from testlap import bundle, checks, machine
from tests.test_bundle import AURA, COMMIT, LAP, RELEASE, UBOOT, device_tree, program
from tests.test_machine import FakeMac

REPO = Path(__file__).resolve().parent.parent
NORMAL = "7.4.0-normal"
TRIAL = "m1n1/testlap.bin"
ARMED = b"armed\nm1n1/testlap.bin\n"
MARKERS = {"absent": None, "same length": b"ready\nm1n1/hometry.bin\n", "longer": b"spent\nm1n1/some-other-image.bin\n",
           "shorter": b"spent\na.bin\n"}
assert len(MARKERS["same length"]) == len(ARMED)

PROGRAMS = {
    "systemctl": 'echo "$@" >>"$root/calls"',
    "depmod": 'echo depmod "$@" >>"$root/calls"',
    "zstd": 'exec cat "$2"',
    "mkinitcpio": '[ "$MKINITCPIO_CONF" = /etc/mkinitcpio.conf ] && [ -f "$root/usr/lib/modules/$2/modules.dep" ] && echo initrd >"$4"',
    "journalctl": 'echo "[1.0] kernel: hello from $3"',
    "dmesg": "echo hello",
}
OBJCOPY = f"""#!{sys.executable}
import sys
sys.path.insert(0, {str(REPO)!r})
from tests.test_bundle import program
names = [a.split("=", 1) for f, a in zip(sys.argv, sys.argv[1:]) if f == "--add-section"]
parts = [(n.encode(), 0x4000 * i, open(p, "rb").read()) for i, (n, p) in enumerate(names, 1)]
open(sys.argv[-1], "wb").write(program(*parts))
"""


def load(name):
    loader = SourceFileLoader(name.replace("-", "_"), str(REPO / "root" / name))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


ROOT_TOOL, BOOT = load("testlap-root"), load("testlap-boot")


def tree(top, skip=()):
    """Every path below top, with what it holds."""
    return {str(p.relative_to(top)): os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None
            for p in top.rglob("*") if not str(p.relative_to(top)).startswith(skip)}


class RootTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.top = Path(folder.name)
        self.mac = FakeMac(self.top / "mac")
        self.root = self.mac.root
        self.esp = self.root / "boot/efi"
        for name in ("var/lib", "usr/local/lib", "boot/efi/m1n1", "usr/lib/modules/" + NORMAL, "etc/systemd/system"):
            (self.root / name).mkdir(parents=True)
        for name, body in PROGRAMS.items():
            self.script(name, "#!/bin/sh\nroot=$(dirname \"$0\")/../..\n" + body + "\n")
        self.script("objcopy", OBJCOPY)
        for name, data in {"boot/efi/m1n1/boot.bin": "normal", "boot/vmlinuz": "normal", "etc/os-release": "ID=test\n",
                           "proc/sys/kernel/random/boot_id": "start-0\n", "proc/sysrq-trigger": "", "calls": "",
                           machine.STUB[1:]: program((b".text", 0x2000, b"stub"))}.items():
            self.mac.put(name, data)
        # bundle.make reads these as the user, from the real /; the root part looks for them below the fake root.
        for name, data in (("aura.bin", AURA), ("u-boot.bin", UBOOT)):
            (self.top / name).write_bytes(data)
            self.mac.put(str(self.top / name)[1:], data)

        real, self.room = os.statvfs, 1 << 40

        def statvfs(path):
            real(path)
            return mock.Mock(f_bavail=self.room, f_frsize=1)
        for patch in (mock.patch("os.statvfs", statvfs), mock.patch("os.sync"), mock.patch.object(BOOT, "FORCE_AFTER", 0)):
            patch.start()
            self.addCleanup(patch.stop)
        self.starts = 0
        self.lap_dir = self.top / "laps" / LAP
        self.digest = self.prepare()
        self.clean = tree(self.root, ("calls",))

    def script(self, name, body):
        self.mac.put("usr/bin/" + name, body)
        (self.root / "usr/bin" / name).chmod(0o755)

    def prepare(self, extra=()):
        build = self.lap_dir / "build"
        shutil.rmtree(self.lap_dir, ignore_errors=True)
        build.mkdir(parents=True)
        (build / "Image").write_bytes(b"MZ".ljust(0x38, b"\0") + b"ARM\x64Linux version " + RELEASE.encode() + b" (gcc)")
        (build / "board.dtb").write_bytes(device_tree())
        with tarfile.open(build / "modules.tar.zst", "w") as tar:
            for name, data in (("modules.dep", b"dep"), ("kernel/a.ko", b"ko")):
                info = tarfile.TarInfo(f"lib/modules/{RELEASE}/{name}")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            for info in extra:
                tar.addfile(info)
        (build / "build.json").write_text(json.dumps({"commit": COMMIT, "release": RELEASE, "origin": "local"}))
        (self.lap_dir / "plan.json").write_text(json.dumps({"checks": ["health"], "source": {
            "repo": "o/r", "pr": 7648, "commit": COMMIT, "title": "t", "base": "1" * 40, "files": []}}))
        profile = machine.detect(self.root, aura=self.top / "aura.bin", uboot=self.top / "u-boot.bin")
        self.assertEqual(machine.problems(profile), [])
        return bundle.make(self.lap_dir, profile, 300)

    def tool(self, *argv):
        """Run testlap-root. Returns (exit code, its words)."""
        words = io.StringIO()
        with contextlib.redirect_stdout(words), contextlib.redirect_stderr(words):
            code = ROOT_TOOL.main([*map(str, argv), "--root", str(self.root)])
        return code, words.getvalue()

    def done(self, *argv):
        code, words = self.tool(*argv)
        self.assertEqual(code, 0, words)

    def refused(self, reason, *argv):
        code, words = self.tool(*argv)
        self.assertEqual(code, 1, words)
        self.assertIn(reason, words)

    def install(self):
        self.done("install", LAP, "--bundle", self.lap_dir / "bundle", "--manifest", self.digest)

    def boot(self, command):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            BOOT.main([command, LAP, "--root", str(self.root)])

    def marker(self):
        path = self.esp / "aura-try"
        return path.read_bytes() if path.exists() else None

    def set_marker(self, data):
        (self.esp / "aura-try").unlink(missing_ok=True)
        if data is not None:
            (self.esp / "aura-try").write_bytes(data)

    def start(self, stuck=False):
        """Start the Mac as Aura does. Returns whether the lap's kernel is what runs now."""
        self.starts += 1
        lap = False
        if (self.marker() or b"").startswith(b"armed\n"):
            with open(self.esp / "aura-try", "r+b") as f:
                f.write(b"spent")
            image = self.esp / self.marker().split(b"\n")[1].decode()
            lap = image.exists() and image.read_bytes().endswith(f"chosen.testlap,lap={LAP}\n".encode())
        if lap and stuck:
            return self.start()
        chosen = self.root / "proc/device-tree/chosen/testlap,lap"
        chosen.unlink(missing_ok=True)
        if lap:
            chosen.write_text(LAP + "\0")
        self.mac.put("proc/sys/kernel/osrelease", (RELEASE if lap else NORMAL) + "\n")
        self.mac.put("proc/sys/kernel/random/boot_id", f"start-{self.starts}\n")
        return lap

    def result(self):
        return json.loads((self.root / "var/lib/testlap" / LAP / "results/result.json").read_text())

    def run_lap(self, run_all=lambda *a: [{"name": "health", "status": "pass"}]):
        with mock.patch.object(checks, "run_all", run_all):
            self.boot("lap")
        os.wait()    # the process that forces the restart

    def assert_put_back(self, before):
        self.assertEqual(self.marker(), before)
        self.assertEqual(sorted(p.name for p in self.esp.rglob("*") if p.is_file() and p.name != "aura-try"), ["boot.bin"])
        self.assertFalse((self.root / "var/lib/testlap" / LAP / "pending.json").exists())

    def assert_no_trace(self):
        """Only the results are left; everything else is as before install."""
        now = {k: v for k, v in tree(self.root, ("calls", "boot/efi/aura-try", "proc/")).items()
               if not k.startswith("var/lib/testlap")}
        self.assertEqual(now, {k: v for k, v in self.clean.items() if not k.startswith("proc/")})
        state = self.root / "var/lib/testlap"
        self.assertIn([str(p.relative_to(state)) for p in state.glob("*/*")], ([], [f"{LAP}/results"]))
        self.assertTrue(not state.exists() or any(state.glob("*/*")), "an empty folder was left")


class WholeLap(RootTest):
    def test_a_lap_leaves_only_its_results(self):
        for name, before in MARKERS.items():
            with self.subTest(name):
                shutil.rmtree(self.root / "var/lib/testlap", ignore_errors=True)
                self.set_marker(before)
                self.install()
                self.assertFalse(self.start(), "installed is not armed")
                self.done("arm", LAP)
                self.assertEqual(self.marker(), ARMED)
                self.assertTrue(self.start())
                self.boot("return")
                self.assert_put_back(before)
                self.boot("return")
                self.run_lap()
                self.assert_put_back(before)
                self.assertFalse(self.start())
                self.boot("return")
                result = self.result()
                self.assertEqual((result["reached_linux"], result["identity"], result["ended_by"], result["release"], result["commit"]),
                                 (True, "ok", "checks", RELEASE, COMMIT))
                self.assertEqual(result["checks"], [{"name": "health", "status": "pass"}])
                self.done("remove", LAP)
                self.assert_put_back(before)
                self.assert_no_trace()
                self.assertTrue((self.root / "var/lib/testlap" / LAP / "results/kernel.log").exists())

    def test_what_is_installed(self):
        self.install()
        self.assertTrue(bundle.pe_sections((self.root / f"boot/testlap-{LAP}.efi").read_bytes())[2][".cmdline"].startswith(b"root="))
        units = self.root / "etc/systemd/system"
        for unit, target in (("return", "multi-user"), ("alarm", "sysinit"), ("lap", "multi-user")):
            link = units / f"{target}.target.wants/testlap-{LAP}-{unit}.service"
            body = link.resolve(strict=True).read_text()
            self.assertIn(f"testlap-boot {unit} {LAP}\n", body)
            self.assertNotIn("@", body)
        self.assertIn("RequiresMountsFor=/boot/efi ", (units / f"testlap-{LAP}-return.service").read_text())
        self.assertIn(f"ConditionPathExists=!/var/lib/testlap/{LAP}/once\n",
                      (units / f"linux-modules-cleanup.service.d/50-testlap-{LAP}.conf").read_text())
        self.assertEqual((self.root / "var/lib/testlap" / LAP / "results").stat().st_mode & 0o7777, 0o2750)

    def test_a_lap_that_never_reaches_linux(self):
        for name, before in MARKERS.items():
            with self.subTest(name):
                shutil.rmtree(self.root / "var/lib/testlap", ignore_errors=True)
                self.set_marker(before)
                self.install()
                self.done("arm", LAP)
                self.assertFalse(self.start(stuck=True))
                self.boot("alarm")
                self.boot("lap")
                self.boot("return")
                self.assert_put_back(before)
                self.assertEqual((self.result()["reached_linux"], self.result()["ended_by"], self.result()["checks"]), (False, "reset", []))
                self.refused("has had its lap", "arm", LAP)
                self.done("remove", LAP)
                self.assert_no_trace()

    def test_a_lap_that_dies_during_the_checks(self):
        self.install()
        self.done("arm", LAP)
        self.start()
        self.boot("return")
        self.assertFalse(self.start())
        self.boot("return")
        self.assertEqual((self.result()["reached_linux"], self.result()["ended_by"], self.result()["finished"]), (True, "reset", None))
        self.assertIn("start1", (self.root / "var/lib/testlap" / LAP / "results/kernel.log").read_text())

    def test_running_it_again_keeps_the_first_results(self):
        self.install()
        self.done("arm", LAP)
        self.start(stuck=True)
        self.boot("return")
        self.refused("has had its lap", "install", LAP, "--bundle", self.lap_dir / "bundle", "--manifest", self.digest)
        self.done("remove", LAP)
        self.install()
        self.done("arm", LAP)
        self.assertTrue((self.root / "var/lib/testlap" / LAP / "results-1/result.json").exists())
        self.assertFalse((self.root / "var/lib/testlap" / LAP / "results/result.json").exists())


class Refusals(RootTest):
    def test_dist_lap_names(self):
        for name in ("pr1234567-dist-12345678", "rev-dist-0123abcd"):
            self.done("status", name)
        for name in ("pr12345678-dist-12345678", "rev-dist-dist-0123abcd", "rev-dist-0123abcd/.."):
            self.refused("not a lap name", "status", name)

    def test_arming(self):
        self.refused("is not installed", "arm", LAP)
        self.install()
        self.install()    # the same build again is no problem
        self.set_marker(b"armed\nm1n1/someone-else.bin\n")
        self.refused("already set up for the next restart", "arm", LAP)
        self.assertEqual(self.marker(), b"armed\nm1n1/someone-else.bin\n")
        self.set_marker(None)
        for path, reason in (("uboot.env", "saved settings"), (TRIAL, "in use by something else")):
            (self.esp / path).write_text("x")
            self.refused(reason, "arm", LAP)
            (self.esp / path).unlink()
        self.room = 1 << 20
        self.refused("too full", "arm", LAP)
        self.room = 1 << 40
        other = self.root / "var/lib/testlap/pr1-00000000/pending.json"
        other.parent.mkdir()
        other.write_text("{}")
        self.refused("pr1-00000000 is waiting for a restart", "arm", LAP)
        shutil.rmtree(other.parent)
        self.done("arm", LAP)
        self.refused("already armed", "arm", LAP)
        self.refused("is armed", "remove", LAP)

    def test_a_disk_that_changed(self):
        self.install()
        (self.root / "sys/devices/nvme0n1/nvme0n1p5/uevent").write_text("PARTN=5\nPARTUUID=99999999-aaaa-4bbb-8ccc-000000000005\n")
        self.refused("not what it was", "arm", LAP)
        self.assertIsNone(self.marker())

    def test_a_damaged_kernel(self):
        self.install()
        with open(self.root / f"boot/testlap-{LAP}.efi", "ab") as f:
            f.write(b"x")
        self.refused("damaged", "arm", LAP)

    def test_cancel(self):
        for name, before in MARKERS.items():
            with self.subTest(name):
                self.set_marker(before)
                self.install()
                self.refused("not armed", "cancel", LAP)
                self.done("arm", LAP)
                self.done("cancel", LAP)
                self.assert_put_back(before)
                self.refused("has had its lap", "arm", LAP)
                self.assertFalse(self.start())
                self.done("remove", LAP)
                self.assert_no_trace()
                self.assertFalse((self.root / "var/lib/testlap").exists())

    def test_remove_while_running(self):
        self.install()
        self.done("arm", LAP)
        self.start()
        self.refused("is running", "cancel", LAP)
        self.boot("return")
        self.refused("is running", "remove", LAP)
        self.assertTrue((self.root / "usr/lib/modules" / RELEASE).exists())

    def promote(self, lap=LAP, release=RELEASE):
        note = json.loads((self.root / "var/lib/testlap" / LAP / "install.json").read_text())
        self.mac.put(f"var/lib/testlap/{lap}/promoted.json", json.dumps({
            "schema": 1, "release": release, "commit": COMMIT, "manifest": note["manifest"], "uki": note["uki"]}))

    def test_completed_lap_adopted_as_daily_survives_removal_and_install_recovery(self):
        self.install()
        self.done("arm", LAP)
        self.assertTrue(self.start())
        self.boot("return")
        self.assertFalse(self.start())  # running a different kernel, onboarding profile still says NORMAL
        self.promote()
        before = tree(self.root)
        self.refused("was promoted", "remove", LAP)
        self.assertEqual(tree(self.root), before)

        note = self.root / "var/lib/testlap" / LAP / "install.json"
        note.write_text(json.dumps({**json.loads(note.read_bytes()), "complete": False}))
        before = tree(self.root)
        self.refused("was promoted", "install", LAP, "--bundle", self.lap_dir / "bundle", "--manifest", self.digest)
        self.assertEqual(tree(self.root), before)

    def test_cancel_restores_marker_but_cannot_delete_retained_modules(self):
        self.install()
        self.done("arm", LAP)
        self.promote("rev-23456789")
        self.done("cancel", LAP)
        self.assert_put_back(None)
        modules = self.root / "usr/lib/modules" / RELEASE
        for folder in (modules, modules.parent / ".old" / RELEASE):
            if folder != modules:
                folder.parent.mkdir()
                modules.rename(folder)
            before = tree(self.root)
            self.refused("was promoted by", "remove", LAP)
            self.assertEqual(tree(self.root), before)
        self.promote("rev-23456789", RELEASE + "-other")
        self.done("remove", LAP)
        self.assertFalse(folder.exists())

    def test_arm_and_remove_fail_closed_on_corrupt_promotion_receipt(self):
        self.install()
        self.mac.put(f"var/lib/testlap/{LAP}/promoted.json", "{")
        before = tree(self.root)
        self.refused("was promoted", "arm", LAP)
        self.refused("was promoted", "remove", LAP)
        self.assertEqual(tree(self.root), before)

    def bad_bundle(self, reason, digest=None):
        self.refused(reason, "install", LAP, "--bundle", self.lap_dir / "bundle", "--manifest", digest or self.digest)
        self.assert_no_trace()

    def test_tampered_bundles(self):
        made = self.lap_dir / "bundle"
        for name in ("lap.json", "Image", "stage2.bin", "testlap-boot", "testlap/common.py", "units/testlap-lap.service"):
            data = (made / name).read_bytes()
            (made / name).write_bytes(data + b"\n")
            self.bad_bundle("changed after you approved")
            (made / name).write_bytes(data)
        (made / "cmdline").rename(self.top / "cmdline")
        (made / "cmdline").symlink_to(self.top / "cmdline")
        self.bad_bundle("cmdline")
        self.bad_bundle("changed after you approved", "0" * 64)

    def test_stay_is_a_boolean_and_optional(self):
        path = self.lap_dir / "bundle/lap.json"
        data = json.loads(path.read_text())
        for invalid in (1, "false", None):
            path.write_text(json.dumps({**data, "stay": invalid}))
            self.bad_bundle("stay", bundle.sha256(path))
        data.pop("stay", None)
        path.write_text(json.dumps(data))
        self.digest = bundle.sha256(path)
        self.install()
        self.done("arm", LAP)
        self.start()
        self.boot("return")
        self.run_lap()
        self.assertIn("start reboot.target", (self.root / "calls").read_text())

    def test_paths_that_leave_the_bundle(self):
        manifest = self.lap_dir / "bundle/lap.json"
        data = json.loads(manifest.read_text())
        for name in ("../escape", "/etc/escape", "testlap/../../escape", "units/./x", "lap.json", "a\nb", ""):
            manifest.write_text(json.dumps({**data, "files": {**data["files"], name: "0" * 64}}))
            self.bad_bundle("outside the lap", bundle.sha256(manifest))

    def test_module_archives_that_leave_their_folder(self):
        link = tarfile.TarInfo(f"lib/modules/{RELEASE}/build")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc"
        for entry in (tarfile.TarInfo("etc/escape"), tarfile.TarInfo(f"lib/modules/{RELEASE}/../../../etc/escape"),
                      tarfile.TarInfo(f"lib/modules/{NORMAL}/modules.dep"), link):
            self.digest = self.prepare([entry])
            self.bad_bundle("something unexpected")

    def test_an_installed_kernel_is_left_alone(self):
        self.mac.put(f"usr/lib/modules/{RELEASE}/modules.dep", "mine")
        self.clean = tree(self.root, ("calls",))
        self.bad_bundle("already installed")

    def test_a_failing_initramfs_leaves_nothing(self):
        self.script("mkinitcpio", "#!/bin/sh\necho no hooks >&2\nexit 1\n")
        self.clean = tree(self.root, ("calls",))
        self.bad_bundle("no hooks")

    def test_root_option_is_not_for_root(self):
        with mock.patch("os.geteuid", return_value=0):
            self.refused("--root is for tests", "status", LAP)


class PowerCuts(RootTest):
    """Stop dead after each change to the disk, as a power cut would, then start the Mac."""

    def cut(self, after, job):
        """Run job in a process that dies right after that many changes. Returns whether it got to its end."""
        sys.stdout.flush()
        pid = os.fork()
        if pid == 0:
            left = [after]

            def stopping(real, partly=None):
                def change(*args, **kwargs):
                    if left[0] == 1 and partly:
                        partly(*args)
                    else:
                        real(*args, **kwargs)    # one that fails changes nothing and is not counted
                    left[0] -= 1
                    if left[0] == 0:
                        os._exit(1)
                return change

            def half_copy(source, target):
                data = Path(source).read_bytes()
                Path(target).write_bytes(data[:len(data) // 2])
            try:
                for name in ("fsync", "replace", "rename", "unlink", "pwrite", "mkdir", "rmdir"):
                    setattr(os, name, stopping(getattr(os, name)))
                shutil.copyfile = stopping(shutil.copyfile, half_copy)
                self.assertFalse(job())
                os._exit(0)
            except BaseException:
                import traceback
                traceback.print_exc()
            finally:
                os._exit(2)
        code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        self.assertIn(code, (0, 1))
        return code == 0

    def each_cut(self, job):
        """Yield once for every place where job can be cut, each time from the present state of the disk."""
        saved = self.top / "saved"
        shutil.rmtree(saved, ignore_errors=True)
        shutil.copytree(self.root, saved, symlinks=True)
        starts, after = self.starts, 0
        while True:
            after += 1
            shutil.rmtree(self.root)
            shutil.copytree(saved, self.root, symlinks=True)
            self.starts = starts
            if self.cut(after, job):
                break
            yield after
        self.assertGreater(after, 5)

    def test_arm(self):
        for name, before in MARKERS.items():
            for clean_up in ("return", "cancel"):
                self.set_marker(before)
                self.done("install", LAP, "--bundle", self.lap_dir / "bundle", "--manifest", self.digest)
                armed = 0
                for after in self.each_cut(lambda: ROOT_TOOL.main(["arm", LAP, "--root", str(self.root)])):
                    with self.subTest(marker=name, after=after, clean_up=clean_up):
                        # Never a mixture. Armed only once everything the lap needs is in place.
                        self.assertIn(self.marker(), (before, ARMED))
                        whole = self.marker() == ARMED
                        armed += whole
                        self.assertEqual(self.start(), whole)
                        pending = (self.root / "var/lib/testlap" / LAP / "pending.json").exists()
                        if clean_up == "return" or whole:
                            self.boot("return")
                        elif pending:
                            self.done("cancel", LAP)
                        if whole:
                            self.assertFalse(self.start())
                        self.assert_put_back(before)
                        if not whole:
                            self.done("arm", LAP)    # it never had its lap
                            self.assertTrue(self.start())
                self.assertGreater(armed, 0)
                self.start()
                shutil.rmtree(self.root)
                shutil.copytree(self.top / "saved", self.root, symlinks=True)
                self.done("remove", LAP)

    def after_arming(self, before, stuck):
        self.set_marker(before)
        self.install()
        self.done("arm", LAP)
        self.assertEqual(self.start(stuck), not stuck)

    def test_return(self):
        for name, before in MARKERS.items():
            for stuck in (False, True):
                self.after_arming(before, stuck)
                for after in self.each_cut(lambda: BOOT.main(["return", LAP, "--root", str(self.root)])):
                    with self.subTest(marker=name, stuck=stuck, after=after):
                        self.assertFalse(self.start(), "the lap ran twice")
                        self.boot("return")
                        self.assert_put_back(before)
                        if after > 1:    # before that, nothing on the disk can show that Linux was reached
                            self.assertEqual(self.result()["reached_linux"], not stuck)
                        self.done("remove", LAP)
                        self.assert_no_trace()
                self.starts += 10
                self.assertFalse(self.start())
                self.boot("return")
                self.done("remove", LAP)
                shutil.rmtree(self.root / "var/lib/testlap")

    def test_install_and_remove(self):
        def install():
            return ROOT_TOOL.main(["install", LAP, "--bundle", str(self.lap_dir / "bundle"), "--manifest", self.digest, "--root", str(self.root)])
        with contextlib.redirect_stdout(io.StringIO()):
            for after in self.each_cut(install):
                with self.subTest(install=after):
                    self.assertFalse(self.start())
                    code, words = self.tool("remove", LAP)
                    self.assertTrue(code == 0 or "is not installed" in words, words)
                    self.assert_no_trace()
        for after in self.each_cut(lambda: ROOT_TOOL.main(["remove", LAP, "--root", str(self.root)])):
            with self.subTest(remove=after):
                code, words = self.tool("remove", LAP)
                self.assertTrue(code == 0 or "is not installed" in words, words)
                self.assert_no_trace()


class Running(RootTest):
    def setUp(self):
        super().setUp()
        self.install()
        baseline = self.top / "baseline.json"
        baseline.write_text('{"health": {"devices": 3}}')
        self.done("arm", LAP, "--baseline", baseline)
        self.assertTrue(self.start())
        self.boot("return")

    def restarted(self):
        return "start reboot.target --job-mode=replace-irreversibly --no-block" in (self.root / "calls").read_text().splitlines()

    def test_the_checks_get_what_they_need(self):
        given = []
        began = time.monotonic()
        with mock.patch.object(BOOT, "STARTUP", began + 1000):
            self.run_lap(lambda *a: given.extend(a) or [])
        names, _, lap, out, root, baseline, deadline, _ = given
        self.assertEqual((names, lap["id"], out.name, root, baseline), (["health"], LAP, "results", self.root, {"health": {"devices": 3}}))
        self.assertAlmostEqual(deadline, time.monotonic() + 300, delta=30)

    def test_checks_that_crash_still_restart(self):
        def broken(*_):
            raise SystemExit("broken")
        self.run_lap(broken)
        self.assertTrue(self.restarted())
        self.assertEqual((self.result()["ended_by"], self.result()["reached_linux"]), ("error", True))
        self.assertIn("broken", (self.root / "var/lib/testlap" / LAP / "results/testlap.log").read_text())

    def test_results_that_cannot_be_saved_still_restart(self):
        with mock.patch.object(BOOT, "save", side_effect=OSError("disk")):
            self.run_lap()
        self.assertTrue(self.restarted())

    def test_a_stuck_restart_is_forced(self):
        with mock.patch.object(BOOT.Lap, "call", return_value=""):
            self.run_lap()
        self.assertEqual((self.root / "proc/sysrq-trigger").read_text(), "b")

    def test_the_checks_run_once(self):
        ran = []
        for _ in range(2):
            self.run_lap(lambda *a: ran.append(1) or [])
        self.assertEqual(len(ran), 1)
        self.assertTrue(self.restarted())

    def test_another_kernel_is_not_checked(self):
        (self.root / "var/lib/testlap" / LAP / "reached.json").unlink()
        (self.root / "var/lib/testlap" / LAP / "results/result.json").unlink()
        self.mac.put("proc/sys/kernel/osrelease", "7.4.0-surprise\n")
        self.run_lap(lambda *a: self.fail("the checks ran"))
        self.assertEqual((self.result()["identity"], self.result()["checks"]), ("wrong kernel", []))
        self.assertTrue(self.restarted())

    def test_the_alarm(self):
        self.mac.put("dev/watchdog", "")
        with mock.patch.object(BOOT, "STARTUP", time.monotonic() - 300 + 0.2):
            self.boot("alarm")
        os.wait()
        self.assertTrue(self.restarted())
        self.assertEqual(self.result()["ended_by"], "limit")
        self.assertTrue((self.root / "dev/watchdog").read_bytes(), "the watchdog was not fed")

    def test_the_alarm_keeps_finished_results(self):
        self.run_lap()
        with mock.patch.object(BOOT, "STARTUP", time.monotonic() - 300):
            self.boot("alarm")
        os.wait()
        self.assertEqual(self.result()["ended_by"], "checks")


class Interactive(RootTest):
    def setUp(self):
        super().setUp()
        self.findings = [{"name": name, "status": status} for name, status in
                         (("health", "inconclusive"), ("audio", "fail"), ("display", "skip"), ("power", "pass"))]
        path = self.lap_dir / "bundle/lap.json"
        data = json.loads(path.read_text())
        data.update(stay=True, checks=[c["name"] for c in self.findings])
        path.write_text(json.dumps(data))
        self.digest = bundle.sha256(path)
        self.install()
        self.done("arm", LAP)
        self.assertTrue(self.start())
        self.lap = BOOT.Lap(LAP, self.root)
        self.mac.put("dev/watchdog", "")
        self.end = BOOT.alarm_time(data["limit"])
        self.seconds = self.end - 40
        clock = self.enterContext(mock.patch.object(BOOT, "time"))
        clock.monotonic.side_effect = lambda: self.seconds
        clock.sleep.side_effect = self.advance
        self.run_checks = self.enterContext(mock.patch.object(checks, "run_all", return_value=self.findings))
        self.ioctl = self.enterContext(mock.patch.object(BOOT.fcntl, "ioctl"))
        self.restarts = []
        self.enterContext(mock.patch.object(BOOT, "restart", side_effect=self.restart))
        self.alarm = True

    def advance(self, seconds):
        self.seconds += seconds
        # Give the alarm its turn while the lap is waiting for acknowledgement, without real sleeps.
        if self.alarm and self.lap.request.exists():
            self.alarm = False
            self.boot("alarm")

    def restart(self, lap, first=lambda: None):
        self.restarts.append(self.seconds)
        first()

    def assert_recovering(self):
        self.assertTrue(self.restarts)
        self.assertFalse(self.lap.staying.exists())
        self.assertFalse(self.lap.request.exists())

    def test_completed_findings_allow_manual_testing_until_next_restart(self):
        self.boot("return")
        self.assert_put_back(None)
        self.boot("lap")
        self.assertEqual(self.result()["checks"], self.findings)
        self.assertEqual(json.loads(self.lap.staying.read_text()), {"boot_id": "start-1"})
        self.assertEqual(self.lap.staying.stat().st_gid, self.lap.state.stat().st_gid)
        self.assertEqual(self.lap.staying.stat().st_mode & 0o777, 0o640)
        self.ioctl.assert_called_with(mock.ANY, 0x80045704, (1).to_bytes(4, sys.byteorder))
        self.seconds = self.end + 100
        self.boot("alarm")
        self.boot("lap")
        self.assertFalse(self.restarts)
        self.run_checks.assert_called_once()
        self.assertFalse(self.start())
        self.script("journalctl", '#!/bin/sh\necho "manual testing on $3"\n')
        self.boot("return")
        log = self.lap.result.with_name("kernel.log")
        self.assertEqual(log.read_text(), "manual testing on start1\n")
        self.script("journalctl", '#!/bin/sh\necho "later boot"\n')
        self.assertFalse(self.start())
        self.boot("return")
        self.assertEqual(log.read_text(), "manual testing on start1\n")

    def test_no_persistent_journal_keeps_the_first_log(self):
        self.boot("return")
        self.boot("lap")
        self.assertFalse(self.start())
        self.script("journalctl", "#!/bin/sh\nexit 1\n")
        self.boot("return")
        self.assertIn("hello from start1", self.lap.result.with_name("kernel.log").read_text())
        self.assertFalse(self.lap.staying.exists())

    def test_a_different_marker_is_not_a_successful_return(self):
        self.set_marker(b"changed\n")
        self.boot("return")
        self.boot("lap")
        self.assertEqual(self.marker(), b"changed\n")
        self.assert_recovering()

    def test_marker_changed_while_checks_ran_restarts(self):
        self.boot("return")
        self.set_marker(b"changed\n")
        self.boot("lap")
        self.assert_recovering()

    def test_missing_return_restarts(self):
        self.boot("lap")
        self.assert_recovering()

    def test_wrong_kernel_restarts(self):
        self.mac.put("proc/sys/kernel/osrelease", NORMAL)
        self.boot("return")
        self.boot("lap")
        self.run_checks.assert_not_called()
        self.assert_recovering()

    def test_a_broken_check_is_not_an_ordinary_inconclusive_result(self):
        self.boot("return")
        self.findings[0]["facts"] = {"check_error": True}
        self.boot("lap")
        self.assert_recovering()

    def test_incomplete_results_restart(self):
        self.boot("return")
        self.findings.pop()
        self.boot("lap")
        self.assert_recovering()

    def test_failure_after_result_saved_still_restarts(self):
        self.boot("return")
        with mock.patch.object(BOOT, "save_kernel_log", side_effect=OSError("disk")):
            self.boot("lap")
        self.assertEqual(self.result()["ended_by"], "checks")
        self.assert_recovering()

    def test_missing_alarm_cannot_leave_the_lap_running(self):
        self.boot("return")
        self.alarm = False
        self.boot("lap")
        self.assert_recovering()
        self.assertEqual(self.restarts, [self.end])

    def test_nowayout_keeps_the_alarm_and_watchdog_until_restart(self):
        self.boot("return")
        self.ioctl.side_effect = [None, OSError("nowayout")]
        self.boot("lap")
        self.assert_recovering()
        self.assertEqual(self.restarts[0], self.end)
        self.assertGreater((self.root / "dev/watchdog").stat().st_size, 1)

    def test_a_late_watchdog_stop_cannot_publish_confirmation(self):
        def late(fd, command, argument):
            if command == BOOT.WDIOC_SETOPTIONS:
                self.seconds = self.end

        self.boot("return")
        self.ioctl.side_effect = late
        self.boot("lap")
        self.assert_recovering()

    def test_an_unavailable_watchdog_cannot_be_confirmed_stopped(self):
        self.boot("return")
        (self.root / "dev/watchdog").unlink()
        self.boot("lap")
        self.assert_recovering()

    def test_an_old_handoff_cannot_cancel_this_boot_alarm(self):
        self.boot("return")
        self.boot("lap")
        self.assertFalse(self.restarts)
        shutil.copyfile(self.lap.staying, self.lap.request)
        self.mac.put("proc/sys/kernel/random/boot_id", "another-start")
        self.boot("alarm")
        self.assertEqual(self.restarts, [self.end])

    def test_even_a_current_boot_ticket_cannot_replace_completed_checks(self):
        self.boot("return")
        self.lap.request.write_text(json.dumps({"boot_id": self.lap.boot_id()}))
        self.alarm = False
        self.boot("alarm")
        self.assertEqual(self.restarts, [self.end])
        self.assertEqual(self.result()["ended_by"], "limit")
        self.assertFalse(self.lap.staying.exists())


if __name__ == "__main__":
    unittest.main()
