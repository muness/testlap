from contextlib import redirect_stdout
import gzip
import io
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock

from testlap import bundle, cli
from testlap.common import Refuse, sha256

# The built-in environment of the packaged U-Boot, byte for byte.
STOCK = (b"bootcmd=bootflow scan -b\0bootdelay=0\0baudrate=115200\0preboot=usb start\0loadaddr=0x0\0arch=arm\0cpu=armv8\0"
         b"board=mac\0board_name=mac\0vendor=apple\0soc=apple\0usb_ignorelist=0x1050:*,\0mtdids=\0mtdparts=\0"
         b"boot_targets=nvme usb\0silent=1\0stderr=vidconsole,serial\0stdin=serial,usbkbd,spikbd,mtpkbd\0"
         b"stdout=vidconsole,serial\0\0")
HEAD = b"code".ljust(0x38, b"\0") + b"ARM\x64" + b"more code\0" + bundle.STOCK_LOAD + b"; fi\0"
UBOOT = HEAD + STOCK + b"\0" + b"0123456789ABCDEF"
AURA = b"\0" * 64 + b"##aura_ver##1.0.0b18-gabcdef12\0" + b"STACKBOT"
LAP, COMMIT = "pr7648-0123abcd", "0123abcd" + "0" * 32
LONGEST = "pr1234567-dist-12345678"
RELEASE = "7.4.0-testlap-0123abcd"


def device_tree(names=b"apple,j999\0apple,t6099\0apple,arm-platform\0"):
    return struct.pack(">II", 0xd00dfeed, 8 + len(names)) + names


def settings(uboot):
    """The environment as U-Boot reads it: up to the first empty entry."""
    start = uboot.index(b"bootcmd=")
    return dict(e.split(b"=", 1) for e in uboot[start:uboot.index(b"\0\0", start)].split(b"\0"))


class UBootTest(unittest.TestCase):
    def test_only_the_start_command_changes(self):
        for lap, number in ((LAP, 5), (LONGEST, 128)):
            made = bundle.edit_uboot(UBOOT, lap, number)
            self.assertEqual(len(made), len(UBOOT))
            self.assertEqual((made[:len(HEAD)], made[len(HEAD) + len(STOCK):]), (HEAD, UBOOT[len(HEAD) + len(STOCK):]))
            before, after = settings(UBOOT), settings(made)
            self.assertTrue(set(before) - set(after) <= set(bundle.SPARE))
            self.assertEqual({k: v for k, v in after.items() if k != b"bootcmd"},
                             {k: before[k] for k in after if k != b"bootcmd"})

    def test_the_start_command(self):
        # Partition 10 is "a" to U-Boot: "10" would be partition 16.
        self.assertEqual(settings(bundle.edit_uboot(UBOOT, LAP, 10))[b"bootcmd"],
                         b"load nvme 0:a ${kernel_addr_r} /testlap-pr7648-0123abcd.efi && "
                         b"bootefi ${kernel_addr_r} ${fdtcontroladdr}; reset")

    def test_newer_stock_uboot(self):
        made = bundle.edit_uboot(UBOOT.replace(b"bootflow scan -b", b"run aurora_boot"), LONGEST, 128)
        self.assertIn(b"testlap-" + LONGEST.encode(), settings(made)[b"bootcmd"])

    def test_unknown_uboots_are_refused(self):
        for name, uboot in {
                "two environments": UBOOT + STOCK, "none": HEAD, "another command": UBOOT.replace(b"scan -b", b"scan -l"),
                "longer command": UBOOT.replace(b"scan -b\0", b"scan -b; reset\0"), "no EFI loader": UBOOT.replace(b"bootefi", b"booting"),
                "compressed": gzip.compress(UBOOT), "a name twice": UBOOT.replace(b"cpu=armv8", b"arch=armv8"),
                "no room": HEAD + STOCK.replace(b"usb_ignorelist", b"other").replace(b"boot_targets=nvme usb\0", b"")
                .replace(b"board_name=mac\0", b"").replace(b"vendor=apple\0", b"")}.items():
            with self.assertRaises(Refuse, msg=name):
                bundle.edit_uboot(uboot, LONGEST, 128)


class Stage2Test(unittest.TestCase):
    def test_layout(self):
        tree = device_tree()
        image = bundle.compose_stage2(AURA, tree, UBOOT, ["display=2560x1440"], LAP, 5)
        self.assertTrue(image.startswith(AURA + tree + b"\x1f\x8b"))
        lines = f"display=2560x1440\nchosen.testlap,lap={LAP}\n".encode()
        self.assertTrue(image.endswith(lines))
        self.assertEqual(gzip.decompress(image[len(AURA + tree):-len(lines)]), bundle.edit_uboot(UBOOT, LAP, 5))

    def test_refusals(self):
        good = dict(aura=AURA, dtb=device_tree(), uboot=UBOOT, config_lines=[], lap_id=LAP, partnum=5)
        for change in ({"aura": AURA + device_tree()}, {"aura": b"m1n1"}, {"dtb": device_tree()[:-1]}, {"dtb": b""},
                       {"config_lines": ["display=1\nboot=x"]}, {"lap_id": "pr1-0123abcd;reset"}, {"partnum": 0}):
            with self.assertRaises(Refuse, msg=change):
                bundle.compose_stage2(**{**good, **change})
        with mock.patch.object(bundle, "STAGE2_MAX", 64), self.assertRaisesRegex(Refuse, "At most 16 MB"):
            bundle.compose_stage2(**good)


class MakeTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        top = Path(folder.name)
        env = mock.patch.dict(os.environ, XDG_DATA_HOME=str(top / "data"))
        env.start()
        self.addCleanup(env.stop)
        self.lap = top / LAP
        self.put(self.lap / "build/Image", b"MZ".ljust(0x38, b"\0") + b"ARM\x64Linux version " + RELEASE.encode() + b" (gcc)")
        self.put(self.lap / "build/modules.tar.zst", b"modules")
        self.put(self.lap / "build/board.dtb", device_tree())
        self.built = {"commit": COMMIT, "built_commit": COMMIT, "release": RELEASE, "origin": "ci", "run_url": "https://example.org/1"}
        self.put(self.lap / "build/build.json", json.dumps(self.built).encode())
        self.put(self.lap / "plan.json", json.dumps({"checks": ["health"], "source": {
            "repo": "o/r", "pr": 7648, "commit": COMMIT, "title": "t", "base": "1" * 40, "files": ["a.c"]}}).encode())
        self.put(top / "root/testlap-boot", b"#!/usr/bin/python3\n")
        self.put(top / "root/testlap-root", b"#!/usr/bin/python3\n")
        self.put(top / "root/testlap-lap.service", b"[Unit]\n")
        self.put(top / "aura.bin", AURA)
        self.put(top / "u-boot.bin", UBOOT)
        patch = mock.patch.object(bundle, "ROOT_PARTS", top / "root")
        patch.start()
        self.addCleanup(patch.stop)
        self.machine = {"board": "apple,j999", "soc": "apple,t6099", "boot": {"partnum": 5},
                        "loader": {"aura": str(top / "aura.bin"), "uboot": str(top / "u-boot.bin"), "config_lines": []},
                        "normal": {"release": "7.4.0-normal", "cmdline": "root=UUID=1 quiet"}}

    def put(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def make(self):
        return bundle.make(self.lap, self.machine, 300)

    def refused(self, words):
        with self.assertRaisesRegex(Refuse, words):
            self.make()
        self.assertFalse((self.lap / "bundle").exists())

    def test_the_manifest_covers_every_file(self):
        digest = self.make()
        made = self.lap / "bundle"
        self.assertEqual(digest, sha256(made / "lap.json"))
        data = json.loads((made / "lap.json").read_bytes())
        on_disk = {str(p.relative_to(made)): sha256(p) for p in made.rglob("*") if p.is_file() and p.name != "lap.json"}
        self.assertEqual(data["files"], on_disk)
        self.assertLessEqual({"Image", "modules.tar.zst", "stage2.bin", "cmdline", "testlap-boot",
                              "units/testlap-lap.service", "testlap/common.py"}, set(on_disk))
        self.assertEqual((data["id"], data["limit"], data["release"], data["checks"]), (LAP, 300, RELEASE, ["health"]))
        self.assertEqual((data["source"]["commit"], data["source"]["origin"]), (COMMIT, "ci"))
        self.assertEqual((made / "cmdline").read_text(), "root=UUID=1 quiet panic=10 watchdog.open_timeout=180\n")

    def test_local_approval_and_stay_survive_into_the_boot_manifest(self):
        local = self.lap.with_name("rev-" + COMMIT[:8])
        self.lap.rename(local)
        plan = local / "plan.json"
        plan.unlink()
        found = dict(repo=None, pr=None, commit=COMMIT, title="Local test", base=None, files=["drivers/gpu/foo.c"])
        self.put(local / "build/build.json", json.dumps({**self.built, "origin": "local", "run_url": None}).encode())
        argv = ["rev", "HEAD", "--full", "--stay", "--source", str(local.parent), "--approve"]
        with (mock.patch.object(cli.machine, "load", return_value=self.machine),
              mock.patch.object(cli.source, "resolve_local", return_value=found),
              mock.patch.object(cli.source, "pick_dtb", return_value=local / "build/board.dtb"),
              mock.patch.object(cli, "lap_dir", side_effect=lambda name: local.parent / name),
              mock.patch.object(cli.os, "geteuid", return_value=1000),
              redirect_stdout(io.StringIO())):
            with mock.patch("sys.stderr", new=io.StringIO()):
                self.assertEqual(cli.main(argv + [COMMIT[:8]]), 1)
            self.assertFalse(plan.exists())
            self.assertEqual(cli.main(argv + [COMMIT]), 0)
            manifest = json.loads((local / "bundle/lap.json").read_text())
            self.assertIs(manifest["stay"], True)
            self.assertEqual(manifest["source"]["commit"], COMMIT)
            self.assertEqual(manifest["checks"], ["health"])
            self.assertIn(b"chosen.testlap,lap=rev-0123abcd\n", (local / "bundle/stage2.bin").read_bytes())

    def test_dock_target_only_for_explicit_unattended_trial(self):
        found = dict(json.loads((self.lap / "plan.json").read_text())["source"], state="OPEN", author="a")
        argv = ["pr", "7648", "--approve", COMMIT, "--dock"]
        with (mock.patch.object(cli.machine, "load", return_value=self.machine),
              mock.patch.object(cli.source, "resolve", return_value=found),
              mock.patch.object(cli.source, "pick_dtb"),
              mock.patch.object(cli, "lap_dir", return_value=self.lap),
              mock.patch.object(cli.os, "geteuid", return_value=1000),
              redirect_stdout(io.StringIO()), mock.patch("sys.stderr", new=io.StringIO())):
            with self.assertRaises(SystemExit):
                cli.main(argv + ["--stay"])
            self.assertEqual(cli.main(argv + ["--limit", "100"]), 1)
            original = self.machine["normal"]["cmdline"]
            for extra in (" -- init", " systemd.unit=graphical.target"):
                self.machine["normal"]["cmdline"] = original + extra
                self.assertEqual(cli.main(argv), 1)
            self.machine["normal"]["cmdline"] = original
            self.assertEqual(cli.main(argv), 0)
            data = json.loads((self.lap / "bundle/lap.json").read_text())
            self.assertEqual(data["checks"], ["dock", "health"])
            self.assertFalse(data["stay"])
            self.assertEqual(data["machine"]["normal"]["cmdline"], original)
            self.assertIn("systemd.unit=multi-user.target", (self.lap / "bundle/cmdline").read_text().split())

    def test_local_profiles_and_cache_discovery(self):
        found = dict(json.loads((self.lap / "plan.json").read_text())["source"], state="OPEN", author="a")
        local = dict(found, repo=None, pr=None)
        with (mock.patch.object(cli.machine, "load", return_value=self.machine),
              mock.patch.object(cli.source, "resolve", return_value=found),
              mock.patch.object(cli.source, "resolve_local", return_value=local),
              mock.patch.object(cli.source, "find_build", return_value=None),
              mock.patch.object(cli.source, "pick_dtb"),
              mock.patch.object(cli.os, "geteuid", return_value=1000),
              redirect_stdout(io.StringIO())):
            for command, flags, installed, name, cache in (
                    (["rev", "HEAD"], [], ("ccache", "sccache"), "rev-dist", "sccache"),
                    (["pr", "7648"], [], ("ccache",), "pr7648-dist", "ccache"),
                    (["pr", "7648"], ["--build-here"], (), "pr7648-dist", None),
                    (["rev", "HEAD"], ["--compiler-cache", "none"], ("sccache",), "rev-dist", None),
                    (["rev", "HEAD"], ["--full"], ("sccache",), "rev", "sccache")):
                with self.subTest(command=command, flags=flags), tempfile.TemporaryDirectory() as folder:
                    path = Path(folder)
                    for tool in installed:
                        (path / tool).touch(mode=0o755)
                    with (mock.patch.dict(os.environ, PATH=folder),
                          mock.patch.object(cli, "lap_dir", side_effect=lambda n: path / n),
                          mock.patch.object(cli.source, "build_local", side_effect=self.local_build)):
                        self.assertEqual(cli.main(command + ["--approve", COMMIT] + flags), 0)
                    lap = path / f"{name}-{COMMIT[:8]}"
                    data = json.loads((lap / "bundle/lap.json").read_text())
                    self.assertEqual(data["source"]["fast"], name.endswith("-dist"))
                    self.assertEqual(json.loads((lap / "build/build.json").read_text())["compiler_cache"], cache)

    def local_build(self, lap, commit, *, fast, compiler_cache, **kwargs):
        release = f"7.4.0-testlap-{lap.name}"
        image = (self.lap / "build/Image").read_bytes().replace(RELEASE.encode(), release.encode())
        self.put(lap / "build/Image", image)
        self.put(lap / "build/modules.tar.zst", b"modules")
        self.put(lap / "build/board.dtb", device_tree())
        self.put(lap / "build/build.json", json.dumps({
            **self.built, "commit": commit, "release": release, "origin": "local", "run_url": None,
            "fast": fast, "compiler_cache": compiler_cache}).encode())

    def test_fast_pr_and_ci_builds_of_one_commit_are_separate(self):
        found = dict(json.loads((self.lap / "plan.json").read_text())["source"], state="OPEN", author="a")
        record = self.lap / "build/build.json"
        record.unlink()

        argv = ["pr", "7648", "--approve", COMMIT, "--compiler-cache", "ccache"]
        with (mock.patch.object(cli.machine, "load", return_value=self.machine),
              mock.patch.object(cli.source, "resolve", return_value=found),
              mock.patch.object(cli.source, "pick_dtb"),
              mock.patch.object(cli.source, "find_build", return_value=self.built) as find,
              mock.patch.object(cli.source, "fetch", side_effect=lambda lap, build: record.write_text(json.dumps(build))),
              mock.patch.object(cli.source, "build_local", side_effect=self.local_build),
              mock.patch.object(cli, "lap_dir", side_effect=lambda name: self.lap.parent / name),
              mock.patch.object(cli.os, "geteuid", return_value=1000),
              redirect_stdout(io.StringIO())):
            self.assertEqual(cli.main(argv + ["--fast"]), 0)
            find.assert_not_called()
            dist = self.lap.with_name("pr7648-dist-0123abcd")
            self.assertEqual(json.loads((dist / "build/build.json").read_text())["compiler_cache"], "ccache")
            self.assertEqual(cli.main(argv), 0)
            self.assertEqual(json.loads((self.lap / "bundle/lap.json").read_text())["source"]["origin"], "ci")
            self.assertIs(json.loads((dist / "bundle/lap.json").read_text())["source"]["fast"], True)

    def test_rev_rejects_another_profile_or_commit_before_using_cached_files(self):
        found = dict(repo=None, pr=None, commit=COMMIT, title="Local test", base=None, files=[])
        with (mock.patch.object(cli.machine, "load", return_value=self.machine),
              mock.patch.object(cli.source, "resolve_local", return_value=found),
              mock.patch.object(cli.source, "pick_dtb") as pick,
              mock.patch.object(cli, "lap_dir", side_effect=lambda name: self.lap.parent / name),
              mock.patch.object(cli.os, "geteuid", return_value=1000),
              redirect_stdout(io.StringIO())):
            collision = COMMIT[:8] + "a" * 32
            for name, flags, changes, reason in (
                    ("rev-dist-0123abcd", ["--fast"], {}, "profile"),
                    ("rev-0123abcd", ["--full"], {"fast": True}, "profile"),
                    ("rev-dist-0123abcd", ["--fast"],
                     {"fast": True, "commit": collision, "built_commit": collision}, "commit")):
                lap = self.lap.with_name(name)
                self.put(lap / "build/build.json", json.dumps({**self.built, "origin": "local", **changes}).encode())
                with mock.patch("sys.stderr", new=io.StringIO()) as errors:
                    self.assertEqual(cli.main(["rev", "HEAD", "--approve", COMMIT, "--compiler-cache", "sccache", *flags]), 1)
                self.assertIn(reason, errors.getvalue())
                self.assertFalse((lap / "plan.json").exists())
            pick.assert_not_called()

    def test_result_alone_or_old_ack_does_not_say_desktop_is_ready(self):
        plan = self.lap / "plan.json"
        plan.write_text(json.dumps({**json.loads(plan.read_text()), "stay": True}))
        self.make()
        state = self.lap.parent / "state"
        ack = state / LAP / "staying.json"
        self.put(state / LAP / "results/result.json", b"{}")
        with (mock.patch.object(cli, "RESULTS", state), mock.patch.object(cli, "laps", return_value=[self.lap]),
              mock.patch.object(cli, "running_lap", return_value=LAP)):
            for boot, ready in [(None, False), ("old", False), (Path("/proc/sys/kernel/random/boot_id").read_text().strip(), True)]:
                if boot:
                    self.put(ack, json.dumps({"boot_id": boot}).encode())
                with redirect_stdout(io.StringIO()) as output:
                    cli.status(None)
                self.assertEqual("ready for manual testing" in output.getvalue(), ready)

    def test_prompt_prints_only_after_this_boot_hands_off(self):
        plan = self.lap / "plan.json"
        plan.write_text(json.dumps({**json.loads(plan.read_text()), "stay": True}))
        digest = self.make()
        state = self.lap.parent / "state"
        ack = state / LAP / "staying.json"
        self.put(ack, b'{"boot_id":"previous"}')
        self.put(state / LAP / "results/result.json", b"{}")
        message = "Reconnect A & B <once>; check both screens."
        with (mock.patch.object(cli, "RESULTS", state), mock.patch.object(cli, "lap_dir", return_value=self.lap),
              mock.patch.object(cli, "running_lap", return_value=None) as current,
              mock.patch.object(cli.os, "geteuid", return_value=1000),
              mock.patch("sys.stderr", new=io.StringIO()), redirect_stdout(io.StringIO()) as output):
            self.assertEqual(cli.main(["prompt", LAP, "--message", message]), 0)
            self.assertEqual(sha256(self.lap / "bundle/lap.json"), digest)
            output.seek(0)
            output.truncate()
            current.return_value = LAP
            self.assertEqual(cli.main(["prompt"]), 1)
            self.assertNotIn(message, output.getvalue())
            self.put(ack, json.dumps({"boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip()}).encode())
            self.assertEqual(cli.main(["prompt"]), 0)
            self.assertIn(message, output.getvalue().splitlines())

    def test_missing_desktop_keeps_the_manual_step_in_status(self):
        plan = self.lap / "plan.json"
        plan.write_text(json.dumps({**json.loads(plan.read_text()), "stay": True}))
        self.make()
        state = self.lap.parent / "state"
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        self.put(state / LAP / "staying.json", json.dumps({"boot_id": boot}).encode())
        with (mock.patch.object(cli, "RESULTS", state), mock.patch.object(cli, "lap_dir", return_value=self.lap),
              mock.patch.object(cli, "laps", return_value=[self.lap]), mock.patch.object(cli, "running_lap", return_value=LAP),
              mock.patch.object(cli.os, "geteuid", return_value=1000), mock.patch.dict(os.environ, PATH=""),
              redirect_stdout(io.StringIO())):
            self.assertEqual(cli.main(["prompt", "--message", "Check the speakers."]), 0)
            with redirect_stdout(io.StringIO()) as output:
                cli.status(None)
            self.assertIn("Check the speakers.", output.getvalue())

    def test_unattended_lap_never_accepts_a_manual_prompt(self):
        self.make()
        with (mock.patch.object(cli, "lap_dir", return_value=self.lap), mock.patch.object(cli.os, "geteuid", return_value=1000),
              mock.patch("sys.stderr", new=io.StringIO()) as errors):
            self.assertEqual(cli.main(["prompt", LAP, "--message", "Unplug"]), 1)
            self.assertIn("restarts automatically", errors.getvalue())
            self.assertFalse((self.lap / "manual.txt").exists())

    def test_making_it_again_replaces_it(self):
        first = self.make()
        self.put(self.lap / "bundle/left-over", b"")
        self.assertEqual(self.make(), first)
        self.assertFalse((self.lap / "bundle/left-over").exists())

    def test_another_commit(self):
        for key in ("commit", "built_commit"):
            self.put(self.lap / "build/build.json", json.dumps({**self.built, key: "f" * 40}).encode())
            self.refused("not of the commit you chose")

    def test_a_device_tree_for_another_mac(self):
        self.put(self.lap / "build/board.dtb", device_tree(b"apple,j998\0apple,t6099\0"))
        self.refused("not for this Mac")

    def test_a_kernel_that_is_not_the_named_release(self):
        self.put(self.lap / "build/build.json", json.dumps({**self.built, "release": "7.4.0-testlap"}).encode())
        self.refused("does not call itself")

    def test_releases_that_would_touch_the_normal_system(self):
        for release in ("../../etc", "7.4.0-1-ARCH"):
            self.put(self.lap / "build/build.json", json.dumps({**self.built, "release": release}).encode())
            self.refused("cannot install next to your own")


def program(*sections, align=4096):
    """A minimal 64-bit EFI program: (name, address, contents)."""
    optional = struct.pack("<H22xQI", 0x20b, 0x10000, align).ljust(240, b"\0")
    head = b"MZ".ljust(0x3c, b"\0") + struct.pack("<I", 64) + b"PE\0\0" + struct.pack("<HH12xHH", 0xaa64, len(sections), 240, 0)
    table, body, offset = b"", b"", len(head) + 240 + 40 * len(sections)
    for name, address, data in sections:
        table += struct.pack("<8sIIII16x", name, len(data), address, len(data), offset + len(body))
        body += data
    return head + optional + table + body


class UkiTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.stub, self.out = self.dir / "stub", self.dir / "out"
        self.stub.write_bytes(program((b".text", 0x2000, b"x" * 0x1234)))
        self.parts = {".cmdline": self.dir / "cmdline", ".linux": self.dir / "linux"}
        self.parts[".cmdline"].write_bytes(b"quiet\n")
        self.parts[".linux"].write_bytes(b"k" * 5000)

    def test_sections_follow_the_stub_without_overlap(self):
        argv = []
        made = program((b".cmdline", 0x4000, b"quiet\n"), (b".linux", 0x5000, b"k" * 5000))
        with mock.patch.object(bundle, "run", lambda *a: (argv.extend(map(str, a)), self.out.write_bytes(made))):
            bundle.assemble_uki(self.stub, self.parts, self.out)
        self.assertEqual([a for a in argv if "=0x" in a], [".cmdline=0x14000", ".linux=0x15000"])

    def test_a_section_that_was_cut_short(self):
        made = program((b".cmdline", 0x4000, b"quiet\n"), (b".linux", 0x5000, b"k" * 4096))
        with mock.patch.object(bundle, "run", lambda *a: self.out.write_bytes(made)):
            with self.assertRaisesRegex(Refuse, "did not store .linux"):
                bundle.assemble_uki(self.stub, self.parts, self.out)

    def test_an_unsupported_distribution(self):
        self.assertIsNone(bundle.initramfs_tool(self.dir))
        with mock.patch.object(bundle, "initramfs_tool", return_value=None), \
                self.assertRaisesRegex(Refuse, "cannot make an initramfs on this distribution"):
            bundle.initramfs(RELEASE, self.out)


if __name__ == "__main__":
    unittest.main()
