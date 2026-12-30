from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from testlap import cli, itinerary
from testlap.common import Refuse, lap_dir, write_json


FIRST, SECOND = 'rev-f0123456', 'rev-11223344'


class BootPlan(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_DATA_HOME=tmp, XDG_CONFIG_HOME=tmp))
        self.enterContext(patch.object(cli.os, 'geteuid', return_value=1000))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.results = Path(tmp) / 'results'
        self.enterContext(patch.object(cli, 'RESULTS', self.results))
        self.boot = self.enterContext(patch.object(cli, 'running_lap', return_value=None))
        for name in (FIRST, SECOND):
            data = dict(id=name, stay=name == FIRST, limit=180, checks=['health'], release=name,
                        source=dict(title='Unhelpful merge title', commit=name[4:] * 5))
            write_json(lap_dir(name) / 'bundle/lap.json', data)
            write_json(lap_dir(name) / 'plan.json', data)
        (lap_dir(FIRST) / 'manual.txt').write_text('Check both screens.')
        self.assertEqual(cli.main(['plan', FIRST + '=Control', SECOND + '=Fix']), 0)
        self.plan = itinerary.load()

    def view(self):
        return cli.boot_plan(self.plan)

    def result(self, name, reason='checks'):
        write_json(self.results / name / 'results/result.json',
                   dict(identity='ok', reached_linux=True, release=name, commit=name[4:] * 5, ended_by=reason,
                        started='2026-12-01T08:00:00Z',
                        checks=[dict(name='health', status='pass', title='General health')]))
        write_json(self.results / name / 'returned.json', {})

    def test_queued_successor_needs_current_handoff_before_agent_can_advance(self):
        pending = self.results / FIRST / 'pending.json'
        write_json(pending, {})
        write_json(self.results / FIRST / 'queue.json', dict(order=[FIRST, SECOND], index=0, next=SECOND))
        self.assertEqual(self.view()['steps'][1]['phase'], 'queued')
        self.assertIn(SECOND, self.view()['next'])
        self.assertIsNone(self.view()['advance'])
        pending.unlink()
        self.result(FIRST)
        self.boot.return_value = FIRST
        self.assertIsNone(self.view()['advance'])
        write_json(self.results / FIRST / 'staying.json',
                   {'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip()})
        self.assertEqual(self.view()['advance'], SECOND)
        self.assertEqual(self.view()['command'], 'testlap next ' + SECOND)
        write_json(self.results / SECOND / 'pending.json', {})
        self.assertIn('Next boot: ' + SECOND, self.view()['next'])
        self.assertIsNone(self.view()['advance'])
        self.assertFalse(self.view()['command'])

    def test_order_pending_and_text_only_return(self):
        view = self.view()
        self.assertEqual(view['command'], 'testlap run ' + FIRST)
        self.assertEqual([s['label'] for s in view['steps']], ['Control', 'Fix'])
        self.assertIn('No login', view['steps'][1]['mode'])
        self.assertIn('Check both screens.', itinerary.text(view))
        pending = self.results / FIRST / 'pending.json'
        write_json(pending, {})
        self.assertIn(FIRST, self.view()['headline'])
        self.assertFalse(self.view()['command'])
        self.assertIsNone(self.view()['to_arm'])
        pending.unlink()
        self.result(FIRST)
        self.boot.return_value = FIRST
        ack = self.results / FIRST / 'staying.json'
        write_json(ack, {'boot_id': 'old'})
        self.assertTrue(self.view()['waiting'])
        self.assertNotIn('Check both screens.', self.view()['detail'])
        write_json(ack, {'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip()})
        self.assertEqual(self.view()['detail'], 'Check both screens.')
        self.assertEqual(self.view()['position'], 1)
        self.assertIn(f'Control [{FIRST}]', itinerary.text(self.view()).splitlines()[0])
        self.assertIn('normal kernel', self.view()['next'])
        self.assertEqual(self.view()['to_arm'], SECOND)
        self.assertEqual(self.view()['command'], 'testlap run ' + SECOND)
        self.assertIn('Not armed', self.view()['steps'][1]['state'])
        self.assertEqual(cli.main(['plan', FIRST, SECOND]), 0)
        self.assertFalse((Path(os.environ['XDG_CONFIG_HOME']) / 'autostart').exists())
        self.boot.return_value = None
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(['plan']), 0)
        self.assertIn('testlap run ' + SECOND, out.getvalue().splitlines())
        self.assertIsNone(self.view()['position'])
        self.assertIn('no Testlap kernel', out.getvalue().splitlines()[0])
        self.boot.return_value = SECOND
        self.assertEqual(self.view()['position'], 2)
        self.assertIn(SECOND, itinerary.text(self.view()).splitlines()[0])
        self.boot.return_value = None
        self.result(SECOND)
        self.assertIn('testlap report', self.view()['command'])
        self.assertIn('observations', self.view()['detail'])

    def test_physical_setup_follows_each_restart_not_the_manual_task(self):
        before = 'Boot undocked until ready.'
        returning = 'Disconnect again before the normal boot.'
        task = 'Plug in the dock.'
        self.assertEqual(cli.main(['prompt', FIRST, '--before-boot', before, '--message', task]), 0)
        self.assertEqual(cli.main(['prompt', FIRST, '--before-return', returning]), 0)
        view = self.view()
        self.assertLess(itinerary.text(view).index(before), itinerary.text(view).index('testlap run ' + FIRST))
        pending = self.results / FIRST / 'pending.json'
        write_json(pending, {})
        self.assertIn(before, self.view()['detail'])
        self.assertNotIn(task, self.view()['detail'])
        pending.unlink()
        self.boot.return_value = FIRST
        self.assertIn(before, self.view()['detail'])
        self.assertNotIn(returning, self.view()['next'])
        self.result(FIRST)
        write_json(self.results / FIRST / 'staying.json',
                   {'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip()})
        self.assertEqual(self.view()['detail'], task)
        self.assertIn(returning, self.view()['next'])
        self.boot.return_value = None
        self.assertEqual(cli.main(['prompt', SECOND, '--before-boot', 'Keep the lid open.']), 0)
        self.assertIn('Keep the lid open.', self.view()['detail'])
        self.assertNotIn(returning, self.view()['detail'])
        with patch('sys.stderr', new=io.StringIO()):
            self.assertEqual(cli.main(['prompt', SECOND, '--before-return', returning]), 1)
            self.assertEqual(cli.main(['prompt', SECOND, '--before-boot', ' ']), 1)
        self.assertEqual(self.view()['steps'][1]['boot_setup'], 'Keep the lid open.')

    def test_interrupted_or_cancelled_is_not_completion(self):
        self.result(FIRST, 'reset')
        self.assertIn('interrupted', self.view()['headline'])
        self.assertIsNone(self.view()['to_arm'])
        write_json(self.results / FIRST / 'called-off.json', {})
        self.assertIn('cancelled', self.view()['headline'])
        self.assertIsNone(self.view()['to_arm'])

    def test_pending_outside_plan_cannot_be_ignored_or_cancelled_by_clearing(self):
        pending = self.results / 'rev-22222222/pending.json'
        write_json(pending, {})
        self.assertIn('outside', self.view()['headline'])
        self.assertIsNone(self.view()['to_arm'])
        self.assertEqual(cli.main(['plan', '--clear']), 0)
        self.assertTrue(pending.is_file())
        self.assertFalse(itinerary.load())

    def test_agent_resumes_from_evidence_not_the_latest_build(self):
        self.result(FIRST)
        self.boot.return_value = FIRST
        note = 'One replug; two link resets. Both pictures returned.'
        with patch.object(cli.os, 'uname') as uname, redirect_stdout(io.StringIO()) as out:
            uname.return_value.release = FIRST
            self.assertEqual(cli.main(['resume', '--json']), 0)
            self.assertIn('No physical tests', json.loads(out.getvalue())['agent'])
            write_json(self.results / FIRST / 'staying.json',
                       {'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip()})
            self.assertEqual(cli.main(['resume', '--note', note]), 0)
            self.boot.return_value = None
            uname.return_value.release = 'daily'
            with redirect_stdout(io.StringIO()) as returned:
                self.assertEqual(cli.main(['resume', '--json']), 0)
            view = json.loads(returned.getvalue())
            self.assertEqual(view['kernel'], 'daily')
            self.assertEqual(view['steps'][0]['observations'], [note])
            self.assertIn('Observation: ' + note, itinerary.handoff(view).splitlines())
            self.assertEqual(view['command'], 'testlap run ' + SECOND)
            self.assertNotIn(note, (self.results / FIRST / 'results/result.json').read_text())
            write_json(self.results / FIRST / 'results/result.json', {'started': 'another run'})
            self.assertEqual(self.view()['steps'][0]['observations'], [])
            self.assertIn('Resolve', itinerary.review(self.view()))

    def test_agent_single_run_and_identity_mismatch(self):
        itinerary.path().unlink()
        write_json(cli.state_dir() / 'last-run.json', {FIRST: self.plan[FIRST]})
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(['resume']), 0)
            self.assertIn(FIRST, out.getvalue())
            self.assertNotIn(SECOND, out.getvalue())
        self.boot.return_value = FIRST
        with patch('sys.stderr', new=io.StringIO()) as err:
            self.assertEqual(cli.main(['resume']), 1)
            self.assertIn('does not match', err.getvalue())

    def test_duplicate_missing_active_or_changed_commit(self):
        for names, current in (([FIRST, FIRST], None), ([SECOND], FIRST)):
            with self.assertRaises(Refuse):
                itinerary.selection(names, current)
        self.plan[FIRST]['commit'] = 'another'
        with self.assertRaisesRegex(Refuse, 'changed'):
            self.view()
