import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import types
import unittest
from unittest import mock

from testlap import checks
from testlap.checks import Result, bluetooth_sleep, health, ssd_idle


class FakeCtx(checks.Ctx):
    """A Mac made of files, with canned command output."""

    def __init__(self, root, commands=None, baseline=None):
        super().__init__({}, {}, root / "out", root, baseline, lambda text: None)
        self.commands = commands or {}
        self.out.mkdir(exist_ok=True)

    def sh(self, argv, timeout=20):
        answer = self.commands.get(" ".join(map(str, argv)), "")
        return subprocess.CompletedProcess(argv, 0, answer, "")


class FakeRoot(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)

    def put(self, path, content=""):
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content) if isinstance(content, bytes) else path.write_text(content + "\n")
        return path

    def link(self, path, target):
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        (self.root / target).mkdir(parents=True, exist_ok=True)
        path.symlink_to(self.root / target)


JOURNAL = "journalctl -k -b 0 --no-pager -q -o cat"


def kernel_log(errors=(), others=("Booting Linux",)):
    errors = list(errors)
    return {JOURNAL: "\n".join([*others, *errors]), JOURNAL + " -p err": "\n".join(errors)}


class Health(FakeRoot):
    def setUp(self):
        super().setUp()
        soc = "sys/devices/platform/soc"
        self.link("sys/class/net/wlan0", f"{soc}/wifi/net/wlan0")
        self.put(f"{soc}/wifi/net/wlan0/phy80211/name", "phy0")
        self.link("sys/class/drm/renderD128", f"{soc}/gpu/drm/renderD128")
        self.link("sys/class/net/wlan1", "sys/devices/platform/usb1/1-1/net/wlan1")    # a USB stick
        self.put("sys/devices/platform/usb1/1-1/net/wlan1/phy80211/name", "phy1")
        self.put("sys/devices/system/cpu/online", "0-3")
        patch = mock.patch.object(health, "SLOW_DEVICES", 0)
        patch.start()
        self.addCleanup(patch.stop)

    def before(self, commands=None):
        return health.baseline(FakeCtx(self.root, commands or kernel_log()))

    def after(self, before, commands=None):
        return health.run(FakeCtx(self.root, commands or kernel_log(), before))

    def test_unchanged_mac_passes_and_names_what_neither_kernel_has(self):
        result = self.after(self.before())
        self.assertEqual(result.status, "pass", result.summary)
        self.assertIn("On neither kernel:", result.summary)
        self.assertIn("battery", result.summary)
        self.assertNotIn("Wi-Fi", result.summary)

    def test_device_lost_only_on_the_lap_fails(self):
        before = self.before()
        (self.root / "sys/class/net/wlan0").unlink()
        result = self.after(before)
        self.assertEqual(result.status, "fail")
        self.assertIn("Wi-Fi (0 of 1)", result.summary)

    def test_fewer_cores_fail(self):
        before = self.before()
        self.put("sys/devices/system/cpu/online", "0,2-3")
        self.assertIn("processor cores (3 of 4)", self.after(before).summary)

    def test_unplugged_usb_device_is_not_a_loss(self):
        before = self.before()
        (self.root / "sys/class/net/wlan1").unlink()
        self.assertEqual(self.after(before).status, "pass")

    def test_slow_device_is_waited_for(self):
        before = self.before()
        wifi = self.root / "sys/class/net/wlan0"
        target = wifi.readlink()
        wifi.unlink()
        with mock.patch.object(health, "SLOW_DEVICES", 5), \
                mock.patch.object(health.time, "sleep", lambda s: wifi.symlink_to(target)):
            self.assertEqual(self.after(before).status, "pass")

    def test_same_error_with_other_numbers_is_not_new(self):
        before = self.before(kernel_log(["nvme 34bcc0000.nvme: timeout at 0xffff8000 after 31 ms, tag 7"]))
        result = self.after(before, kernel_log(["nvme 34bcc0000.nvme: timeout at 0xffff9abc after 2 ms, tag 11"]))
        self.assertEqual(result.status, "pass", result.summary)

    def test_repeated_errors_are_stored_once(self):
        lines = [f"apple-dcp: no announce on channel {n}" for n in range(900)] + ["nvme: lost"]
        self.assertEqual(self.before(kernel_log(lines))["errors"], [lines[899], "nvme: lost"])

    def test_errors_of_earlier_boots_count_as_known_only_for_the_same_kernel(self):
        self.put("proc/sys/kernel/osrelease", "7.3-normal")
        commands = kernel_log()
        for boot, release, error in ((-1, "7.4-other", "nvme: lost"), (-2, "7.3-normal", "dcp: resume error -22")):
            earlier = JOURNAL.replace("-b 0", f"-b {boot}")
            commands |= {earlier: f"Linux version {release} (gcc)\n{error}", earlier + " -p err": error}
        before = self.before(commands)
        self.assertEqual(self.after(before, kernel_log(["dcp: resume error -22"])).status, "pass")
        self.assertEqual(self.after(before, kernel_log(["nvme: lost"])).status, "inconclusive")

    def test_new_error_is_reported_and_saved_but_not_quoted(self):
        self.put("sys/module/nvme_apple/refcnt", "1")
        result = self.after(self.before(), kernel_log(["nvme-apple x: lost contact with SomeName"]))
        self.assertEqual(result.status, "inconclusive")
        self.assertIn("1 error from nvme-apple", result.summary)
        self.assertNotIn("SomeName", result.summary)
        self.assertIn("SomeName", (self.root / "out/kernel-new-errors.txt").read_text())

    def test_new_warning_fails_and_an_old_one_on_another_cpu_does_not(self):
        old = "WARNING: drivers/a.c:12 at one+0x4/0x80, CPU#3: kworker/3:1/88"
        before = self.before(kernel_log(others=["Booting", old]))
        again = old.replace("CPU#3: kworker/3:1/88", "CPU#0: swapper/0/1")
        self.assertEqual(self.after(before, kernel_log(others=["Booting", again])).status, "pass")
        other = "WARNING: drivers/b.c:9 at two+0x4/0x80, CPU#3: kworker/3:1/88"
        self.assertEqual(self.after(before, kernel_log(others=["Booting", again, other])).status, "fail")

    def test_unreadable_normal_log_never_blames_the_new_kernel(self):
        result = self.after(self.before({"none": ""}), kernel_log(["usb 1-1: error -110"]))
        self.assertEqual(result.status, "inconclusive")
        self.assertIn("may not be new", result.summary)

    def test_only_newly_failed_services_count(self):
        units = "systemctl --failed --no-legend --plain"
        before = self.before({**kernel_log(), units: "old.service loaded failed failed Old\n"})
        lap = {**kernel_log(), units: "old.service loaded failed failed Old\nsession-1.scope loaded failed failed S\n"}
        self.assertEqual(self.after(before, lap).status, "pass")
        lap[units] += "iwd.service loaded failed failed Wireless\n"
        result = self.after(before, lap)
        self.assertEqual(result.status, "fail")
        self.assertIn("iwd.service", result.summary)

    def test_without_a_baseline_it_never_passes(self):
        self.assertEqual(self.after(None).status, "inconclusive")


def fake_check(name, run, paths=("x",), seconds=1):
    return types.SimpleNamespace(NAME=name, TITLE=name.title(), PATHS=paths, SECONDS=seconds,
                                 available=lambda ctx: None, run=run)


class RunAll(FakeRoot):
    def run_all(self, *modules, deadline=60):
        self.log = []
        with mock.patch.object(checks, "modules", lambda: {m.NAME: m for m in modules}), mock.patch.object(checks, "GRACE", 1):
            return checks.run_all([m.NAME for m in modules], {}, {}, self.root, self.root, None,
                                  time.monotonic() + deadline, self.log.append)

    def test_hanging_and_crashing_checks_do_not_stop_the_others(self):
        def hang(ctx):
            try:
                time.sleep(60)
            finally:
                (self.root / "put-back").write_text("")

        good = lambda ctx: Result("pass", "fine", {"n": 1})
        found = self.run_all(fake_check("hang", hang), fake_check("crash", lambda ctx: Path("/home/me/x/y").read_text()),
                             fake_check("dies", lambda ctx: os._exit(3)), fake_check("good", good))
        self.assertEqual([c["status"] for c in found], ["inconclusive"] * 3 + ["pass"])
        self.assertTrue(all(c["facts"]["check_error"] for c in found[:3]))
        self.assertIn("did not finish in 1 s", found[0]["summary"])
        self.assertTrue((self.root / "put-back").exists())
        self.assertIn("FileNotFoundError", found[1]["summary"])
        self.assertNotIn("/home/me", found[1]["summary"])
        self.assertEqual(found[3]["facts"], {"n": 1})

    def test_check_that_ignores_the_stop_signal_is_killed_with_its_children(self):
        def stubborn(ctx):
            child = subprocess.Popen(["sleep", "60"])
            (self.root / "child").write_text(str(child.pid))
            while True:
                try:
                    time.sleep(60)
                except BaseException:
                    pass

        self.assertEqual(self.run_all(fake_check("stubborn", stubborn))[0]["status"], "inconclusive")
        stat = Path(f"/proc/{(self.root / 'child').read_text()}/stat")
        self.assertTrue(not stat.exists() or ") Z " in stat.read_text())

    def test_check_that_does_not_fit_is_skipped_and_the_general_one_still_runs_last(self):
        note = lambda name: lambda ctx: (ctx.log(name), Result("pass", name))[1]
        found = self.run_all(fake_check("health", note("health ran"), paths=()), fake_check("long", note("long ran"), seconds=50),
                             fake_check("short", note("short ran")), deadline=10)
        self.assertEqual([(c["name"], c["status"]) for c in found], [("health", "pass"), ("long", "skip"), ("short", "pass")])
        self.assertIn("Not enough time", found[1]["summary"])
        self.assertEqual([s for s in self.log if s.endswith(" ran") and ":" not in s], ["short ran", "health ran"])


class Select(unittest.TestCase):
    def test_changed_files_pick_their_checks(self):
        self.assertEqual(checks.select(["drivers/bluetooth/hci_bcm4377.c"]), ["health", "bluetooth_sleep"])
        self.assertEqual(checks.select(["drivers/soc/apple/sleep-t6020.h"]), ["health", "ssd_idle"])
        self.assertEqual(checks.select(["Documentation/index.rst"]), ["health"])


class Bluetooth(FakeRoot):
    """A radio whose driver may or may not let the chip sleep."""
    PCI = "sys/devices/pci0000:00/0000:03:00.1"

    def setUp(self):
        super().setUp()
        self.link("sys/class/bluetooth/hci0", f"{self.PCI}/bluetooth/hci0")
        self.link(f"{self.PCI}/bluetooth/hci0/device", self.PCI)
        self.link(f"{self.PCI}/driver", "sys/bus/pci/drivers/hci_bcm4377")
        for name, value in {"device": "0x5f72", "revision": "0x04", "power_state": "D0", "power/control": "auto",
                            "power/autosuspend_delay_ms": "2000", "bluetooth/hci0/rfkill0/soft": "0"}.items():
            self.put(f"{self.PCI}/{name}", value)
        self.put("sys/class/rtc/rtc0/wakealarm")
        self.put("sys/power/state", "freeze mem")
        self.put("sys/power/mem_sleep", "s2idle [deep]")
        self.put("sys/power/suspend_stats/success", "0")
        self.put("proc/dynamic_debug/control")
        self.put("dev/kmsg")
        self.on, self.log, self.off_state, self.light_state = False, [], "D3hot", "D3hot"
        self.heard, self.after_sleep, self.stuck_after = 3, (), 10**6
        self.switched = 0
        for target, name, value in ((bluetooth_sleep.time, "sleep", lambda s: None),
                                    (bluetooth_sleep, "wait_for", lambda condition, seconds, step=0: condition())):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def sh(self, argv, timeout=20):
        out = ""
        if argv[:2] == ["bluetoothctl", "power"]:
            self.switched += 1
            if self.switched <= self.stuck_after:
                self.on = argv[2] == "on"
                self.put(f"{self.PCI}/power_state", "D0" if self.on else self.off_state)
        elif argv[:2] == ["bluetoothctl", "show"]:
            out = f"\tPowered: {'yes' if self.on else 'no'}\n"
        elif "scan" in argv:
            out = "".join(f"[CHG] Device AA:BB:CC:DD:EE:0{n} RSSI: -60\n" for n in range(self.heard))
        elif argv[0] == "rtcwake":
            stats = self.root / "sys/power/suspend_stats/success"
            stats.write_text(str(int(stats.read_text()) + 1))
            self.log += [f"hci_bcm4377 0000:03:00.1: PCI PM: Suspend power state: {self.light_state}", *self.after_sleep]
        elif argv[0] == "dmesg":
            out = "\n".join(self.log)
        return subprocess.CompletedProcess(argv, 0, out, "")

    def check(self, baseline=None):
        ctx = FakeCtx(self.root, baseline=baseline)
        ctx.sh = self.sh
        self.assertIsNone(bluetooth_sleep.available(ctx))
        return bluetooth_sleep.run(ctx)

    def test_sleeping_and_working_radio_passes_and_is_left_as_it_was(self):
        self.put(f"{self.PCI}/bluetooth/hci0/rfkill0/soft", "1")
        result = self.check()
        self.assertEqual(result.status, "pass", result.summary)
        self.assertIn("BCM4388", result.summary)
        self.assertIn("In light sleep with Bluetooth on the chip slept", result.summary)
        self.assertIn("a connected Bluetooth device, or one waking the Mac", result.facts["not_covered"])
        self.assertFalse(self.on)
        self.assertEqual((self.root / f"{self.PCI}/bluetooth/hci0/rfkill0/soft").read_text(), "1")

    def test_kernel_that_promises_sleep_but_stays_awake_fails(self):
        self.off_state = "D0"
        result = self.check()
        self.assertEqual(result.status, "fail")
        self.assertIn("only 0 of 10 rounds", result.summary)

    def test_never_asleep_anywhere_is_not_a_pass(self):
        self.off_state = self.light_state = "D0"
        self.put(f"{self.PCI}/power/control", "on")
        self.assertEqual(self.check().status, "inconclusive")
        self.assertEqual(self.check(baseline={"sleeps_when_off": True}).status, "fail")

    def test_command_timeout_after_waking_fails(self):
        self.after_sleep = ["Bluetooth: hci0: command 0x0c01 tx timeout"]
        self.assertEqual(self.check().status, "fail")

    def test_radio_that_gets_stuck_fails_at_once(self):
        self.stuck_after = 6
        result = self.check()
        self.assertEqual(result.status, "fail")
        self.assertIn("stopped working in round 3 of 10", result.summary)
        self.assertEqual(result.facts["sleeps"], [])

    def test_silent_radio_after_sleep_fails_only_if_it_heard_something_before(self):
        self.heard = 0
        self.assertEqual(self.check().status, "inconclusive")

    def test_second_adapter_is_refused(self):
        self.link("sys/class/bluetooth/hci1", "sys/devices/usb1/bluetooth/hci1")
        self.assertIn("second Bluetooth adapter", bluetooth_sleep.available(FakeCtx(self.root)))


class SsdIdle(FakeRoot):
    BASE, OFFSET = 0x300000000, 0x1a8

    def setUp(self):
        super().setUp()
        nvme, pmgr = "sys/devices/nvme", "sys/devices/300000000.power-management:power-controller@1a8"
        self.link("sys/class/nvme/nvme0", f"{nvme}/nvme/nvme0")
        self.link(f"{nvme}/nvme/nvme0/device", nvme)
        self.link(f"{nvme}/driver", "sys/bus/platform/drivers/nvme-apple")
        self.put(f"{nvme}/nvme/nvme0/nvme0n1/stat", "5 0 0 0 5 0 0 0")
        self.put(f"{nvme}/of_node/power-domain-names", b"apcie0\0ans\0")
        self.put(f"{nvme}/of_node/power-domains", bytes([0, 0, 0, 7, 0, 0, 1, 6]))
        self.link("sys/bus/platform/drivers/apple-pmgr-pwrstate/" + Path(pmgr).name, pmgr)
        self.put(f"{pmgr}/of_node/phandle", bytes([0, 0, 1, 6]))
        self.link("sys/bus/platform/drivers/apple-pmgr-pwrstate/300000000.power-management:power-controller@8", "sys/devices/unused")
        self.put(f"{pmgr}/of_node/reg", self.OFFSET.to_bytes(4, "big") + bytes([0, 0, 0, 4]))
        self.put("sys/power/mem_sleep", "s2idle [deep]")
        self.put("sys/class/rtc/rtc0/wakealarm")

    def test_finds_and_reads_the_domain_that_the_device_tree_links_to_the_ssd(self):
        ctx = FakeCtx(self.root)
        self.assertIsNone(ssd_idle.available(ctx))
        _, address = ssd_idle.find(ctx)
        self.assertEqual(address, self.BASE + self.OFFSET)
        memory = self.put("dev/mem", b"")
        with open(memory, "r+b") as f:    # sparse
            f.truncate(self.BASE + 0x10000)
            f.seek(address)
            f.write((0x100000ff).to_bytes(4, "little"))
        with ssd_idle.state_word(ctx, address) as word:
            self.assertEqual(word(), 0x100000ff)

    def test_deep_sleep_that_is_offered_but_not_the_default_is_left_alone(self):
        self.put("sys/power/mem_sleep", "[s2idle] deep")
        self.assertIn("does not turn it on", ssd_idle.available(FakeCtx(self.root)))
        self.assertEqual((self.root / "sys/power/mem_sleep").read_text(), "[s2idle] deep\n")

    def test_verdicts(self):
        def judged(*percents, requests=1):
            return ssd_idle.judge([{"step": "", "on_percent": p, "requests_per_second": requests} for p in percents]).status

        self.assertEqual(judged(3, 1, 0), "pass")
        self.assertEqual(judged(3, 100, 100), "fail")
        self.assertEqual(judged(3, 1, 100), "fail")
        self.assertEqual(judged(100, 100, 100), "inconclusive")
        self.assertEqual(judged(3, 100, 100, requests=400), "inconclusive")


if __name__ == "__main__":
    unittest.main()
