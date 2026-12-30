"""A tester's ordered plan. It describes one-shot boots; it never arms one."""

from . import report
from .common import lap_dir, read_json, require, state_dir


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
    row = dict(id=name, label=label, current=name == current, task=task,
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
        status = report.verdict(outcome, data)[0]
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


def snapshot(selected, current, results, ready):
    steps = [_step(name, spec, current, results / name, ready) for name, spec in selected.items()]
    active = next((s for s in steps if s['current']), None)
    pending = next((s for s in steps if s['phase'] == 'pending'), None)
    upcoming = next((s for s in steps if s['phase'] == 'planned'), None)
    stopped = next((s for s in steps if s['phase'] in ('interrupted', 'cancelled')), None)
    other = next((p.parent.name for p in results.glob('*/pending.json') if p.parent.name not in selected), None)
    command = ''
    to_arm = None
    waiting = False
    if active:
        position = f"{steps.index(active) + 1} of {len(steps)}"
        waiting = active['phase'] == 'wait'
        if waiting:
            headline = f'Wait for checks · {position}'
            detail = 'Do not start testing yet. This Mac may still restart automatically.'
        else:
            headline = f'Ready for manual testing · {position}'
            detail = active['task']
        after = 'Next boot: your normal kernel.'
        if not waiting:
            after += ' Restart when done.'
        if stopped:
            after += f" Review {stopped['id']} before continuing."
        elif upcoming:
            after += f" From there, arm {upcoming['id']} and wait for READY before restarting again."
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
        after = pending['mode'] + '. The following restart returns to your normal kernel.'
        command = 'To cancel: testlap cancel ' + pending['id']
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
        detail = f"{upcoming['label']} is not armed. Run this in your terminal, then restart only after READY."
        to_arm = upcoming['id']
        command = 'testlap run ' + to_arm
        after = 'Until you arm a test, a restart boots your normal kernel.'
    else:
        headline = 'Back on your normal kernel'
        detail = 'All planned boots have returned. Review the automatic results and add your observations separately.'
        after = 'No further test is scheduled.'
        command = 'testlap report ' + steps[-1]['id']
    return dict(headline=headline, detail=detail, next=after, command=command, waiting=waiting, steps=steps,
                to_arm=to_arm)


def text(view):
    lines = [view['headline'], view['detail']]
    if view['command']:
        lines.append('  ' + view['command'])
    lines.append(view['next'])
    for i, step in enumerate(view['steps'], 1):
        lines.extend(['', f"{i}. {step['label']} ({step['id']}) · {step['state']}", '   ' + step['mode']])
        if not step['current'] or view['waiting']:
            lines.append('   ' + step['task'])
    return '\n'.join(lines)
