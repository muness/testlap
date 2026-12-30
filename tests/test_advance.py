"""Boot-side batch decisions, without changing a real marker or requesting a restart."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
import socket
import tempfile
import unittest
from unittest import mock

from testlap import checks
from testlap.common import Refuse, read_json, write_json
from tests.test_bundle import COMMIT, LAP, RELEASE
from tests.test_machine import ESP, FakeMac
from tests.test_root import BOOT, TRIAL


class AdvanceTest(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(self.output))
        self.mac = FakeMac(self.enterContext(tempfile.TemporaryDirectory()))
        self.lap = BOOT.Lap(LAP, self.mac.root)
        self.mac.put("proc/device-tree/chosen/testlap,lap", LAP + "\0")
        self.mac.put("proc/sys/kernel/random/boot_id", "current\n")
        self.mac.put("proc/sys/kernel/osrelease", RELEASE + "\n")
        self.mac.put("boot/efi/aura-try", b"spent" + BOOT.armed(TRIAL)[5:])
        self.data = {"source": {"commit": COMMIT}, "release": RELEASE, "checks": ["health"], "limit": 300, "machine": {}}
        write_json(self.lap.lib / "lap.json", self.data)
        write_json(self.lap.pending, {"boot_id": "previous", "esp": ESP, "marker": None, "trial_path": TRIAL})
        self.lap.once.touch()
        self.queue = self.lap.state / "queue.json"
        write_json(self.queue, {"uid": os.getuid(), "next": "rev-1234abcd"})
        self.enterContext(mock.patch.object(os, "sync"))
        self.clock = self.enterContext(mock.patch.object(BOOT, "time"))
        self.clock.monotonic.return_value = 1
        self.restart = self.enterContext(mock.patch.object(BOOT, "restart"))
        self.advance = self.enterContext(mock.patch.object(BOOT, "advance"))
        self.run_checks = self.enterContext(mock.patch.object(checks, "run_all", return_value=[{"name": "health", "status": "fail"}]))
        BOOT.do_return(self.lap)

    def test_hardware_failure_is_a_result_and_advances_only_once(self):
        BOOT.do_lap(self.lap)
        self.assertTrue(BOOT.completed(self.lap, self.data))
        self.assertEqual(read_json(self.lap.state / "returned.json")["restored_boot_id"], "current")
        self.restart.assert_called_once_with(self.lap)
        BOOT.do_lap(self.lap)
        self.advance.assert_called_once_with(self.lap)

    def test_completion_rejects_interrupted_stale_or_incomplete_evidence(self):
        BOOT.run_checks(self.lap, self.data)
        for path, changes in (
            (self.lap.reached, {"boot_id": "another"}),
            (self.lap.reached, {"release": "another"}),
            (self.lap.state / "returned.json", {"restored_boot_id": "another"}),
            (self.lap.result, {"ended_by": "limit"}),
            (self.lap.result, {"finished": None}),
            (self.lap.result, {"checks": []}),
            (self.lap.result, {"checks": [{"name": "other", "status": "pass"}]}),
        ):
            with self.subTest(file=path.name, changes=changes):
                original = read_json(path)
                write_json(path, {**original, **changes})
                self.assertFalse(BOOT.completed(self.lap, self.data))
                write_json(path, original)

    def assert_stopped(self):
        BOOT.do_lap(self.lap)
        self.advance.assert_not_called()
        self.restart.assert_called_once_with(self.lap)
        self.assertFalse(self.lap.socket.exists())
        self.assertNotIn("READY", self.output.getvalue())

    def test_check_crash_is_not_a_hardware_finding(self):
        self.run_checks.return_value = [{"name": "health", "status": "inconclusive", "facts": {"check_error": True}}]
        self.assert_stopped()

    def test_late_result_cannot_chain(self):
        self.clock.monotonic.return_value = BOOT.alarm_time(self.data["limit"])
        self.assert_stopped()

    def test_changed_marker_cannot_chain(self):
        self.mac.put("boot/efi/aura-try", "something else")
        self.assert_stopped()

    def test_final_member_returns_normally(self):
        write_json(self.queue, {"uid": os.getuid(), "next": None})
        self.assert_stopped()

    def test_helper_refusal_preserves_automatic_restart(self):
        self.advance.side_effect = Refuse("next kernel damaged")
        BOOT.do_lap(self.lap)
        self.advance.assert_called_once_with(self.lap)
        self.restart.assert_called_once_with(self.lap)
        self.assertIn("next kernel damaged", self.output.getvalue())
        self.assertNotIn("READY", self.output.getvalue())

    def interactive(self, acknowledge=True):
        self.data["stay"] = True
        write_json(self.lap.lib / "lap.json", self.data)
        self.mac.put("dev/watchdog", "")
        self.enterContext(mock.patch.object(BOOT.fcntl, "ioctl"))

        def tick(seconds):
            nonlocal acknowledge
            self.clock.monotonic.return_value += seconds
            if acknowledge and self.lap.request.exists():
                acknowledge = False
                self.assertFalse(self.lap.socket.is_socket())
                BOOT.do_alarm(self.lap)

        self.clock.sleep.side_effect = tick

    def test_missing_watchdog_ack_never_advances_or_listens(self):
        self.interactive(acknowledge=False)
        with mock.patch.object(BOOT, "wait_for_next") as listen:
            self.assert_stopped()
            listen.assert_not_called()

    def test_listener_failure_does_not_restart_desktop(self):
        self.interactive()
        self.lap.socket.touch()
        BOOT.do_lap(self.lap)
        self.assertTrue(self.lap.staying.exists())
        self.advance.assert_not_called()
        self.restart.assert_not_called()

    def test_wrong_uid_and_slow_client_are_refused(self):
        client, peer = socket.socketpair()
        with client, peer:
            client.sendall(b"current rev-1234abcd\n")
            with self.assertRaises(Refuse):
                BOOT.next_request(peer, os.getuid() + 1, b"current rev-1234abcd\n")
            self.clock.monotonic.side_effect = [0, 1, 3]
            with self.assertRaisesRegex(Refuse, "timed out"):
                BOOT.next_request(peer, os.getuid(), b"current rev-1234abcd\nmore")

    def test_only_exact_request_after_ack_arms_once_without_restart(self):
        self.interactive()
        clients = []
        requests = iter((b"old rev-1234abcd\n", b"current rev-1234abce\n", b"current rev-1234abcd\nx",
                         b"current rev-", b"current rev-1234abcd\n"))
        accept = socket.socket.accept

        def connect(server):
            # Connect before each blocking accept. No threads, sleeps or polling for readiness.
            self.assertTrue(self.lap.staying.exists())
            self.advance.assert_not_called()
            client = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            client.settimeout(1)
            client.connect(str(self.lap.socket))
            client.sendall(next(requests))
            client.shutdown(socket.SHUT_WR)
            clients.append(client)
            return accept(server)

        with mock.patch.object(socket.socket, "accept", connect):
            BOOT.do_lap(self.lap)
        self.advance.assert_called_once_with(self.lap)
        self.restart.assert_not_called()
        self.assertFalse(self.lap.socket.exists())
        for bad in clients[:-1]:
            self.assertIn(b"Cannot continue", bad.recv(512))
        self.assertEqual(clients[-1].recv(512), b"READY\n")
