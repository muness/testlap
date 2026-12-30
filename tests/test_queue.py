"""Exercise the unprivileged entry point and the real installers against a fake Mac."""
import contextlib
import io
import json
import os
from pathlib import Path
import socket
from concurrent.futures import ThreadPoolExecutor
import time
from unittest import mock, TestCase

from testlap import cli, common, checks
from tests import test_root as fake
from tests.test_root import ARMED, BOOT, LAP, NORMAL, RELEASE, RootTest

SECOND = 'rev-23456789'
THIRD = 'rev-3456789a'


class Queue(RootTest):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, XDG_DATA_HOME=str(self.top)))
        (self.top / 'testlap').mkdir()
        self.lap_dir.parent.rename(self.top / 'testlap/laps')
        self.lap_dir = common.lap_dir(LAP)
        self.states = self.root / 'var/lib/testlap'
        self.enterContext(mock.patch.object(cli, 'RESULTS', self.states))
        self.enterContext(mock.patch.object(cli, 'running_lap', return_value=None))
        self.enterContext(mock.patch.object(time, 'monotonic', return_value=90.0))
        self.enterContext(mock.patch.object(checks, 'run_all', return_value=[{'name': 'health', 'status': 'pass'}]))
        self.enterContext(mock.patch.object(checks, 'baseline', return_value={'health': {'normal': NORMAL}}))
        self.enterContext(mock.patch.object(BOOT, 'restart'))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.errors = self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.enterContext(mock.patch('builtins.input', side_effect=AssertionError('unexpected terminal question')))
        self.actions = []
        self.enterContext(mock.patch.object(cli, 'as_root', side_effect=self.authorize))
        self.add(SECOND)
        self.assertEqual(cli.main(['plan', LAP, SECOND]), 0)

    def authorize(self, reason, *args):
        self.actions.append(args)
        code, words = self.tool(*args)
        if code:
            raise common.Refuse(words)

    @contextlib.contextmanager
    def member(self, name):
        with mock.patch.multiple(fake, LAP=name, RELEASE=RELEASE if name == LAP else '7.4.0-testlap-' + name,
                                 COMMIT=name[-8:] + '0' * 32):
            yield

    def add(self, name):
        with self.member(name), mock.patch.object(self, 'lap_dir', common.lap_dir(name)):
            self.prepare()

    def enter(self, name):
        with self.member(name):
            self.assertTrue(self.start(), name)
            self.boot('return')
            self.assert_put_back(None)
        cli.running_lap.return_value = name

    def test_dock_batch_refuses_missing_baseline_then_advances_after_routing_failure(self):
        for name in (LAP, SECOND):
            path = common.lap_dir(name) / 'bundle/lap.json'
            common.write_json(path, {**common.read_json(path), 'checks': ['dock', 'health']})
        self.assertEqual(cli.main(['run']), 1)
        self.assertFalse(self.actions)
        self.assertIn('Thunderbolt dock', self.errors.getvalue())
        before = {'monitors': {'card1-DP-3': 'a' * 64, 'card1-DP-6': 'b' * 64}, 'routers': {'1-1': 'c' * 64}}
        checks.baseline.return_value['dock'] = before
        self.assertEqual(cli.main(['run']), 0, self.errors.getvalue())
        self.assertEqual(len(self.actions), 1)
        for name, status in ((LAP, 'fail'), (SECOND, 'pass')):
            self.enter(name)
            checks.run_all.return_value = [{'name': 'dock', 'status': status}, {'name': 'health', 'status': 'pass'}]
            with self.member(name):
                self.boot('lap')
                self.assertEqual(self.result()['checks'][0]['status'], status)
                self.assertEqual(checks.run_all.call_args.args[5]['dock'], before)
        self.assertIsNone(self.marker())
        self.assertFalse(self.start())
        self.assertEqual(BOOT.restart.call_count, 2)

    def test_three_boot_order_one_authorization_no_intermediate_normal_boot(self):
        self.add(THIRD)
        self.assertEqual(cli.main(['plan', LAP, SECOND, THIRD]), 0)
        self.assertEqual(cli.main(['run']), 0, self.errors.getvalue())
        self.assertEqual(cli.main(['run', LAP]), 0, self.errors.getvalue())
        self.assertEqual(len(self.actions), 1)
        self.assertEqual(self.marker(), ARMED)
        for i, name in enumerate((LAP, SECOND, THIRD)):
            self.enter(name)
            state = self.states / name
            self.assertEqual(common.read_json(state / 'baseline.json')['health']['normal'], NORMAL)
            with self.member(name):
                self.boot('lap')
                self.assertEqual(self.result()['identity'], 'ok')
            self.assertEqual(self.marker(), ARMED if i < 2 else None)
        self.assertFalse(self.start())
        self.assertEqual(self.starts, 4)
        self.assertEqual(BOOT.restart.call_count, 3)

    def manual_end(self, release=NORMAL):
        self.add(THIRD)
        self.mac.put('proc/sys/kernel/osrelease', release + '\n')
        path = self.lap_dir / 'bundle/lap.json'
        common.write_json(path, {**common.read_json(path), 'stay': True})
        checks.baseline.return_value = {'health': {'release': release, 'origin': 'daily'}}
        self.assertEqual(cli.main(['plan', LAP]), 0)
        self.assertEqual(cli.main(['run']), 0, self.errors.getvalue())
        self.assertTrue(self.start())
        boot = 'proc/sys/kernel/random/boot_id'
        self.mac.put(boot, Path('/' + boot).read_text())
        cli.running_lap.return_value = LAP
        self.boot('return')
        with mock.patch.object(BOOT, 'request_stay', return_value=True):
            self.boot('lap')
        self.assert_put_back(None)
        self.assertEqual(cli.main(['plan', LAP, SECOND, THIRD]), 0)
        self.assertEqual(cli.main(['run', SECOND]), 1)  # no alarm acknowledgement
        self.assertEqual(len(self.actions), 1)
        common.write_json(self.states / LAP / 'staying.json', {'boot_id': Path('/' + boot).read_text().strip()})

    def test_new_pair_from_final_manual_boot_without_a_daily_login(self):
        self.manual_end()
        from testlap.checks import dock
        before = {'monitors': {'card1-DP-3': 'a' * 64, 'card1-DP-6': 'b' * 64}, 'routers': {'1-1': 'c' * 64}}
        for name in (SECOND, THIRD):
            path = common.lap_dir(name) / 'bundle/lap.json'
            common.write_json(path, {**common.read_json(path), 'checks': ['dock', 'health']})
        self.assertEqual(cli.main(['run']), 1)  # must name the new first lap
        self.assertEqual(len(self.actions), 1)
        common.write_json(self.lap_dir / 'baseline.json', {'health': {'release': NORMAL, 'origin': 'edited'}})
        with mock.patch.object(dock, 'snapshot', return_value=before) as snapshot:
            self.assertEqual(cli.main(['run', SECOND]), 0, self.errors.getvalue())
            self.assertEqual(snapshot.call_count, 1)
        self.assertEqual(len(self.actions), 2)
        self.assertEqual(checks.baseline.call_count, 1)
        self.assertEqual(self.marker(), ARMED)
        self.assertEqual([s['phase'] for s in cli.boot_plan(cli.itinerary.load())['steps']],
                         ['ready', 'pending', 'queued'])
        checks.run_all.return_value = [{'name': 'dock', 'status': 'pass'}, {'name': 'health', 'status': 'pass'}]
        for name in (SECOND, THIRD):
            self.enter(name)
            facts = common.read_json(self.states / name / 'baseline.json')
            self.assertEqual(facts['health']['origin'], 'daily')
            self.assertEqual(facts['dock']['monitors'], before['monitors'])
            with self.member(name):
                self.boot('lap')
                self.assertEqual(self.result()['identity'], 'ok')
        self.assertFalse(self.start())
        self.assertEqual(self.starts, 4)
        self.assertEqual(BOOT.restart.call_count, 2)

    def test_fallback_baseline_survives_a_new_batch_without_a_daily_login(self):
        self.manual_end('7.3-fallback')
        self.assertEqual(cli.main(['run', SECOND]), 0, self.errors.getvalue())
        self.assertEqual(self.marker(), ARMED)
        self.enter(SECOND)
        with self.member(SECOND):
            self.boot('lap')
        self.enter(THIRD)
        self.assertEqual(common.read_json(self.states / THIRD / 'returned.json')['baseline_release'], '7.3-fallback')
        self.assertEqual(common.read_json(self.states / THIRD / 'baseline.json')['health']['release'], '7.3-fallback')

    def test_promoted_daily_release_survives_manual_handoff_with_old_profile(self):
        daily = '7.4.0-testlap-rev-abcdef01'
        self.mac.put('var/lib/testlap/rev-abcdef01/promoted.json', json.dumps({
            'schema': 1, 'release': daily, 'commit': 'abcdef01' + '0' * 32, 'manifest': 'a' * 64, 'uki': 'b' * 64}))
        self.manual_end(daily)
        self.assertEqual(cli.main(['run', SECOND]), 0, self.errors.getvalue())
        self.assertEqual(common.read_json(self.states / SECOND / 'pending.json')['baseline_release'], daily)
        self.assertEqual(common.read_json(self.states / SECOND / 'baseline.json')['health']['release'], daily)

    def test_queue_cannot_reinstall_daily_even_with_missing_module_tree(self):
        self.mac.put('var/lib/testlap/rev-abcdef01/promoted.json', json.dumps({
            'schema': 1, 'release': RELEASE, 'commit': 'abcdef01' + '0' * 32, 'manifest': 'a' * 64, 'uki': 'b' * 64}))
        self.assertEqual(cli.main(['run']), 1)
        self.assertIn('was promoted by', self.errors.getvalue())
        self.assertIsNone(self.marker())
        self.assertFalse((self.root / 'usr/lib/modules' / RELEASE).exists())
        self.assertFalse((self.states / SECOND).exists())

    def test_legacy_fallback_needs_specific_kernel_journal_proof(self):
        self.manual_end()
        source = self.states / LAP
        receipt = common.read_json(source / 'returned.json')
        receipt.pop('baseline_release')
        receipt['boot_id'] = '12345678-1234-1234-1234-123456789abc'
        common.write_json(source / 'returned.json', receipt)
        common.write_json(source / 'baseline.json', {'health': {'release': '7.3-fallback'}})
        for output in ('', 'Linux version 7.3-other (test)', 'Linux version 7.3-fallback (test)\\nLinux version other (test)'):
            self.script('journalctl', f'#!/bin/sh\nprintf "{output}\\n"\n')
            self.assertEqual(cli.main(['run', SECOND]), 1)
            self.assertIsNone(self.marker())
            self.assertFalse((self.states / SECOND).exists())
        self.script('journalctl', '''#!/bin/sh
case "$*" in
  *"_BOOT_ID=12345678123412341234123456789abc _TRANSPORT=kernel"*) echo 'Linux version 7.3-fallback (test)' ;;
  *) exit 1 ;;
esac
''')
        self.assertEqual(cli.main(['run', SECOND]), 0, self.errors.getvalue())
        self.assertEqual(common.read_json(self.states / SECOND / 'pending.json')['baseline_release'], '7.3-fallback')
        self.assertEqual(self.marker(), ARMED)

    def test_mismatched_receipt_or_changed_boot_profile_never_arms(self):
        self.manual_end()
        path = self.states / LAP / 'returned.json'
        receipt = common.read_json(path)
        common.write_json(path, {**receipt, 'baseline_release': 'different'})
        self.assertEqual(cli.main(['run', SECOND]), 1)
        self.assertIsNone(self.marker())
        self.assertFalse((self.states / SECOND).exists())
        common.write_json(path, receipt)
        path = common.lap_dir(SECOND) / 'bundle/lap.json'
        manifest = common.read_json(path)
        manifest['machine']['normal']['cmdline'] += ' changed'
        common.write_json(path, manifest)
        self.assertEqual(cli.main(['run', SECOND]), 1)
        self.assertIsNone(self.marker())

    def test_new_batch_cannot_use_stale_proof_or_replace_an_expected_successor(self):
        self.manual_end()
        source = self.states / LAP
        for path, changes in [('staying.json', {'boot_id': 'stale'}), ('returned.json', {'restored_boot_id': 'old'}),
                              ('results/result.json', {'ended_by': 'limit'}), ('baseline.json', {'health': {}})]:
            with self.subTest(path=path):
                original = common.read_json(source / path)
                common.write_json(source / path, {**original, **changes})
                self.assertEqual(cli.main(['run', SECOND]), 1)
                self.assertFalse((self.states / SECOND).exists())
                self.assertIsNone(self.marker())
                common.write_json(source / path, original)
        link = source / 'queue.json'
        common.write_json(link, {'order': [LAP, SECOND], 'index': 0, 'next': SECOND})
        self.assertEqual(self.tool(*self.actions[-1])[0], 1)
        self.assertFalse((self.states / SECOND).exists())
        link.unlink()
        self.set_marker(b'foreign')
        self.assertEqual(cli.main(['run', SECOND]), 1)
        self.assertEqual(self.marker(), b'foreign')
        self.assertFalse(list(self.states.glob('*/pending.json')))

    def test_agent_can_advance_manual_boot_once_without_another_authorization(self):
        path = self.lap_dir / 'bundle/lap.json'
        common.write_json(path, {**common.read_json(path), 'stay': True})
        self.assertEqual(cli.main(['run']), 0, self.errors.getvalue())
        self.assertTrue(self.start())
        # Give the fake kernel the boot ID that the actual `next` client will send.
        boot = 'proc/sys/kernel/random/boot_id'
        self.mac.put(boot, Path('/' + boot).read_text())
        self.mac.put('dev/watchdog', '')
        cli.running_lap.return_value = LAP
        self.boot('return')
        self.assert_put_back(None)
        self.assertEqual(cli.main(['next', SECOND]), 1)
        accept = socket.socket.accept
        replies = []

        def connect(server):
            self.assertFalse(replies, self.errors.getvalue())
            self.assertIsNone(self.marker())
            server.settimeout(2)
            replies.append(pool.submit(cli.main, ['next', SECOND]))
            return accept(server)

        with (ThreadPoolExecutor(1) as pool, mock.patch.object(socket.socket, 'accept', connect),
              mock.patch.object(BOOT.fcntl, 'ioctl'), mock.patch.object(BOOT, 'time') as clock):
            clock.monotonic.return_value = 90
            clock.sleep.side_effect = lambda seconds: self.boot('alarm')
            self.boot('lap')
        self.assertEqual([r.result() for r in replies], [0], self.errors.getvalue())
        self.assertEqual(self.marker(), ARMED)
        BOOT.restart.assert_not_called()
        self.assertEqual(cli.main(['next', SECOND]), 1)
        self.assertEqual(len(self.actions), 1)
        self.enter(SECOND)

    def test_stale_queue_record_cannot_substitute_another_batch(self):
        self.assertEqual(cli.main(['run']), 0, self.errors.getvalue())
        self.enter(LAP)
        record = self.states / SECOND / 'queue.json'
        common.write_json(record, {**common.read_json(record), 'batch': 'not-this-batch'})
        self.boot('lap')
        self.assert_put_back(None)
        self.assertFalse(self.start())

    def test_failed_staging_never_arms_first(self):
        (common.lap_dir(SECOND) / 'bundle/Image').write_bytes(b'changed')
        self.assertEqual(cli.main(['run']), 1)
        self.assertIsNone(self.marker())
        self.assertFalse(list(self.states.glob('*/pending.json')))

    def test_wrong_first_is_rejected_before_authorization(self):
        self.assertEqual(cli.main(['run', SECOND]), 1)
        self.assertFalse(self.actions)
        self.assertIsNone(self.marker())

    def test_unbootable_first_aborts_remaining_laps(self):
        self.assertEqual(cli.main(['run']), 0, self.errors.getvalue())
        self.assertFalse(self.start(stuck=True))
        self.boot('return')
        self.boot('lap')
        self.assert_put_back(None)
        self.assertFalse(self.result()['reached_linux'])
        self.assertFalse(self.start())

    def test_broken_check_does_not_arm_successor(self):
        self.assertEqual(cli.main(['run']), 0, self.errors.getvalue())
        self.enter(LAP)
        checks.run_all.side_effect = RuntimeError('check failed')
        self.boot('lap')
        self.assertEqual(self.result()['ended_by'], 'error')
        self.assert_put_back(None)
        self.assertFalse(self.start())

    def test_damaged_successor_leaves_normal_marker(self):
        self.assertEqual(cli.main(['run']), 0, self.errors.getvalue())
        self.enter(LAP)
        (self.root / f'boot/testlap-{SECOND}.efi').write_bytes(b'corrupt')
        self.boot('lap')
        self.assert_put_back(None)
        self.assertFalse(self.start())

    def test_changed_marker_is_not_overwritten(self):
        self.assertEqual(cli.main(['run']), 0, self.errors.getvalue())
        self.enter(LAP)
        self.set_marker(b'foreign')
        self.boot('lap')
        self.assert_put_back(b'foreign')

    def test_cancel_stops_the_queue(self):
        self.assertEqual(cli.main(['run']), 0, self.errors.getvalue())
        self.assertEqual(cli.main(['cancel', LAP]), 0)
        self.assert_put_back(None)
        self.assertFalse(self.start())
        self.assertFalse(list(self.states.glob('*/pending.json')))

    def test_single_prepared_lap_without_new_queue_helper(self):
        self.assertEqual(cli.main(['plan', '--clear']), 0)
        path = self.lap_dir / 'bundle/lap.json'
        data = common.read_json(path)
        del data['files']['testlap-root']
        (path.parent / 'testlap-root').unlink()
        common.write_json(path, data)
        self.assertEqual(cli.main(['run', LAP]), 0, self.errors.getvalue())
        self.assertEqual(len(self.actions), 1)
        self.enter(LAP)
        self.boot('lap')
        self.assert_put_back(None)


class AgentAuthorization(TestCase):
    def test_noninteractive_desktop_denial_does_not_retry_or_ask_for_a_password(self):
        with (mock.patch.dict(os.environ, WAYLAND_DISPLAY='test'),
              mock.patch.object(cli.shutil, 'which', side_effect=lambda name: '/usr/bin/' + name),
              mock.patch.object(cli.subprocess, 'run') as invoke):
            invoke.return_value.returncode = 126
            with self.assertRaises(common.Refuse):
                cli.as_root('Testlap: cancel approved trial', 'cancel', LAP)
            commands = [call.args[0] for call in invoke.call_args_list]
            self.assertEqual([c[0] for c in commands], ['omarchy-shell', 'pkexec'])
            self.assertEqual(commands[0][-2], ' '.join(commands[1][2:]))
            self.assertTrue(all(c.kwargs['stdin'] == cli.subprocess.DEVNULL for c in invoke.call_args_list))
