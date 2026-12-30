from contextlib import nullcontext
from dataclasses import replace
import errno
from pathlib import Path
import unittest
from unittest import mock

from testlap.checks import _kms as kms


CARD = Path("/dev/dri/card7")
OUTPUTS = ["DP-1", "DP-2"]


class Display:
    """Replay the console's assignments, then let SETCRTC change the state read back."""
    crtcs = [57, 81, 32]  # panel, then two freeable CRTCs in non-numeric order
    connectors = [10, 20, 30]

    def __init__(self):
        self.wide = kms._Mode(hdisplay=3440, vdisplay=1440, clock=319750)
        self.tall = kms._Mode(hdisplay=3840, vdisplay=2160, clock=533250)
        self.ports = {10: kms._Port(10, "", 57, True, 0),
                      20: kms._Port(20, "DP-1", 81, True, 0, 0b111, self.wide),
                      30: kms._Port(30, "DP-2", 32, True, 0, 0b111, self.tall)}
        self.states = {57: kms._Scanout(True, 100, self.wide), 81: kms._Scanout(True, 101, self.wide),
                       32: kms._Scanout(True, 101, self.tall)}
        self.changes = []

    def port(self, oid):
        return self.ports[oid]

    def scanout(self, crtc):
        return self.states[crtc]

    def framebuffer(self, mode, gray):
        return {3440: 201, 3840: 202}[mode.hdisplay]

    def set_crtc(self, crtc, connector=0, fb=0, mode=None):
        self.changes.append((crtc, connector, fb))
        for oid, p in self.ports.items():
            if p.crtc == crtc or oid == connector:
                self.ports[oid] = replace(p, crtc=crtc if oid == connector else 0)
        self.states[crtc] = kms._Scanout(bool(connector), fb, mode)


class DockKms(unittest.TestCase):
    def replay(self, display):
        with mock.patch.object(kms, "_session", return_value=nullcontext(display)), mock.patch.object(kms.time, "sleep"):
            return kms.exercise(CARD, OUTPUTS, lambda text: None)

    def test_reverses_console_assignment_by_mask_index_and_leaves_panel_alone(self):
        d = Display()
        result = self.replay(d)
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual(d.changes[-4:], [(81, 30, 202), (32, 20, 201), (32, 0, 0), (32, 20, 201)])
        self.assertNotIn(57, [crtc for crtc, _, _ in d.changes])
        off = result["facts"]["readback"]["primary off"]
        self.assertFalse(off["DP-1"]["active"])
        self.assertTrue(off["DP-2"]["active"])

    def test_narrow_encoder_masks_override_order(self):
        d = Display()
        d.ports[30].mask = 0b100
        self.assertEqual(self.replay(d)["status"], "pass")
        self.assertEqual(d.changes[-4:], [(32, 30, 202), (81, 20, 201), (81, 0, 0), (81, 20, 201)])

    def test_does_not_disturb_any_output_without_safe_routes_and_modes(self):
        for attr, value in (("mask", 0b001), ("crtc", 57), ("preferred", None), ("link", None), ("connected", False)):
            with self.subTest(attr=attr):
                d = Display()
                setattr(d.ports[20], attr, value)
                self.assertEqual(self.replay(d)["status"], "inconclusive")
                self.assertFalse(d.changes)

    def test_modeset_refusal_is_not_retried_or_confused_with_permissions(self):
        for code, expected in ((errno.EINVAL, "fail"), (errno.EACCES, "inconclusive")):
            with self.subTest(code=code):
                d = Display()
                commit = d.set_crtc

                def refuse_return(*args):
                    if len(d.changes) == 5:
                        raise OSError(code, "refused")
                    commit(*args)

                d.set_crtc = refuse_return
                result = self.replay(d)
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["facts"]["phase"], "primary back")
                self.assertFalse(d.states[32].active)

    def test_successful_ioctl_and_connected_sinks_are_not_enough(self):
        for fault in ("inactive", "stale fb", "wrong refresh", "bad link", "wrong route", "never off"):
            with self.subTest(fault=fault):
                d = Display()
                commit = d.set_crtc

                def misroute(*args):
                    if fault == "never off" and len(d.changes) == 4:
                        return
                    commit(*args)
                    if len(d.changes) == 5:
                        if fault == "inactive":
                            d.states[81].active = False  # secondary lost when primary disabled
                        if fault == "stale fb":
                            d.states[81].fb = 101
                    if len(d.changes) == 6:
                        if fault == "wrong refresh":
                            d.states[32].mode = kms._Mode(hdisplay=3440, vdisplay=1440, clock=300000)
                        if fault == "bad link":
                            d.ports[20].link = 1
                        if fault == "wrong route":
                            d.ports[20].crtc = 81

                d.set_crtc = misroute
                self.assertEqual(self.replay(d)["status"], "fail")

    def test_changed_routes_cannot_be_reported_as_a_refused_modeset(self):
        d = Display()
        commit = d.set_crtc

        def topology_change(*args):
            commit(*args)
            if len(d.changes) == 5:
                d.ports[20] = replace(d.ports[20], mask=0b010)

        d.set_crtc = topology_change
        result = self.replay(d)
        self.assertEqual(result["status"], "inconclusive")
        self.assertFalse(d.states[32].active)

    def test_leave_desktop_master_alone_and_close_fd(self):
        with mock.patch.object(kms, "os") as os, mock.patch.object(kms.C, "CDLL") as load, \
                mock.patch.object(Path, "read_text", return_value="systemd.unit=multi-user.target"):
            lib = load.return_value
            lib.drmIsMaster.return_value = 0
            result = kms.exercise(CARD, OUTPUTS, print)
            self.assertEqual(result["status"], "inconclusive")
            lib.drmSetMaster.assert_not_called()
            lib.drmModeSetCrtc.assert_not_called()
            os.close.assert_called_once_with(os.open.return_value)

    def test_normal_boot_never_opens_card(self):
        with mock.patch.object(kms, "os") as os, mock.patch.object(Path, "read_text", return_value="quiet"):
            self.assertEqual(kms.exercise(CARD, OUTPUTS, print)["status"], "inconclusive")
            os.open.assert_not_called()
