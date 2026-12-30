"""Promoting a running --stay lap must not trust stale handoffs or rebuild the trial kernel."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from testlap import bundle, cli, common, promotion
from tests.test_bundle import AURA, COMMIT, LAP, RELEASE, UBOOT, device_tree, program

BOOT = "01234567-89ab-cdef-0123-456789abcdef"
NORMAL = "root=UUID=1 rw rootflags=subvol=@ quiet"
DTB = device_tree()
COMPATIBLE = DTB[8:]
BOARD, SOC = COMPATIBLE.decode().split("\0")[:2]


def uki(cmdline, initrd=b"measured initrd"):
    return program((b".text", 0x1000, b"stub"), (b".uname", 0x2000, RELEASE.encode()),
                   (b".cmdline", 0x3000, cmdline), (b".linux", 0x4000, b"kernel"), (b".initrd", 0x5000, initrd))


class Promotion(unittest.TestCase):
    def put(self, path, contents):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, XDG_DATA_HOME=str(self.root / "data")))
        self.enterContext(mock.patch.object(promotion, "ROOT", self.root))
        self.enterContext(mock.patch.object(cli, "RESULTS", self.root / "var/lib/testlap"))
        self.enterContext(mock.patch.object(os, "geteuid", return_value=1000))
        self.authorize = self.enterContext(mock.patch.object(cli, "as_root"))
        self.manager = self.enterContext(mock.patch.object(promotion.subprocess, "run"))
        self.copy = self.enterContext(mock.patch.object(promotion, "run", side_effect=self.update_cmdline))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.errors = self.enterContext(redirect_stderr(io.StringIO()))
        self.local = common.lap_dir(LAP)
        self.lib = self.root / "usr/local/lib/testlap" / LAP
        self.state = cli.RESULTS / LAP
        self.efi = self.root / f"boot/testlap-{LAP}.efi"
        self.stage = self.state / "stage2.bin"
        self.manager_path = self.root / "trusted manager"
        self.manager_path.touch(mode=0o700)
        self.argv = ["promote", LAP, "--manager", str(self.manager_path), "--name", "my-daily-kernel"]
        self.put(self.root / "proc/device-tree/chosen/testlap,lap", LAP.encode() + b"\0")
        self.put(self.root / "proc/device-tree/compatible", COMPATIBLE)
        self.put(self.root / "proc/sys/kernel/osrelease", RELEASE.encode() + b"\n")
        self.put(self.root / "proc/sys/kernel/random/boot_id", BOOT.encode() + b"\n")
        self.put(self.root / "usr/lib/modules" / RELEASE / "modules.dep", b"module")
        self.put(self.local / "build/board.dtb", DTB)
        self.put(self.lib / "testlap-boot", b"alarm")
        self.put(self.stage, bundle.compose_stage2(AURA, DTB, UBOOT, [], LAP, 5))
        self.data = {"schema": 1, "id": LAP, "release": RELEASE, "source": {"commit": COMMIT},
                     "stay": True, "checks": ["health"], "machine": {
                         "board": BOARD, "soc": SOC, "loader": {"config_lines": []},
                         "trial_path": "m1n1/testlap.bin", "esp": {"partuuid": "efi"}},
                     "files": {"stage2.bin": common.sha256(self.stage), "testlap-boot": common.sha256(self.lib / "testlap-boot"),
                               "Image": hashlib.sha256(b"kernel").hexdigest()}}
        self.install(NORMAL)
        (self.state / "started").touch()
        common.write_json(self.state / "staying.json", {"boot_id": BOOT})
        common.write_json(self.state / "reached.json", {"boot_id": BOOT, "release": RELEASE})
        common.write_json(self.state / "returned.json", {"boot_id": "previous", "restored_boot_id": BOOT,
                                                         "esp": "efi", "trial_path": "m1n1/testlap.bin"})
        self.result = {"schema": 1, "id": LAP, "commit": COMMIT, "release": RELEASE, "identity": "ok",
                       "reached_linux": True, "finished": "now", "ended_by": "checks",
                       "checks": [{"name": "health", "title": "Health", "status": "fail"}]}
        common.write_json(self.state / "results/result.json", self.result)

    def install(self, normal):
        trial = f"{normal} panic=10 watchdog.open_timeout=180\n".encode()
        self.put(self.root / "proc/cmdline", trial)
        self.put(self.efi, uki(trial))
        self.data["machine"]["normal"] = {"cmdline": normal}
        self.data["files"]["cmdline"] = hashlib.sha256(trial).hexdigest()
        common.write_json(self.local / "bundle/lap.json", self.data)
        common.write_json(self.lib / "lap.json", self.data)
        self.note = {"complete": True, "manifest": common.sha256(self.lib / "lap.json"),
                     "release": RELEASE, "uki": common.sha256(self.efi)}
        common.write_json(self.state / "install.json", self.note)

    def update_cmdline(self, objcopy, preserve, update, section, trial, daily):
        self.assertEqual((preserve, update, section, trial), ("-p", "--update-section", f".cmdline={daily.parent / 'cmdline'}", self.efi))
        daily.write_bytes(uki((daily.parent / "cmdline").read_bytes()))

    def refused(self, argv=None):
        self.assertEqual(cli.main(argv or self.argv), 1)
        self.manager.assert_not_called()
        self.authorize.assert_not_called()

    def test_check_offers_measured_files_then_cleans_up_even_with_failed_health(self):
        def inspect(command, check):
            nonlocal candidate
            candidate = command[2]
            self.assertEqual(command, [self.manager_path, "--candidate", candidate, "--name", "my-daily-kernel", "--check"])
            self.assertTrue(candidate.is_absolute())
            self.assertEqual(candidate.stat().st_mode & 0o777, 0o700)
            self.assertIn("FAILED", self.output.getvalue())
            self.assertEqual((candidate / "board.dtb").read_bytes(), DTB)
            self.assertEqual((candidate / "aura.bin").read_bytes(), AURA)
            daily = (NORMAL + "\n").encode()
            self.assertEqual((candidate / "cmdline").read_bytes(), daily)
            self.assertEqual((candidate / "daily.efi").read_bytes(), uki(daily))
            self.assertEqual(common.read_json(candidate / "promotion.json"), {
                "schema": 1, "lap": LAP, "commit": COMMIT, "release": RELEASE, "boot_id": BOOT, "board": BOARD,
                "manifest": self.note["manifest"], "trial_uki": self.note["uki"], "stage2": common.sha256(self.stage),
                "dtb": common.sha256(candidate / "board.dtb"), "image": self.data["files"]["Image"],
                "cmdline": common.sha256(candidate / "cmdline"), "uki": common.sha256(candidate / "daily.efi")})

        candidate = None
        self.manager.side_effect = inspect
        self.assertEqual(cli.main(self.argv + ["--check"]), 0, self.errors.getvalue())
        self.assertFalse(candidate.exists())
        self.assertEqual(common.sha256(self.efi), self.note["uki"])
        self.authorize.assert_not_called()

    def test_requires_explicit_executable_and_valid_name(self):
        with self.assertRaises(SystemExit):
            cli.main(["promote", LAP, "--name", "my-daily-kernel"])
        self.refused(["promote", LAP, "--manager", "promote", "--name", "my-daily-kernel"])
        self.refused(self.argv[:-1] + [""])
        self.manager_path.chmod(0o600)
        self.refused()

    def test_rejects_stale_or_unfinished_handoff(self):
        for receipt, field in (("staying", "boot_id"), ("reached", "boot_id"), ("returned", "restored_boot_id")):
            path = self.state / f"{receipt}.json"
            saved = common.read_json(path)
            common.write_json(path, {**saved, field: "old"})
            self.refused()
            common.write_json(path, saved)
        for change in ({"commit": "f" * 40}, {"ended_by": "limit"}, {"finished": None},
                       {"checks": [{"name": "health", "status": "fail", "facts": {"check_error": True}}]}):
            common.write_json(self.state / "results/result.json", {**self.result, **change})
            self.refused()

    def test_rejects_successor_or_other_armed_lap(self):
        other = "rev-12345678"
        queue = self.state / "queue.json"
        common.write_json(queue, {"order": [LAP, other], "index": 0, "next": other})
        self.refused()
        queue.unlink()
        common.write_json(cli.RESULTS / other / "pending.json", {})
        self.refused()

    def test_never_promotes_unsafe_saved_normal_arguments(self):
        for arg in ("panic=1", "watchdog.open_timeout=20", "watchdog.open-timeout=20", "console=ttyS0",
                    "systemd.unit=multi-user.target", "testlap,lap=other", "-- init"):
            self.install(f"{NORMAL} {arg}")
            self.refused()

    def test_rejects_noninteractive_lap_and_unsupported_loader(self):
        self.data["stay"] = False
        self.install(NORMAL)
        self.refused()
        self.data["stay"] = True
        self.data["machine"]["loader"]["config_lines"] = ["display=1920x1080"]
        self.install(NORMAL)
        self.refused()

    def test_rejects_modified_inputs(self):
        for path in (self.root / "proc/cmdline", self.root / "proc/device-tree/chosen/testlap,lap",
                     self.lib / "lap.json", self.lib / "testlap-boot", self.local / "build/board.dtb", self.stage, self.efi):
            with self.subTest(path=path):
                saved = path.read_bytes()
                path.write_bytes(saved + b"x")
                self.refused()
                path.write_bytes(saved)

    def test_only_zero_fill_is_allowed_after_the_daily_command_line(self):
        daily = (NORMAL + "\n").encode()
        self.copy.side_effect = lambda *args: args[-1].write_bytes(uki(daily + b"\0" * 35))
        self.assertEqual(cli.main(self.argv + ["--check"]), 0, self.errors.getvalue())
        self.manager.reset_mock()
        self.copy.side_effect = lambda *args: args[-1].write_bytes(uki(daily + b"\0watchdog.open_timeout=180"))
        self.refused()

    def test_refuses_changed_initrd_after_objcopy(self):
        self.copy.side_effect = lambda *args: args[-1].write_bytes(uki((NORMAL + "\n").encode(), b"another initrd"))
        self.refused()
        self.assertIn("objcopy", self.errors.getvalue())

    def test_daily_release_is_neither_offered_for_removal_nor_removed(self):
        common.write_json(self.state / "promoted.json", {"schema": 1, "release": RELEASE, "commit": COMMIT,
                                                        "manifest": self.note["manifest"], "uki": "a" * 64})
        with mock.patch.object(cli.report, "text", return_value="result"):
            self.assertEqual(cli.main(["report", LAP]), 0)
        self.assertNotIn("testlap remove", self.output.getvalue())
        self.assertIn("daily kernel", self.output.getvalue())
        self.refused(["remove", LAP])
