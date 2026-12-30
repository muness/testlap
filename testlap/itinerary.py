"""A tester's ordered plan. It describes one-shot boots; it never arms one."""

import os

from . import report
from .common import lap_dir, read_json, require, state_dir

DOCK_SETUP = ("Keep the Thunderbolt dock and both DP displays connected from baseline through every dock boot. "
              "The displays will switch off and on. No sign-in or replug.")


def path():
    return state_dir() / 'boot-plan.json'


def load():
    return read_json(path()) if path().is_file() else {}


def selection(entries, current):
    selected = {}
    for entry in entries:
        name, _, label = entry.partition('=')
        require(name not in selected, f'{name} appears twice. A lap runs only once.')
        require(not label or label.isprintable(), 'Use a single line for the lap name.')
        manifest = lap_dir(name) / 'bundle/lap.json'
        require(manifest.is_file(), f'{name} is not prepared. See: testlap status')
        data = read_json(manifest)
        selected[name] = {'label': label.strip(), 'commit': data['source']['commit']}
    require(not current or current in selected, f'Include the running lap, {current}, in the plan.')
    return selected


def setup(lap):
    path = lap / 'setup.json'
    return read_json(path) if path.is_file() else {}


def instruction(lap):
    note = lap / 'manual.txt'
    return note.read_text(encoding='utf-8') if note.is_file() else 'Test the change and note what happens.'


def _step(name, spec, current, state, ready):
    lap = lap_dir(name)
    manifest = lap / 'bundle/lap.json'
    require(manifest.is_file(), f'{name} is no longer prepared. Replace the plan or use testlap plan --clear.')
    data = read_json(manifest)
    src = data['source']
    require(data['id'] == name and src['commit'] == spec.get('commit', src['commit']),
            f'{name} changed since you made the plan. Review the commit and replace the plan.')
    manual = data.get('stay')
    checks = ', '.join(data['checks'])
    mode = 'Sign in · manual test' if manual else 'No login · automatic restart'
    task = instruction(lap) if manual else 'Leave the Mac alone. Unlock the disk if asked.'
    label = spec.get('label') or ' '.join(src['title'].split())
    conditions = setup(lap)
    if 'dock' in data['checks']:
        conditions['boot_setup'] = ' '.join(filter(None, (DOCK_SETUP, conditions.get('boot_setup'))))
    row = dict(id=name, label=label, current=name == current, task=task, manual=bool(manual),
               commit=src['commit'], release=data['release'], observations=[],
               boot_setup=conditions.get('boot_setup'), return_setup=conditions.get('return_setup'),
               mode=f"{mode} · {checks} (up to {data['limit']}s)")
    result = state / 'results/result.json'
    if name == current and not (manual and ready(state)):
        return dict(row, state='Running · wait', phase='wait')
    if name != current and (state / 'pending.json').is_file():
        return dict(row, state='Restart pending', phase='pending')
    if name != current and (state / 'called-off.json').is_file():
        return dict(row, state='Cancelled', phase='cancelled')
    if result.is_file():
        outcome = read_json(result)
        status, reason = report.verdict(outcome, data)
        row.update(verdict=status, reason=reason, started=outcome.get('started'), logs=str(result.parent))
        evidence = lap / 'observations'
        if evidence.is_dir():
            row['evidence'] = str(evidence)
            notes = evidence / 'notes.json'
            if notes.is_file() and row['started']:
                saved = read_json(notes)
                if saved['started'] == row['started']:
                    row['observations'] = saved['notes']
        summary = {'pass': 'passed', 'fail': 'failed', 'inconclusive': 'inconclusive'}[status]
        row['mode'] += f' · checks {summary}'
    if name == current:
        return dict(row, state='Your turn', phase='ready')
    if result.is_file():
        if (not outcome.get('reached_linux') or outcome.get('identity') != 'ok' or
                outcome.get('ended_by') != 'checks' or outcome.get('commit') != src['commit'] or
                outcome.get('release') != data['release']):
            return dict(row, state='Interrupted', phase='interrupted')
        return dict(row, state='Returned', phase='returned')
    if (state / 'returned.json').exists() or (state / 'started').exists():
        return dict(row, state='No result', phase='interrupted')
    return dict(row, state='Not armed', phase='planned')


def live_queue(current, results):
    """Old installation records do not prove that any kernel is queued."""
    owner = next((p.parent.name for p in results.glob('*/pending.json')), current)
    if owner:
        record = results / owner / 'queue.json'
        if record.is_file():
            return read_json(record)
    return None


def snapshot(selected, current, results, ready):
    steps = [_step(name, spec, current, results / name, ready) for name, spec in selected.items()]
    active = next((s for s in steps if s['current']), None)
    pending = next((s for s in steps if s['phase'] == 'pending'), None)
    batch = live_queue(current, results)
    advance = None
    successor = None
    if batch:
        tail = batch['order'][batch['index'] + 1:]
        for step in steps:
            if step['id'] in tail and step['phase'] == 'planned':
                step.update(phase='queued', state='Queued')
            if step['id'] == batch['next']:
                successor = step
    upcoming = next((s for s in steps if s['phase'] == 'planned'), None)
    stopped = next((s for s in steps if s['phase'] in ('interrupted', 'cancelled')), None)
    other = next((p.parent.name for p in results.glob('*/pending.json') if p.parent.name not in selected), None)
    command = ''
    to_arm = None
    waiting = False
    position = steps.index(active) + 1 if active else None
    if active:
        running = f"Current run {position}/{len(steps)}: {active['label']} [{current}]"
    elif current:
        running = f"Current run: {current} (outside this plan)"
    else:
        running = 'Current boot: no Testlap kernel running'
    if active:
        waiting = active['phase'] == 'wait'
        if waiting:
            headline = 'Wait for checks'
            detail = 'Do not start testing yet. This Mac may still restart automatically.'
            if active['boot_setup']:
                detail += ' Boot conditions: ' + active['boot_setup']
        else:
            headline = 'Ready for manual testing'
            detail = active['task']
        if other:
            after = f"Pending boot outside the plan: {other}. Check testlap status before restarting."
        elif pending:
            after = f"Next boot: {pending['id']}. " + (pending['boot_setup'] or pending['mode'])
        elif batch and batch['next']:
            if waiting:
                after = ('After checks: wait for the manual test.' if active['manual'] else
                         f"After completed checks: automatic restart into {batch['next']}.")
            elif successor and successor['phase'] == 'queued':
                advance = successor['id']
                command = 'testlap next ' + advance
                after = (f"After the physical test, advance directly to {advance}. "
                         "Until then a restart returns to the normal kernel.")
                if successor['boot_setup']:
                    after += ' Before advancing: ' + successor['boot_setup']
            else:
                after = 'Queue and plan disagree. Check testlap status before restarting.'
        else:
            after = 'Next boot: your normal kernel.'
            if not waiting:
                if active['return_setup']:
                    after += ' Before restarting: ' + active['return_setup']
                else:
                    after += ' Restart when done.'
            if stopped:
                after += f" Review {stopped['id']} before continuing."
            elif upcoming and not waiting and steps.index(upcoming) > steps.index(active):
                to_arm = upcoming['id']
                command = 'testlap run ' + to_arm
                after += f" To start {to_arm} directly instead, authorize a new batch before restarting."
                if upcoming['boot_setup']:
                    after += ' Before arming: ' + upcoming['boot_setup']
            else:
                after += ' No further test is scheduled.'
    elif current:
        headline = 'Another lap is running'
        detail = f'{current} is not in this plan. Check testlap status before doing anything.'
        after = 'Do not arm another kernel during a trial.'
    elif other:
        headline = f'Pending boot outside the plan: {other}'
        detail = 'Check the pending lap before restarting. This plan has not replaced it.'
        after = 'Do not arm another kernel.'
    elif pending:
        headline = 'Next boot: ' + pending['id']
        detail = 'Save your work. Restart only after testlap run says READY. Unlock the disk if asked.'
        if pending['boot_setup']:
            detail = 'Before restarting: ' + pending['boot_setup'] + ' ' + detail
        after = pending['mode'] + '.'
        if batch and batch['next']:
            after += f" Then: {batch['next']} " + ('after the manual check.' if pending['manual'] else 'automatically.')
        else:
            after += ' The following restart returns to your normal kernel.'
        after += f" To call it off: testlap cancel {pending['id']}."
    elif stopped and stopped['phase'] == 'cancelled':
        headline = 'Trial cancelled · ' + stopped['id']
        detail = 'Remove the cancelled installation before reusing it, or replace the plan.'
        after = 'A restart boots your normal system.'
    elif stopped:
        headline = 'Trial interrupted · ' + stopped['id']
        detail = 'Check what happened before continuing. No result is not a pass.'
        after = 'No next test is armed by this plan.'
        command = 'testlap report ' + stopped['id'] if (results / stopped['id'] / 'results/result.json').exists() else 'testlap status'
    elif upcoming:
        headline = f"Next test · {steps.index(upcoming) + 1} of {len(steps)}"
        detail = f"{upcoming['label']} is not armed. Stage the remaining plan together. Restart only after READY."
        if upcoming['boot_setup']:
            detail = 'Before arming: ' + upcoming['boot_setup'] + ' ' + detail
        to_arm = upcoming['id']
        command = 'testlap run ' + to_arm
        after = 'Until you arm a test, a restart boots your normal kernel.'
    else:
        headline = 'Back on your normal kernel'
        detail = 'All planned boots have returned. Review the automatic results and add your observations separately.'
        after = 'No further test is scheduled.'
        command = 'testlap report ' + steps[-1]['id']
    return dict(headline=headline, detail=detail, next=after, command=command, waiting=waiting, steps=steps,
                to_arm=to_arm, advance=advance, running=current, position=position, current_line=running,
                kernel=os.uname().release)


def review(view):
    """What the agent can do before asking the tester for anything."""
    if view['waiting']:
        return 'Wait for this boot to hand off or restart. No physical tests yet. Check testlap resume again.'
    if view['running']:
        if not any(s['current'] for s in view['steps']):
            return 'Stop: the running trial is outside this selection. Identify it with testlap status.'
        if any(s['phase'] == 'pending' for s in view['steps']):
            return 'Next trial pending. Confirm READY and the physical setup before the tester restarts.'
        if view['to_arm']:
            return 'Finish the manual observations. For an approved new batch, run the indicated command before restarting.'
        return ('Inspect the kernel, checks and devices. Ask only for missing physical observations. '
                'Record them before advancing an approved queue; never advance on readiness alone.')
    if view['to_arm']:
        return ('Review prior results and observations first. Check the next kernel and setup. '
                'For an approved run, invoke Testlap here. The tester authorizes it and restarts after READY.')
    if any(s['phase'] in ('cancelled', 'interrupted', 'pending') for s in view['steps']) or not view['command']:
        return 'Resolve the boot state before continuing. Do not arm or restart.'
    return 'Compare checks, logs and observations. Report gaps separately. Never publish without approval.'


def handoff(view):
    lines = [text(view), '', view['agent']]
    for step in view['steps']:
        lines.extend(['', f"{step['id']} · {step['commit']}"])
        if 'verdict' in step:
            lines.append(f"Automatic checks: {step['verdict']}. {step['reason']}")
            lines.append(f"Logs: {step['logs']}")
        if 'evidence' in step:
            lines.append(f"Local evidence: {step['evidence']}")
        lines.extend('Observation: ' + note for note in step['observations'])
    return '\n'.join(lines)


def text(view):
    lines = [view['current_line'], f"Kernel: {view['kernel']}", view['headline'], view['detail']]
    lines.append(view['next'])
    if view['command']:
        lines.append(view['command'])
    for i, step in enumerate(view['steps'], 1):
        lines.extend(['', f"{i}. {step['label']} ({step['id']}) · {step['state']}", '   ' + step['mode']])
        if step['phase'] == 'planned' and step['id'] != view['to_arm'] and step['boot_setup']:
            lines.append('   Before arming: ' + step['boot_setup'])
        if not step['current'] or view['waiting']:
            lines.append('   ' + step['task'])
    return '\n'.join(lines)
