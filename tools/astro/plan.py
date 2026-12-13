"""The day plan: the stages of a robot's day in order, what to run at each and when each counts as done.

`astro status` shows one progress line from it (`plan  ✓ bring up  ✓ GPS  ▶ record: astro rec start ...`),
`astro status plan` the whole checklist, `astro status --json` the same as data, and `astro help` groups its
overview by these stages. It only advises: nothing is blocked when a stage is skipped or done out of order.

What the stages are is the team's: `astro.plan_file: PKG/FILE.yaml` (package-relative; default: plan.yaml
beside astro.stacks_file) names a file

    stages:
      - name: bring up
        run: astro up                       # the command to run (shown on the progress line)
        then: astro status                  # optional follow-up, shown after run
        also: [astro down, astro logs]      # related commands, grouped with this stage in astro help
        moves: false                        # true: this stage drives the robot (marked with a triangle)
        sim: true                           # false: skipped on a sim robot
        done: {rows: [camera, lidar]}       # when it counts as done (all given keys must hold)

`done` keys: `rows: [NAME]` each status row ok or warn; `rec: true` a recording is running; `log: REGEX`
a line of the day's log matches. A stage without `done` is never ticked automatically, so the pointer
skips past it: it is listed, not tracked.
"""
import re
from pathlib import Path

from . import config

TICK, NOW, TODO, SKIP, FREE = '✓', '▶', '·', '-', ' '
MOVES = '▲'


def load(robot):
    """The plan's stages ([] when the profile names none)."""
    section = getattr(robot, 'astro', None) or {}
    name = section.get('plan_file')
    if not name and section.get('stacks_file'):
        name = str(Path(section['stacks_file']).with_name('plan.yaml'))
        try:
            config.find(name)
        except (config.Error, OSError):
            return []
    if not name:
        return []
    data = config.load_yaml(config.find(name)) or {}
    stages = []
    for stage in data.get('stages') or []:
        stage = dict(stage)
        stage.setdefault('also', [])
        stage['moves'] = bool(stage.get('moves'))
        stage['sim'] = stage.get('sim', True) is not False
        stages.append(stage)
    return stages


def met(done, rows, rec_on, log_lines):
    """(True/False, why not) for a stage's DONE mapping; (None, '') when it has none."""
    if not done:
        return None, ''
    for name in done.get('rows') or []:
        row = (rows or {}).get(name)
        if not row or row['state'] not in ('ok', 'warn'):
            return False, f'{name} is {row["state"] if row else "unknown"}' + (
                f' ({row["why"]})' if row and row.get('why') else '')
    if done.get('rec') and not rec_on:
        return False, 'not recording'
    if done.get('log'):
        pattern = re.compile(done['log'])
        if not any(pattern.search(line) for line in log_lines or []):
            return False, 'not run today'
    return True, ''


def progress(stages, rows, rec_on, log_lines, is_sim=False):
    """[{name, mark, state, run, then, moves, why}], state done|now|todo|skip|free (free: no done check);
    now is the first tracked stage not done."""
    out, current = [], False
    for stage in stages:
        item = {k: stage.get(k) for k in ('name', 'run', 'then', 'moves')}
        if is_sim and not stage['sim']:
            item.update(state='skip', why='not in the sim')
        else:
            ok, why = met(stage.get('done'), rows, rec_on, log_lines)
            if ok is None:
                item.update(state='free', why='')
            elif ok:
                item.update(state='done', why='')
            elif not current:
                current = True
                item.update(state='now', why=why)
            else:
                item.update(state='todo', why=why)
        item['mark'] = {'done': TICK, 'now': NOW, 'todo': TODO, 'skip': SKIP, 'free': FREE}[item['state']]
        out.append(item)
    return out


def command(item):
    return item['run'] + (f'  then  {item["then"]}' if item.get('then') else '')


def line(items, colour=False):
    """The one progress line of astro status: the current stage with its command and why it is not done,
    how many tracked stages are done, and the next one."""
    if not items:
        return ''
    paint = (lambda code, text: f'\033[{code}m{text}\033[0m') if colour else (lambda code, text: text)
    tracked = [i for i in items if i['state'] in ('done', 'now', 'todo')]
    done = sum(i['state'] == 'done' for i in tracked)
    now = next((i for i in items if i['state'] == 'now'), None)
    if now is None:
        return paint('32', f'{TICK} all {len(tracked)} tracked stages done')
    n = items.index(now) + 1
    moves = f'{MOVES} ' if now['moves'] else ''
    text = paint('1', f'{NOW} {n} {now["name"]}: {moves}{command(now)}')
    if now['why']:
        text += f'  ({now["why"]})'
    after = next((i for i in items[n:] if i['state'] in ('todo', 'free')), None)
    tail = f'{done} of {len(tracked)} done' + (f' \u00b7 next {after["name"]}' if after else '')
    return f'{text}   {paint("2", tail)}'


def checklist(items, colour=False):
    """Every stage, one line each: mark, name, command, why (astro status plan)."""
    if not items:
        return ['(no plan: the profile names no plan.yaml)']
    width = max(len(i['name']) for i in items)
    out = []
    for n, i in enumerate(items, 1):
        moves = MOVES if i['moves'] else ' '
        text = f'  {i["mark"]} {n:>2} {i["name"]:<{width}}  {moves} {command(i)}'
        if i['why']:
            text += f'   ({i["why"]})'
        if colour:
            code = {'done': '32', 'now': '1', 'skip': '2', 'todo': '0', 'free': '0'}[i['state']]
            text = f'\033[{code}m{text}\033[0m'
        out.append(text)
    out.append(f'  {TICK} done  {NOW} now  {TODO} to do  {SKIP} skipped  {MOVES} moves the robot  '
               '(advice only: any order works)')
    return out
