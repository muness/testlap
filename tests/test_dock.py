import json
from unittest import mock

from testlap import checks
from testlap.checks import dock
from tests.test_checks import FakeCtx, FakeRoot


CMDLINE = "root=LABEL=root systemd.unit=multi-user.target panic=10"
DMESG = "dmesg --kernel --color=never"
LOG = ("[    0.000000] Linux version 7.4-trial\n"
       "[    2.910112] thunderbolt 7-3: new device found, vendor=0x1 device=0x2\n")


class Dock(FakeRoot):
    def setUp(self):
        super().setUp()
        self.ctx = FakeCtx(self.root, {DMESG: LOG})
        self.log = []
        self.ctx.log = self.log.append
        self.put("sys/bus/thunderbolt/devices/7-0/unique_id", "host")
        self.router = self.put("sys/bus/thunderbolt/devices/7-3/unique_id", "private-dock-id")
        self.dp1 = self.connect("card4-DP-8", b"private-monitor-A")
        self.dp2 = self.connect("card4-DP-12", b"private-monitor-B")
        self.connect("card4-eDP-1", b"internal")
        self.put("sys/class/drm/card4-DP-9/status", "disconnected")
        self.ctx.baseline = dock.baseline(self.ctx)
        self.ctx.lap = {"id": "rev-dist-0123abcd", "release": "7.4-trial", "checks": ["health", "dock"]}
        self.put("proc/device-tree/chosen/testlap,lap", b"rev-dist-0123abcd\0")
        self.put("proc/sys/kernel/osrelease", "7.4-trial")
        self.put("proc/cmdline", CMDLINE)
        self.kms = self.enterContext(mock.patch.object(dock._kms, "exercise"))
        self.kms.return_value = {"status": "pass", "summary": "Dual scanout observed.", "facts": {"active": 2}}
        self.enterContext(mock.patch.object(dock, "SETTLE", 2))
        clock = self.enterContext(mock.patch("testlap.checks._tools.time"))
        clock.monotonic.side_effect = range(100)
        self.sleep = clock.sleep

    def connect(self, connector, serial):
        path = f"sys/class/drm/{connector}"
        self.put(f"{path}/status", "connected")
        data = b"\0" + b"\xff" * 6 + b"\0" + serial
        return self.put(f"{path}/edid", data.ljust(128, b"\0"))

    def test_not_selected_by_kernel_paths(self):
        names = checks.select(["drivers/gpu/drm/apple/dcp.c", "drivers/thunderbolt/apple.c", "testlap:explicit:dock"])
        self.assertNotIn("dock", names)
        self.assertNotIn("_kms", checks.modules())

    def test_missing_kernel_log_reader_explained(self):
        with mock.patch.object(self.ctx, "sh", return_value=mock.Mock(returncode=127)):
            self.assertIn("dmesg", dock.available(self.ctx))

    def test_only_readable_external_pair_on_one_card_and_nonhost_router_are_eligible(self):
        self.assertTrue(dock.valid_baseline(self.ctx.baseline))
        self.assertFalse(dock.valid_baseline(dock.baseline(self.ctx)))  # not on the trial
        (self.root / "proc/device-tree/chosen/testlap,lap").unlink()
        other = self.connect("card4-DP-7", b"third")
        self.assertFalse(dock.valid_baseline(dock.baseline(self.ctx)))
        self.put(other.parent / "status", "disconnected")
        self.dp2.parent.rename(self.dp2.parent.with_name("card8-DP-12"))
        self.assertFalse(dock.valid_baseline(dock.baseline(self.ctx)))
        (self.dp2.parent.with_name("card8-DP-12")).rename(self.dp2.parent)
        self.dp2.write_bytes(b"partial")
        self.assertFalse(dock.valid_baseline(dock.baseline(self.ctx)))
        self.connect("card4-DP-12", b"private-monitor-B")
        self.router.unlink()
        self.assertFalse(dock.valid_baseline(dock.baseline(self.ctx)))
        self.router.parent.rmdir()
        self.assertFalse(dock.valid_baseline(dock.baseline(self.ctx)))

    def test_identity_opt_in_and_exact_target_required_before_modeset(self):
        for override in ({"checks": ["health"]}, {"stay": True}, {"release": "other"}, {"id": "rev-12345678"}):
            with self.subTest(override=override), mock.patch.dict(self.ctx.lap, override):
                self.assertEqual(dock.run(self.ctx).status, "inconclusive")
        for args in ("quiet", "systemd.unit=multi-user.targetX", CMDLINE + " systemd.unit=graphical.target",
                     "quiet -- systemd.unit=multi-user.target"):
            self.put("proc/cmdline", args)
            self.assertEqual(dock.run(self.ctx).status, "inconclusive")
        self.put("proc/cmdline", CMDLINE)
        self.ctx.baseline = None
        self.assertEqual(dock.run(self.ctx).status, "inconclusive")
        self.kms.assert_not_called()

    def test_matching_dock_and_edids_survive_renumbering_and_assignment_swaps(self):
        result = dock.run(self.ctx)
        self.assertEqual(result.status, "pass", result.summary)
        self.kms.assert_called_with(self.root / "dev/dri/card4", ["DP-8", "DP-12"], self.ctx.log)
        self.router.parent.rename(self.router.parent.with_name("8-a"))
        self.dp1.parent.rename(self.dp1.parent.with_name("card11-DP-12"))
        self.dp2.parent.rename(self.dp2.parent.with_name("card11-DP-8"))
        result = dock.run(self.ctx)
        self.assertEqual(result.status, "pass", result.summary)
        self.kms.assert_called_with(self.root / "dev/dri/card11", ["DP-8", "DP-12"], self.ctx.log)
        self.assertEqual(result.facts["kms"]["facts"]["active"], 2)
        self.assertNotIn("private-", json.dumps([result.facts, self.log]))

    def test_missing_or_different_hardware_cannot_pass_or_be_exercised(self):
        self.put(self.router, "different-router")
        self.assertEqual(dock.run(self.ctx).status, "inconclusive")
        self.put(self.router, "private-dock-id")
        self.connect("card4-DP-12", b"private-monitor-A")  # duplicate replaces B
        self.assertEqual(dock.run(self.ctx).status, "inconclusive")
        self.put(self.dp1.parent / "status", "disconnected")
        result = dock.run(self.ctx)
        self.assertEqual(result.status, "inconclusive")
        self.assertEqual(len(result.facts["boot"]["monitors"]), 1)
        self.kms.assert_not_called()

    def test_late_monitor_must_settle_before_modeset(self):
        self.put(self.dp2.parent / "status", "disconnected")
        self.sleep.side_effect = lambda _: self.put(self.dp2.parent / "status", "connected")
        with mock.patch.object(dock, "SETTLE", 3):
            result = dock.run(self.ctx)
        self.assertEqual(result.status, "pass", result.summary)
        self.assertEqual(len(result.facts["boot"]["monitors"]), 2)

    def test_current_boot_events_are_not_recounted_during_a_failed_exercise(self):
        self.ctx.commands[DMESG] += (
            "[    3.111111] DPTXPort: firmware reports link fault 22 on target 2:0\n"
            "[    3.211111] DPTXPort: link fault 222 on target 2:0 without a sink\n"
            "[    3.311111] dpin4: replacing stale display route for new tunnel\n"
            "[    3.411111] peer link lost with the cable attached, restarting the port (1/2)\n"
            "[    3.511111] thunderbolt 7-3: device disconnected\n"
            "[    3.611111] thunderbolt 7-3: new device found, vendor=0x1 device=0x2\n"
            "[    3.711111] Type-C DPTX reconnect failed after 5 attempts: -22\n"
            "[    3.811111] display retry: the display is back and set\n")

        def refused(*args):
            self.ctx.commands[DMESG] += "[   25.123456] DP-8 cannot follow its CRTC here\n"
            return {"status": "fail", "summary": "Atomic commit refused.", "facts": {"errno": 22}}

        self.kms.side_effect = refused
        result = dock.run(self.ctx)
        self.assertEqual(result.status, "fail")
        self.assertIn("Atomic commit refused", result.summary)
        phases = result.facts["kernel"]
        self.assertEqual(phases["boot"], {"tb_add": 2, "tb_remove": 1, "fault_22": 1, "stale_route": 1,
                                          "port_restart": 1, "connect_failed": 1, "recovered": 1, "crtc_refusal": 0})
        self.assertEqual(phases["exercise"]["crtc_refusal"], 1)
        self.assertEqual(phases["exercise"]["tb_add"], 0)
        self.assertIn("25.123456", "\n".join(self.log))

    def test_missing_kernel_or_kms_evidence_is_not_a_pass(self):
        self.ctx.commands[DMESG] = ""
        self.assertEqual(dock.run(self.ctx).status, "inconclusive")
        self.ctx.commands[DMESG] = LOG
        self.kms.return_value = {"status": "inconclusive", "summary": "No DRM master.", "facts": {}}
        result = dock.run(self.ctx)
        self.assertEqual(result.status, "inconclusive")
        self.assertIn("No DRM master", result.summary)

    def test_only_a_port_restart_during_the_exercise_interrupts_a_good_commit(self):
        restart = "[    4.010101] peer link lost with the cable attached, restarting the port (1/2)\n"
        self.ctx.commands[DMESG] += restart
        self.assertEqual(dock.run(self.ctx).status, "pass")

        def bounce(*args):
            self.ctx.commands[DMESG] += restart
            return self.kms.return_value

        self.kms.side_effect = bounce
        result = dock.run(self.ctx)
        self.assertEqual(result.status, "inconclusive")
        self.assertEqual(result.facts["kernel"]["exercise"]["port_restart"], 1)

    def test_ring_wrap_cannot_move_boot_events_into_the_exercise(self):
        def wrap(*args):
            self.ctx.commands[DMESG] = LOG.split("\n", 1)[1]
            return self.kms.return_value

        self.kms.side_effect = wrap
        result = dock.run(self.ctx)
        self.assertEqual(result.status, "inconclusive")
        self.assertNotIn("exercise", result.facts["kernel"])

    def test_unplug_during_exercise_invalidates_a_good_commit(self):
        def unplug(*args):
            self.router.unlink()
            return self.kms.return_value

        self.kms.side_effect = unplug
        self.assertEqual(dock.run(self.ctx).status, "inconclusive")
