import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from testlap import machine
from testlap.common import Refuse
from tests.test_bundle import UBOOT

ESP, BOOT = "11111111-aaaa-4bbb-8ccc-000000000004", "11111111-aaaa-4bbb-8ccc-000000000005"
LINUX_DATA = "0fc63daf-8483-4772-8e79-3d69d8477de4"
GIB = 1 << 30


class FakeMac:
    """A root directory that looks like an Aurora Mac: EFI partition 4, ext4 /boot on 5, btrfs / on 6."""

    def __init__(self, path):
        self.root = Path(path)
        self.mounts = []
        self.put("proc/device-tree/model", "Apple Test Mac\0")
        self.put("proc/device-tree/compatible", "apple,j999\0apple,t6099\0apple,arm-platform\0")
        for name, value in {"aurora,efi-system-partition": ESP, "aurora,os-fw-version": "13.5",
                            "aurora,system-fw-version": "26.1", "aurora,aura-stage1-version": "1.0.0b12-gabcdef12",
                            "aurora,aura-stage2-version": "1.0.0b18-gabcdef12",
                            "aurora,boot-security/policy": "off"}.items():
            self.put("proc/device-tree/chosen/" + name, value + "\0")
        self.put("proc/sys/kernel/osrelease", "7.4.0-normal\n")
        self.put("proc/cmdline", "BOOT_IMAGE=/vmlinuz root=UUID=1234 rw quiet initrd=\\initrd.img\n")
        self.put("usr/lib/asahi-boot/m1n1.bin", "aura")
        self.put("usr/lib/asahi-boot/u-boot-nodtb.bin", UBOOT)
        for tool in (machine.STUB, machine.OBJCOPY, machine.ZSTD, "/usr/bin/mkinitcpio"):
            self.put(tool[1:], "")
        self.partition(4, ESP, machine.ESP_TYPE)
        self.partition(5, BOOT, LINUX_DATA)
        self.partition(6, "11111111-aaaa-4bbb-8ccc-000000000006", LINUX_DATA)
        self.mount("/", "0:30", "btrfs", inner="/@")
        self.mount("/boot", "259:5", "ext4")
        self.mount("/boot/efi", "259:4", "vfat")

    def put(self, path, data):
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())

    def partition(self, number, partuuid, kind, disk="nvme0n1", major=259, transport="apple-nvme"):
        folder = f"sys/devices/{disk}/{disk}p{number}"
        self.put(folder + "/uevent", f"DEVTYPE=partition\nPARTN={number}\nPARTUUID={partuuid}\n")
        self.put(f"sys/devices/{disk}/nsid", "1\n")
        self.put(f"sys/devices/{disk}/device/transport", transport + "\n")
        self.put(f"run/udev/data/b{major}:{number}", f"E:ID_FS_TYPE=x\nE:ID_PART_ENTRY_TYPE={kind}\n")
        link = self.root / f"sys/dev/block/{major}:{number}"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(os.path.relpath(self.root / folder, link.parent))

    def mount(self, point, device, fstype, inner="/"):
        self.mounts = [m for m in self.mounts if m[0] != point] + [(point, device, fstype, inner)]
        (self.root / point[1:]).mkdir(parents=True, exist_ok=True)
        self.put("proc/self/mountinfo", "".join(
            f"{n} 1 {d} {i} {p} rw,noatime shared:{n} - {f} /dev/x rw\n"
            for n, (p, d, f, i) in enumerate(self.mounts, 20)))


class MachineTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.mac = FakeMac(folder.name)
        self.free = {}
        real = os.statvfs

        def statvfs(path):
            real(path)
            blocks = self.free.get("/" + str(Path(path).relative_to(self.mac.root)), 10 * GIB) // 4096
            return mock.Mock(f_bavail=blocks, f_frsize=4096)
        patch = mock.patch("os.statvfs", statvfs)
        patch.start()
        self.addCleanup(patch.stop)
        (self.mac.root / "usr/lib/modules").mkdir()

    def detect(self, **kwargs):
        return machine.detect(self.mac.root, **kwargs)

    def refusal(self, words):
        found = machine.problems(self.detect())
        self.assertEqual(len(found), 1, found)
        self.assertIn(words, found[0])

    def test_a_ready_mac(self):
        profile = self.detect()
        self.assertEqual(machine.problems(profile), [])
        self.assertEqual((profile["board"], profile["soc"], profile["os_firmware"]), ("apple,j999", "apple,t6099", "13.5"))
        self.assertEqual((profile["esp"]["mount"], profile["esp"]["partuuid"], profile["esp"]["partnum"]), ("/boot/efi", ESP, 4))
        self.assertEqual((profile["boot"]["partuuid"], profile["boot"]["partnum"], profile["boot"]["fstype"]), (BOOT, 5, "ext4"))
        # A boot menu's own words would make the test kernel look for files that are not there.
        self.assertEqual(profile["normal"], {"release": "7.4.0-normal", "cmdline": "root=UUID=1234 rw quiet"})

    def test_the_efi_partition_is_the_one_aura_starts_from(self):
        other = "22222222-aaaa-4bbb-8ccc-000000000007"
        self.mac.partition(7, other, machine.ESP_TYPE)
        self.mac.mount("/mnt/other install", "259:7", "vfat")
        self.assertEqual(self.detect()["esp"]["partnum"], 4)
        self.mac.put("proc/device-tree/chosen/aurora,efi-system-partition", other.upper() + "\0")
        self.assertEqual(self.detect()["esp"]["partnum"], 7)

    def test_an_unnamed_efi_partition_is_not_guessed(self):
        (self.mac.root / "proc/device-tree/chosen/aurora,efi-system-partition").unlink()
        self.assertEqual(self.detect()["esp"]["partnum"], 4)
        self.mac.partition(7, "22222222-aaaa-4bbb-8ccc-000000000007", machine.ESP_TYPE)
        self.mac.mount("/mnt/other", "259:7", "vfat")
        self.assertIsNone(self.detect()["esp"])

    def test_other_disks_are_refused(self):
        self.mac.partition(5, BOOT, LINUX_DATA, disk="sda", major=8, transport="usb")
        self.mac.mount("/boot", "8:5", "ext4")
        self.refusal("/boot is not on the Mac's own disk")

    def test_boot_that_uboot_cannot_read(self):
        self.mac.mount("/boot", "259:5", "xfs")
        self.refusal("/boot uses xfs")

    def test_boot_inside_the_system_disk(self):
        self.mac.mounts = [m for m in self.mac.mounts if m[0] != "/boot"]
        self.mac.mount("/boot/efi", "259:4", "vfat")
        self.refusal("/boot is not a partition of its own")

    def test_boot_on_the_efi_partition_needs_room_for_both(self):
        self.mac.mounts = [m for m in self.mac.mounts if not m[0].startswith("/boot")]
        self.mac.mount("/boot", "259:4", "vfat")
        self.assertEqual(machine.problems(self.detect()), [])
        self.free["/boot"] = machine.BOOT_ROOM
        self.refusal("/boot has 160 MB free")

    def test_too_little_room(self):
        for place, room in (("/boot/efi", machine.ESP_ROOM), ("/boot", machine.BOOT_ROOM),
                            ("/usr/lib/modules", machine.MODULES_ROOM)):
            self.free = {place: room}
            self.assertEqual(machine.problems(self.detect()), [])
            self.free = {place: room - 4096}
            self.refusal("MB free")

    def test_not_apple_silicon(self):
        self.mac.put("proc/device-tree/compatible", "acme,board\0acme,soc\0")
        self.refusal("not an Apple silicon Mac")

    def test_boot_security(self):
        policy = "proc/device-tree/chosen/aurora,boot-security/policy"
        self.mac.put(policy, "enforce\0")
        self.refusal("Boot security is on")
        (self.mac.root / policy).unlink()
        self.refusal("does not say whether boot security is on")

    def test_first_stages_that_ignore_aura_try(self):
        stage1 = "proc/device-tree/chosen/aurora,aura-stage1-version"
        for version, good in {"1.0.0b3": False, "1.0.0b4": True, "v1.0.0b18-3-gabcdef1-dirty": True, "1.0.0": True,
                              "v1.6.1-dirty": False, "dev-abcdef12": False, "": False}.items():
            self.mac.put(stage1, version + "\0")
            self.assertEqual(self.detect()["loader"]["takes_trials"], good, version)
        self.refusal("version unknown")
        # A Mac that started from a trial has shown that it can.
        self.mac.put("proc/device-tree/chosen/aurora,trial", "m1n1/mine.bin\0")
        self.assertEqual(machine.problems(self.detect()), [])

    def chain(self, selector="m1n1/boot.bin", fallback="m1n1/example-stock.bin", flag="aurora,example-selector"):
        self.mac.put("proc/device-tree/chosen/aurora,aura-stage1-version", "v1.6.1-dirty\0")
        self.mac.put("proc/device-tree/chosen/" + flag, "1\0")
        image = f"reader\nchosen.{flag}=1\nchainload={ESP};{fallback}\n".encode()
        self.mac.put("boot/efi/" + selector, image)
        self.mac.put("boot/efi/" + fallback, b"daily")
        pins = {"schema": 1, "esp": ESP, "flag": flag, "selector": selector, "fallback": fallback,
                "selector_sha256": hashlib.sha256(image).hexdigest(),
                "fallback_sha256": hashlib.sha256(b"daily").hexdigest()}
        self.descriptor = self.mac.root / "etc/testlap/chainloader.json"
        self.mac.put(self.descriptor, json.dumps(pins))
        self.descriptor.parent.chmod(0o755)
        self.descriptor.chmod(0o644)
        return pins

    def test_stock_stage_needs_owner_pins_and_a_live_flag_on_this_esp(self):
        pins = self.chain()
        self.assertEqual(machine.problems(self.detect()), [])
        self.descriptor.unlink()
        self.assertFalse(self.detect()["loader"]["takes_trials"])
        self.mac.put(self.descriptor, json.dumps({**pins, "esp": BOOT}))
        self.descriptor.chmod(0o644)
        self.assertFalse(self.detect()["loader"]["takes_trials"])
        self.mac.put(self.descriptor, json.dumps(pins))
        flag = self.mac.root / "proc/device-tree/chosen" / pins["flag"]
        flag.unlink()
        self.assertFalse(self.detect()["loader"]["takes_trials"])
        self.mac.put(flag, "0\0")
        self.assertFalse(self.detect()["loader"]["takes_trials"])

    def test_only_a_protected_regular_descriptor_is_trusted(self):
        self.chain()
        for mode in (0o664, 0o646):
            self.descriptor.chmod(mode)
            self.assertFalse(self.detect()["loader"]["takes_trials"])
        self.descriptor.chmod(0o644)
        other_owner = mock.Mock(st_uid=os.geteuid() + 1, st_mode=self.descriptor.stat().st_mode)
        with mock.patch("os.fstat", return_value=other_owner):
            self.assertFalse(self.detect()["loader"]["takes_trials"])
        self.descriptor.parent.chmod(0o775)
        self.assertFalse(self.detect()["loader"]["takes_trials"])
        self.descriptor.parent.chmod(0o755)
        moved = self.descriptor.rename(self.descriptor.with_suffix(".other"))
        self.descriptor.symlink_to(moved)
        self.assertFalse(self.detect()["loader"]["takes_trials"])

    def test_invalid_descriptors_fail_closed_without_overriding_direct_evidence(self):
        pins = self.chain()
        for bad in ("{", b"\xff", "[]", "null", "{}", '{"schema":1,' + json.dumps(pins)[1:],
                    json.dumps({**pins, "extra": 1}), json.dumps({**pins, "schema": True}),
                    json.dumps({**pins, "schema": 2}), json.dumps({**pins, "flag": []}),
                    json.dumps({**pins, "selector_sha256": pins["selector_sha256"].upper()})):
            self.mac.put(self.descriptor, bad)
            self.assertFalse(self.detect()["loader"]["takes_trials"], bad)
        self.mac.put("proc/device-tree/chosen/aurora,trial", "some/trial.bin\0")
        self.assertTrue(self.detect()["loader"]["takes_trials"])
        (self.mac.root / "proc/device-tree/chosen/aurora,trial").unlink()
        self.mac.put("proc/device-tree/chosen/aurora,aura-stage1-version", "1.0.0b12\0")
        self.assertTrue(self.detect()["loader"]["takes_trials"])

    def test_chain_paths_are_portable_separate_and_confined_to_the_esp(self):
        pins = self.chain("loader/first.bin", "daily/start.bin", "aurora,portable")
        self.assertEqual(machine.problems(self.detect()), [])
        for name in (pins["selector"], pins["fallback"]):
            self.assertFalse(self.detect(trial_path=name.upper())["loader"]["takes_trials"])
        for selector in ("../efi/loader/first.bin", "loader/./first.bin", "loader//first.bin"):
            self.mac.put(self.descriptor, json.dumps({**pins, "selector": selector}))
            self.assertFalse(self.detect()["loader"]["takes_trials"], selector)
        self.mac.put(self.descriptor, json.dumps(pins))
        image = self.mac.root / "boot/efi" / pins["selector"]
        moved = image.rename(self.mac.root / "outside.bin")
        image.symlink_to(moved)
        self.assertFalse(self.detect()["loader"]["takes_trials"])
        for changes in ({"fallback": "m1n1/../daily/start.bin"}, {"fallback": "daily/bad;name"},
                        {"flag": "aurora,bad/name"}, {"flag": "aurora,bad\nchosen.other"}):
            self.chain(**changes)
            self.assertFalse(self.detect()["loader"]["takes_trials"], changes)

    def test_both_complete_images_must_match_the_pins(self):
        pins = self.chain()
        for name in (pins["selector"], pins["fallback"]):
            path = self.mac.root / "boot/efi" / name
            good = path.read_bytes()
            path.unlink()
            self.assertFalse(self.detect()["loader"]["takes_trials"])
            path.write_bytes(b"X" + good[1:])
            self.assertFalse(self.detect()["loader"]["takes_trials"])
            path.write_bytes(good)
        path.write_bytes(b"")
        self.mac.put(self.descriptor, json.dumps({**pins, "fallback_sha256": hashlib.sha256(b"").hexdigest()}))
        self.assertFalse(self.detect()["loader"]["takes_trials"])

    def test_even_a_pinned_selector_must_end_in_the_exact_chainload(self):
        pins = self.chain()
        path = self.mac.root / "boot/efi" / pins["selector"]
        good = path.read_bytes()
        for bad in (good + b"x", good[:-1], good.replace(ESP.encode(), BOOT.encode()),
                    good.replace(b"=1\n", b"=0\n"), good.replace(b"example-stock", b"some-other")):
            path.write_bytes(bad)
            self.mac.put(self.descriptor, json.dumps({**pins, "selector_sha256": hashlib.sha256(bad).hexdigest()}))
            self.assertFalse(self.detect()["loader"]["takes_trials"], bad)

    def test_missing_files_and_tools(self):
        for path, words in (("usr/lib/asahi-boot/m1n1.bin", "Aura's boot file"), ("usr/lib/asahi-boot/u-boot-nodtb.bin", "U-Boot file"),
                            (machine.STUB[1:], "EFI stub"), (machine.OBJCOPY[1:], "binutils"), (machine.ZSTD[1:], "zstd"),
                            ("usr/bin/mkinitcpio", "initramfs")):
            data = (self.mac.root / path).read_bytes()
            (self.mac.root / path).unlink()
            self.refusal(words)
            self.mac.put(path, data)

    def test_a_uboot_testlap_cannot_edit(self):
        self.mac.put("usr/lib/asahi-boot/u-boot-nodtb.bin", UBOOT.replace(b"bootflow scan -b", b"run my_own_start"))
        self.refusal("start command is not the usual one")

    def test_a_running_lap(self):
        self.mac.put("proc/device-tree/chosen/testlap,lap", "pr7-abcdef12\0")
        self.refusal("in the middle of a lap (pr7-abcdef12)")

    def test_loader_files_follow_the_updater(self):
        self.mac.put("usr/lib/aurora-boot/aura.bin", "newer")
        self.mac.put("opt/u-boot.bin", UBOOT)
        self.mac.put("etc/default/update-m1n1", "# note\nU_BOOT=/opt/u-boot.bin\nM1N1=$(find /)\n")
        loader = self.detect()["loader"]
        self.assertEqual((loader["aura"], loader["uboot"]), ("/usr/lib/aurora-boot/aura.bin", "/opt/u-boot.bin"))
        self.assertEqual(self.detect(aura="/usr/lib/asahi-boot/m1n1.bin")["loader"]["aura"], "/usr/lib/asahi-boot/m1n1.bin")
        self.assertIsNone(self.detect(aura="/no/such/file")["loader"]["aura"])

    def test_config_lines_are_those_the_updater_keeps(self):
        self.mac.put("etc/m1n1.conf", "# comment\n\n  chosen.aurora,show-notch=1  \ndisplay=2560x1440\nmitigations=off\nchainload=x\nchosen.x\n")
        self.assertEqual(self.detect()["loader"]["config_lines"], ["chosen.aurora,show-notch=1", "display=2560x1440", "mitigations=off"])

    def test_trial_path(self):
        self.assertEqual(self.detect(trial_path="m1n1/mine-try.bin")["trial_path"], "m1n1/mine-try.bin")
        for bad in ("m1n1/BOOT.bin", "aurora/stage2.bin", "/m1n1/x.bin", "m1n1/../x.bin", "m1n1/a b.bin", "a;b", "a\nb", "a" * 128):
            with self.assertRaises(Refuse, msg=bad):
                self.detect(trial_path=bad)

    def test_save_and_load(self):
        with mock.patch.dict(os.environ, XDG_DATA_HOME=str(self.mac.root / "state")):
            with self.assertRaisesRegex(Refuse, "testlap onboard"):
                machine.load()
            profile = self.detect()
            machine.save(profile)
            self.assertEqual(machine.load(), profile)
            machine.save({**profile, "schema": 0})
            with self.assertRaisesRegex(Refuse, "another Testlap version"):
                machine.load()


if __name__ == "__main__":
    unittest.main()
