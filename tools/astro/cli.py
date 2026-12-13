"""astro: the one high-level tool. Every verb only composes plain ROS 2 (see `astro help`); robot facts come
from the robot profile's astro: section (config.py) and the files it names."""
import argparse
import concurrent.futures
import datetime
import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import sys
import tarfile
import threading
import time

from . import clock, config, fetch, field, rec, remote, stacks, status
from . import help as helping
from .engine import apply as applying
from .engine import log, procedures, results

VERBS = ('docs', 'start', 'on', 'use', 'env', 'up', 'down', 'logs', 'status', 'rec', 'mark', 'log', 'test', 'apply',
         'undo', 'bundle', 'sim', 'check', 'issue', 'sync', 'show', 'clock', 'update', 'snapshot', 'restore', 'help')
# Verbs that pick their own robot or none: they run whatever the shell's ROS domain (config.guard).
UNGUARDED = ('help', 'env', 'use', 'on', 'start', 'sim', 'update', '_choices')
HEADER = ('up', 'down', 'rec', 'test', 'apply', 'undo', 'bundle', 'show')   # one context line
# Hidden: `_choices KIND` prints a picker's choices (help.yaml choices_from).
CHOICES = ('test', 'apply', 'on', 'robots', 'stacks', 'options', 'check', 'bags', 'presets')
# Where each command runs on a computer without ROS is its help.yaml place: (where(), help.py placement).
# What a command run in the dev container keeps from this shell: the robot and astro's own switches.
CARRIED = ('ASTRO_HERE', 'ASTRO_NO_AUTOSTART', 'ASTRO_SIM', 'NO_COLOR', 'TERM')
STACKS_EVERY_S = 10.0       # astro status --watch: how often the stacks table (ssh to every host) refreshes
MARK_TIMEOUT = remote.MARK_TIMEOUT      # seconds a forwarded mark's ssh may take in the background
# The background half of a forwarded mark (remote.deliver_mark), run detached by this Python.
DELIVER = ('import sys; sys.path.insert(0, sys.argv[1]); from astro import config, remote; '
           'sys.exit(remote.deliver_mark(config.Robot(), sys.argv[2], sys.argv[3], sys.argv[4:]))')


def help_module():
    """help.py, with the robot profile's astro.help files as extra groups (main sets them)."""
    return helping


def help_files(robot):
    """(paths, {path: place}) of the robot profile's astro.help: each a path, or {file: PATH, place: host|home}
    (a tool installed on this computer runs where it is installed)."""
    paths, placed = [], {}
    for item in (robot.astro.get('help') or [] if robot else []):
        item = item if isinstance(item, dict) else {'file': item}
        path = remote.expand(item.get('file') or '')
        paths.append(path)
        if item.get('place'):
            placed[path] = str(item['place'])
    return paths, placed


def select(argv):
    """ARGV without a leading `--robot R` (or --robot=R), which becomes ASTRO_ROBOT: the robot is `--robot` >
    ASTRO_ROBOT > ASTRO_VESSEL (its old name: one line says so) > this machine's (config.Robot)."""
    if argv[:1] == ['--robot'] or argv[:1] and argv[0].startswith('--robot='):
        name = argv[0].partition('=')[2] if '=' in argv[0] else (argv[1] if argv[1:] else '')
        if not name:
            raise config.Error('--robot needs a robot name (astro --robot R VERB ...)')
        os.environ['ASTRO_ROBOT'] = name
        argv = argv[1:] if '=' in argv[0] else argv[2:]
    elif os.environ.get('ASTRO_VESSEL') and not os.environ.get('ASTRO_ROBOT'):
        print('astro: ASTRO_VESSEL is deprecated; use ASTRO_ROBOT (or astro --robot R)', file=sys.stderr)
    return argv


def load_robot():
    """(robot, error): the selected robot, loaded once for this process, its environment applied to this
    process (before any ROS import, so astro's own nodes join its domain); (None, the error) without one."""
    try:
        robot = config.Robot()
        env = robot.env()
    except config.Error as error:
        return None, error
    original = os.environ.get('ROS_DOMAIN_ID')
    os.environ.update(env)
    robot.shell_domain = original         # the shell's own, for config.guard
    return robot, None


def guard(robot):
    """config.guard against the shell's ROS_DOMAIN_ID as it was before astro applied the robot's."""
    shell = getattr(robot, 'shell_domain', None)
    config.guard(robot, {} if shell is None else {'ROS_DOMAIN_ID': shell})


def header(verb, robot):
    """One context line: astro VERB · robot R · domain D (· instance N) · state … · data …"""
    parts = [f'astro {verb}', f'robot {robot.name}', f'domain {robot.domain() if robot.domain() is not None else "-"}']
    if robot.is_sim:
        parts.append(f'instance {robot.instance}')
    if robot.astro.get('state'):
        parts.append(f'state {robot.state()}')
    parts.append(f'data {robot.data_root()}')
    return ' \u00b7 '.join(parts)


def env_lines(robot):
    """`astro env R`: one export line per variable of the robot (Robot.env)."""
    return [f'export {key}={shlex.quote(value)}' for key, value in robot.env(here=True).items()]


def use(robot):
    """`astro use R`: a shell here with the robot's environment (its prompt says [R:D]); exit returns."""
    env = dict(os.environ, **robot.env(here=True), __ASTRO_NET_ROBOT=robot.name)
    domain = robot.domain()
    env['PS1'] = f'[{robot.name}:{"-" if domain is None else domain}] ' + os.environ.get('PS1', r'\u@\h:\w\$ ')
    print(f'astro use: robot {robot.name} \u00b7 domain {"-" if domain is None else domain} (exit to leave)',
          file=sys.stderr, flush=True)
    os.execvpe('bash', ['bash', '-i'], env)


def verb_help(verb, more=False):
    module = help_module()
    packages, _ = module.discover()
    color = sys.stdout.isatty() and 'NO_COLOR' not in os.environ
    sys.stdout.write(module.text(packages, color=color, exact=('astro', verb), more=more))
    return 0


def test_needs(s, name):
    """The stacks `astro test NAME` needs: each test's own `needs` in the tests file when it names them, else
    the robot profile's astro.test_needs (none when unset)."""
    default = [str(n) for n in s.robot.astro.get('test_needs') or []]
    try:
        tests = s.spec.tests
        names = s.spec.expand(name)
    except Exception:                     # the tests file is read on astro.home; the profile's needs still hold
        names, tests = [], {}
    needs = []
    for test in names or [None]:
        own = (tests.get(test) or {}).get('needs') if test else None
        for need in (default if own is None else own):
            if str(need) not in needs:
                needs.append(str(need))
    return needs


def need_ros(verb):
    if not config.have_ros():
        raise config.Error(f'astro {verb} needs ROS: run it in the dev container (astro on HOST astro {verb} ...), '
                           'or set astro.home in the robot profile so astro forwards it there')


def where(place, here=False, ros=False, contained=False, home=''):
    """Where a command typed here runs, from its help.yaml PLACE: 'home' (the robot's astro.home: place home,
    the profile names one, no ROS here and not --here), 'here' (place host, or inside a container or with ROS),
    else 'container' (this computer's dev container: a computer without ROS only launches)."""
    if place == 'home' and home and not here and not ros:
        return 'home'
    return 'here' if place == 'host' or ros or contained else 'container'


def contained(args, robot, chosen):
    """`astro ARGS` again in this computer's dev container, for the same robot (CHOSEN: --robot or ASTRO_ROBOT
    as typed, else the one loaded here) and with astro's switches of this shell (CARRIED)."""
    name = chosen or (robot.name if robot is not None else '')
    env = {key: os.environ[key] for key in CARRIED if os.environ.get(key)}
    env.update({'ASTRO_ROBOT': name} if name else {})
    try:
        argv, code = remote.into_container(args, env)
    except config.Error as error:
        print(f'astro: {error}', file=sys.stderr)
        return 1
    if argv is None:
        return code
    dim = sys.stderr.isatty() and 'NO_COLOR' not in os.environ
    print('\033[2m(in the dev container)\033[0m' if dim else '(in the dev container)', file=sys.stderr, flush=True)
    sys.stdout.flush()
    os.execvp(argv[0], argv)


class NoChoice(Exception):
    """A picker had no terminal (the choices were printed) or nothing to choose from: exit 2."""


class Cancelled(Exception):
    """Esc in a picker: one line, exit 1."""


def choose(title, options, current=None, free=False):
    """The value picked from [(value, about)]: an arrow-key list on a terminal under TITLE (what is being
    chosen) that typing filters, CURRENT marked; FREE: a typed new value too; Cancelled on Esc. Without a
    terminal the choices are printed and NoChoice is raised."""
    value = help_module().pick(title, options, current=current, free=free)
    if value is None:
        raise Cancelled if (options or free) and sys.stdin.isatty() and sys.stdout.isatty() else NoChoice
    return value


def forward(robot, home, args, tty=None, env=None, capture=False):
    """Run `astro ARGS` on HOME, then send any pending marks. A mark goes in the background with its time
    (ssh killed after MARK_TIMEOUT s; when it fails the mark is kept pending, see remote.deliver_mark).
    CAPTURE: (exit code, its output, the host), with nothing printed (no terminal: a page to print later)."""
    if capture:
        host, argv, env = remote.home_words(robot, home, args, False, env)
        try:
            done = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        except KeyboardInterrupt:
            return 130, '', host
        if done.returncode == 0:
            remote.replay_marks(robot, home)
        return done.returncode, done.stdout, host
    tty = remote._tty() if tty is None else tty
    verb = args[0]
    sys.stdout.flush()                    # what this side printed (the stacks) comes first in a pipe too
    dim = sys.stderr.isatty() and 'NO_COLOR' not in os.environ
    if verb == 'mark':
        host, _ = remote.place(robot, home)
        print(f'\033[2m(on {host})\033[0m' if dim else f'(on {host})', file=sys.stderr)
        at = datetime.datetime.now().astimezone().isoformat(timespec='seconds')
        subprocess.Popen([sys.executable, '-c', DELIVER, str(config.WS / 'tools'), home, at, *args[1:]],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, start_new_session=True)
        return 0
    host, argv, env = remote.home_words(robot, home, args, tty, env)
    print(f'\033[2m(on {host})\033[0m' if dim else f'(on {host})', file=sys.stderr)
    if verb == 'test' and args[1:2] not in (['list'], ['status'], []):
        print(f'running on {host}; if the link drops the test continues \u2014 RC is the stop')
    try:
        code = subprocess.call(argv, env=env)
    except KeyboardInterrupt:
        return 130
    if code == 0:
        remote.replay_marks(robot, home)
    return code


def field_home(robot, here):
    """The profile's astro.home when sync/show must read the day's data there: set, reached over ssh (not this
    machine's own container), and not --here, ASTRO_HERE=1 or inside ROS."""
    home = robot.astro.get('home')
    if here or not home or config.have_ros():
        return None
    try:
        _, spec = remote.place(robot, str(home))
    except config.Error:
        return None
    return str(home) if spec['ssh'] else None


class Session:
    """The robot (loaded once, by main), its tests file and state, loaded on first use. Without a robot, the
    error that stopped it is raised where one is needed."""

    def __init__(self, robot=None, error=None):
        self._robot, self._error, self._spec = robot, error, None
        self.no_autostart = os.environ.get('ASTRO_NO_AUTOSTART') == '1'

    @property
    def robot(self):
        if self._robot is None:
            if self._error is None:
                self._robot, self._error = load_robot()
            if self._robot is None:
                raise self._error
        return self._robot

    @property
    def spec(self):
        if self._spec is None:
            self._spec = procedures.Spec(self.robot.path('tests'), config.find)
        return self._spec

    @property
    def root(self):
        return self.robot.data_root()

    @property
    def events(self):
        return self.robot.astro.get('events')

    def state(self):
        try:
            return applying.load_state(self.robot.state())
        except applying.Broken as error:      # never measured or applied against as if it were empty
            raise config.Error(str(error)) from None

    def rows(self):
        return results.statuses(self.spec.order(), self.root, self.state(), self.spec.defaults())

    def software(self):
        """{repo directory name: HEAD} of the workspace and the repo holding the tests file."""
        out = {}
        for where in (config.WS, Path(self.robot.path('tests')).parent):
            run = subprocess.run(['git', '-C', str(where), 'rev-parse', '--show-toplevel', 'HEAD'],
                                 capture_output=True, text=True)
            if run.returncode == 0:
                top, head = run.stdout.split()[:2]
                out[Path(top).name] = head
        return out


def choices(s, kind):
    """[(value, about)] for a picker: tests in ladder order with their status, unapplied results, ssh hosts
    and local robots, stacks, their with options, checklists, the home host's bags, or the bag presets."""
    if kind == 'test':
        rows = s.rows()
        out = [(name, f'{state:<8} {s.spec.layer(name)}') for name, state, _ in rows]
        return out + [(group, 'group: ' + ' '.join(items)) for group, items in s.spec.groups.items()]
    if kind == 'apply':
        return [(name, f'{result.get("date", "")} {result.get("time", "")}  {state}  '
                       f'{result.get("summary") or ""}'.rstrip())
                for name, state, result in s.rows()
                if result and result.get('status') == 'done' and result.get('changes') and not result.get('applied')]
    if kind == 'on':
        try:
            hosts = s.robot.hosts()
        except config.Error:
            hosts = {}
        out = [(name, f'{spec["address"]}  {" ".join(spec["roles"])}') for name, spec in hosts.items() if spec['ssh']]
        return out + [(name, 'local robot (here, with its environment)') for name in remote.local_robots()]
    if kind == 'robots':
        return [(name, '') for name in config.robot_names()]
    if kind == 'stacks':     # each with the command it runs (the profile's run:), as the help pages show it
        return [(st.name, f'on {st.host}: {st.run or "started elsewhere (run: null)"}'
                          + ('' if st.default else '  (not default)'))
                for st in stacks.parse(s.robot.astro).values()]
    if kind == 'options':
        return [(o, f'{st.name}: {args}') for st in stacks.parse(s.robot.astro).values() for o, args in st.options.items()]
    if kind == 'presets':
        return [(name, 'all topics but the excluded ones' if topics == 'all' else f'{len(topics)} topics')
                for name, topics in rec.presets(s.robot).items()]
    if kind == 'check':
        f = field.Field(s.robot)
        return [(p.stem, '') for p in sorted((f.dir / 'checklists').glob('*.md'))]
    if kind == 'bags':
        items = fetch.rows(fetch.search(s.robot, config.this_host(), say=lambda line: None))
        return list({b['id']: (b['id'], f'{b["host"]}  {fetch.size_text(b["size"])}') for b in items}.values())
    raise config.Error(f'no choices {kind!r} ({", ".join(CHOICES)})')


def print_choices(s, kind, here):
    """`astro _choices KIND`: one VALUE<TAB>about line each. Tests and results live on astro.home, so outside
    ROS those are asked there."""
    home = s.robot.astro.get('home') if kind in ('test', 'apply') else None
    if where('home', here, config.have_ros(), True, home) == 'home':
        _, argv, env = remote.home_words(s.robot, str(home), ['_choices', kind], False)
        done = subprocess.run(argv, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        sys.stdout.write(done.stdout)
        return done.returncode
    for value, about in choices(s, kind):
        print(f'{value}\t{about}' if about else value)
    return 0


def stacks_shown(s):
    """True when astro status shows a stacks table (the robot has stacks, the caller did not show them)."""
    return os.environ.get('ASTRO_NO_STACKS') != '1' and bool(s.robot.astro.get('stacks') or s.robot.astro.get('stacks_file'))


def stack_lines(s):
    """The stacks table for astro status ([] without stacks, or when the caller already showed them)."""
    if not stacks_shown(s):
        return []
    try:
        return stacks.table(stacks.rows(s.robot))
    except config.Error as error:
        return [f'({error})']


# ---- verbs ---------------------------------------------------------------------------------------

def cmd_test(s, args):
    spec = s.spec
    if not args.name:
        nxt = results.next_step(s.rows()).split()
        args.name = choose('Pick a test to run (ladder order; * is next):', choices(s, 'test'),
                           nxt[-1] if nxt[:2] == ['astro', 'test'] else None)
    if args.name == 'list':
        width = max(map(len, spec.tests), default=0)
        for name in spec.order():
            test = spec.tests[name]
            print(f'{name:<{width}}  {spec.layer(name):<16} {test["type"]:<7} {test.get("axis") or ""}')
        for group, items in spec.groups.items():
            print(f'group {group}: {" ".join(items)}')
        spaces = ', '.join(f'{k} (amp {v.get("amp")})' for k, v in spec.spaces.items())
        print(f'spaces: {spaces}')
        return 0
    if args.name == 'status':
        rows = s.rows()
        width = max((len(r[0]) for r in rows), default=0)
        step = results.next_step(rows)
        for name, state, result in rows:
            when = f'{result.get("date", "")} {result.get("time", "")}' if result else ''
            summary = (result or {}).get('summary') or (result or {}).get('reason') or ''
            arrow = '->' if step.split()[-1:] == [name] else '  '
            print(f'{arrow} {name:<{width}}  {state:<8} {spec.layer(name):<16} {when:<19} {summary}'[:200])
        print(f'next: {step}')
        return 0
    need_ros('test')
    try:
        names = spec.expand(args.name)
    except KeyError:
        raise config.Error(f'no test or group {args.name!r} (astro test list)') from None
    if not s.no_autostart:
        code = stacks.ensure(s.robot, s.root, f'test {args.name}', test_needs(s, args.name))
        if code:
            return code
    from .engine.runner import Runner
    ctx = procedures.Context(spec, s.robot.state(), s.root, s.events, s.robot.sim_time(), Runner)
    ctx.software = s.software()
    group = args.name not in spec.tests
    waiting = []                          # (test, its changes): measured here or before, not yet applied
    for name in names:
        if group:
            state, defaults = s.state(), spec.defaults()
            result = results.latest(s.root, name)
            status_now = results.classify(result, state, defaults)
            if status_now == 'measured' and result.get('changes'):
                waiting.append((name, result['changes']))
            if status_now in ('measured', 'applied'):
                continue                  # already measured on the current state
            blocking = [w for w, changes in waiting if any(results.touches(c['key'], spec.tests[name].get('upstream'))
                                                           for c in changes)]
            if blocking:
                print(f'apply {" and ".join(blocking)} first ({name} depends on them): '
                      + '; '.join(f'astro apply {w}' for w in blocking)
                      + f', then run astro test {args.name} again (it resumes at {name})')
                return 0
        # a test with `rec: PRESET` records a bag while it runs, unless one is recording already
        preset = spec.tests[name].get('rec')
        recording = bool(preset) and not rec.running(s.root)
        # the recorder starts while the test's node comes up; the test starts once it records
        ctx.before_start = rec.start(s.robot, [str(preset), name], wait=False) if recording else None
        bag = (rec.running(s.root) or (None, None))[1]       # the bag this test lands in, started here or not
        path = None
        try:
            path = procedures.run(ctx, name, args.space, args.amp)
            done = config.load_yaml(path) or {}
            if done.get('changes'):
                waiting.append((name, done['changes']))
        except procedures.Abort as error:
            print(f'{name}: aborted: {error}', file=sys.stderr)
            field.auto(s.robot, 'test', name, str(error))
            return 1
        except KeyboardInterrupt:
            print(f'\n{name}: stopped, neutral sent', file=sys.stderr)
            return 130
        finally:
            if recording:
                rec.stop(s.robot)
            if bag and path:                  # the result's quality problems go into the bag's ISSUES.yaml
                done = config.load_yaml(path) or {}
                quality = done.get('quality') or {}
                rec.note_issues(bag, f'astro test {name}', [dict(what=p['what'], fix=p['fix'])
                                                            for p in quality.get('problems') or []],
                                result=str(path), quality=quality.get('score'), summary=done.get('summary'))
    if waiting:                           # what this run measured comes first: apply it before anything else
        print(f'next: astro apply {waiting[-1][0]}')
        return 0
    rows = s.rows()
    print(f'next: {results.next_step(rows)}')
    return 0


def find_result(s, what):
    path = Path(what)
    if path.suffix == '.yaml' and path.exists():
        data = config.load_yaml(path)
        return dict(data, path=str(path))
    result = results.latest(s.root, what)
    if not result:
        raise config.Error(f'no result for {what!r} under {s.root} (astro test {what})')
    return result


def cmd_apply(s, args):
    if not args.result:
        options = choices(s, 'apply')
        if not options:
            print('nothing measured waits to be applied (astro test status)')
            return 0
        args.result = choose('Pick a result to apply (measured, not yet applied):', options)
    result = find_result(s, args.result)
    name = result['test']
    if result.get('status') != 'done':
        raise config.Error(f'{name}: the latest run was {result.get("status")} ({result.get("reason", "")}); '
                           f'run astro test {name} again')
    if not result.get('changes'):
        print(f'{name}: nothing to apply')
        return 0
    spec, state_path = s.spec, s.robot.state()
    defaults = spec.defaults()
    status_now = results.classify(result, s.state(), defaults)
    if status_now == 'stale':
        print(f'warning: {name} ran on a state whose upstream keys have changed since (stale)')
    if status_now == 'applied':
        print(f'note: {name} ({result["time"]}) was applied before; applying it again')
    live = list(result.get('live') or [])
    try:
        backup, diffs = applying.apply(state_path, result['changes'], defaults, s.robot.astro.get('check'),
                                       spec.axes, live, test=name, result=result['path'])
    except applying.Broken as error:
        raise config.Error(str(error)) from None
    except applying.Refused as error:
        log.write(s.root, 'apply', f'{name}  refused by the check, state unchanged', s.events)
        field.auto(s.robot, 'apply', name, str(error))
        raise config.Error(str(error)) from None
    layer = result.get('layer') or ''
    if backup is None:
        print(f'  {layer}: unchanged ({state_path} already holds these values)')
        results.mark_applied(result['path'], '')
        print(f'next: {results.next_step(s.rows())}')
        return 0
    keys = '; '.join(f'{key} {procedures.fmt(old)} -> {procedures.fmt(new)}' for key, old, new in diffs)
    log.write(s.root, 'apply', f'{name}  {keys}  backup {backup.name}', s.events)
    print(f'  {layer}: written to {state_path} (astro undo can reverse it)')
    results.mark_applied(result['path'], backup.name)
    for line in applying.set_live(live, state_path, defaults) if config.have_ros() else (
            ['not live: no ROS here; applies at the next launch'] if live else []):
        print('  ' + line)
    if result.get('restart'):
        print(f'  to use this, restart: {result["restart"]}')
    print(f'next: {results.next_step(s.rows())}')
    return 0


def when(entry, today=None):
    """An apply's time: the clock time today, else the date too."""
    day, _, clock_time = entry['time'].partition(' ')
    return clock_time if day == f'{today or datetime.date.today():%Y-%m-%d}' else entry['time']


def shown(value):
    return 'unset' if value is None else procedures.fmt(value)


def short(value, width=24):
    text = shown(value)
    return text if len(text) <= width else text[:width - 1] + '\u2026'


def undo_rows(entries):
    """[(value, about)]: one row per apply, newest first; the value its test name then its time (unique),
    the about the keys it changed and how many."""
    out, seen = [], set()
    for entry in entries:
        value = f'{entry.get("test") or "?"}  {when(entry)}'
        while value in seen:
            value += "'"
        seen.add(value)
        keys = [f'{k["label"]} {short(k["old"])} \u2192 {short(k["new"])}' for k in entry['keys']]
        about = keys[0] + (f'  (+{len(keys) - 1} more)' if len(keys) > 1 else '') if keys else ''
        about += f'  ({len(keys)} key{"s" if len(keys) != 1 else ""})'
        out.append((value, about + (f'  [undone {when(dict(entry, time=entry["undone"]))}]'
                                    if entry.get('undone') else '')))
    return out


def applied_at(entry, today=None):
    """When an apply was made, in words: 14:12 today, else 2026-11-23 14:12."""
    day, _, clock_time = entry['time'].partition(' ')
    return f'{clock_time[:5]} today' if day == f'{today or datetime.date.today():%Y-%m-%d}' \
        else f'{day} {clock_time[:5]}'


def ask(question):
    try:
        return input(f'{question} [y/N] ').strip().lower() in ('y', 'yes')
    except EOFError:
        return False


def cmd_undo(s, args):
    state_path = s.robot.state()
    entries = applying.history(state_path)
    tty = sys.stdin.isatty() and sys.stdout.isatty()
    if args.listing or not (args.last or tty):
        for value, about in undo_rows(entries):
            print(f'  {value}  {about}')
        if not entries:
            print(f'no applies recorded next to {state_path}')
        return 0 if args.listing else 2
    pending = [e for e in entries if not e.get('undone')]
    if not pending:
        print('nothing to undo: no apply recorded that is not undone yet (astro undo --list)')
        return 0
    if args.last:
        entry = pending[0]
    else:
        rows = undo_rows(pending)
        picked = choose('Pick an apply to undo (newest first):', rows)
        entry = pending[[v for v, _ in rows].index(picked)]
    defaults = s.spec.defaults()
    name, at = entry.get('test') or '?', when(entry)
    result = f' (result {entry["result"]})' if entry.get('result') else ''
    print(f'Undo: {name}, applied {applied_at(entry)}{result}')
    skip = []
    planned = applying.plan(state_path, entry, defaults)
    width = max((len(item['label']) for item, _, _ in planned), default=0)
    for item, now, later in planned:
        print(f'  {item["label"]:<{width}}   now {shown(now)}  \u2192  back to {shown(item["old"])}')
        if now == item['new']:
            continue
        since = ', '.join(f'{o.get("test") or "?"} ({when(o)})' for o in later) or 'a hand edit'
        print(f'    changed since by {since}; this apply wrote {shown(item["new"])}')
        if args.last or not tty:
            print('    skipped (run astro undo on a terminal to choose)')
            skip.append(item['label'])
        elif not ask('    restore it anyway?'):
            print('    skipped')
            skip.append(item['label'])
    if not args.last and not ask(f'Restore these values on the robot ({state_path.name})?'):
        print('nothing changed')
        return 1
    try:
        done = applying.revert(state_path, entry, defaults, s.robot.astro.get('check'), skip)
    except applying.Broken as error:
        raise config.Error(str(error)) from None
    except applying.Refused as error:
        log.write(s.root, 'apply', f'not undone: {name} (applied {at})  refused by the check, state unchanged',
                  s.events)
        raise config.Error(str(error)) from None
    if not done:
        print('  nothing to restore: the state already holds those values')
        return 0
    keys = '; '.join(f'{label} \u2192 {shown(value)}' for label, _, value in done)
    log.write(s.root, 'apply', f'undone: {name} (applied {at}): {keys}', s.events)
    if not skip:
        results.unmark_applied(s.root, entry['backup'])
    print(f'undone: {name} (applied {applied_at(entry).removesuffix(" today")}), restored in {state_path}')
    live = entry.get('live') or []
    for line in applying.set_live(live, state_path, defaults) if config.have_ros() else (
            ['not live: no ROS here; applies at the next launch'] if live else []):
        print('  ' + line)
    return 0


def cmd_bundle(s, args):
    day = log.day_dir(s.root)
    out = day / f'bundle-{datetime.datetime.now():%H%M%S}.tgz'
    day.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out, 'w:gz') as tar:
        state = s.robot.state()
        if state.exists():
            tar.add(state, arcname=f'state/{state.name}')
        try:
            tar.add(s.robot.path('tests'), arcname='state/tests.yaml')
        except config.Error:
            pass
        for item in ('log.txt', 'results'):
            if (day / item).exists():
                tar.add(day / item, arcname=f'{day.name}/{item}')
        if args.bags and (day / 'bags').exists():
            tar.add(day / 'bags', arcname=f'{day.name}/bags')
    print(out)
    nxt = s.robot.astro.get('bundle_next')
    if nxt:
        print(str(nxt).replace('{bundle}', str(out)))
    return 0


def cmd_status(s, args):
    def nxt():
        try:
            return s.spec, results.next_step(s.rows())
        except config.Error as error:
            return None, str(error)
    if args.json:
        spec, step = nxt()
        out = status.data(s.robot, step)
        if stacks_shown(s):
            try:
                out['stacks'] = [dict(zip(('name', 'state', 'host', 'uptime', 'rates', 'log'), r[:6]))
                                 for r in stacks.rows(s.robot)]
            except config.Error as error:
                out['stacks'] = [{'error': str(error)}]
        print(json.dumps(out, default=str))
        return 0
    if not args.watch:
        spec, step = nxt()
        print(status.page(s.robot, spec, step, stack_lines=lambda: stack_lines(s), only=args.only))
        return 0
    # --watch: read-only, one sampler kept across redraws; the stacks (ssh to every host) refresh in the
    # background every STACKS_EVERY_S so a redraw never waits on them. Ctrl-C quits.
    shown, lock = [[]], threading.Lock()

    def refresh():
        while True:
            lines = stack_lines(s)
            with lock:
                shown[0] = lines
            time.sleep(STACKS_EVERY_S)
    threading.Thread(target=refresh, daemon=True).start()
    while True:
        spec, step = nxt()
        with lock:
            lines = list(shown[0])
        text = status.page(s.robot, spec, step, stack_lines=lines, watch=True, only=args.only)
        sys.stdout.write('\033[H\033[J' + text + '\n(read-only; Ctrl-C quits)\n')
        sys.stdout.flush()
        time.sleep(0.2)


def cmd_log(s, args):
    lines = log.read(s.root)
    for line in lines[-args.n:] if args.n else lines:
        print(line)
    return 0


def entry_host(robot, command, here, me, inside):
    """(host, spec) a help.yaml command with `host:` is forwarded to, or None to run it here: --here, no host,
    or already inside a container on that host."""
    if here or not command.get('host'):
        return None
    host, spec = remote.place(robot, command['host'])
    return None if remote.is_here(host, spec, me) and inside else (host, spec)


def fill(module, command, args, pick=None):
    """ARGS with the missing required positional params that have choices (or choices_from) picked, on a
    terminal (else the choices are printed and NoChoice raised): asked in module.ask_order (a param whose
    choices_from names {other} after that other, with its value), appended in the declared order."""
    pick = pick or choose
    given = [a for a in args if not a.startswith('-')]
    positional = [p for p in command['params'] if p['form'] == 'positional']
    values = {p['name']: value for p, value in zip(positional, given)}
    todo = []
    for param in positional[len(given):]:
        if not ((param.get('choices') or param.get('choices_from')) and module.is_required(param)):
            break
        todo.append(param)
    for param in module.ask_order(todo):
        options = module.param_choices(command, param, values)
        values[param['name']] = pick(f'Pick the {param["name"]} for astro {command["name"]}'
                                     + (f' ({param["description"]})' if param.get('description') else '') + ':',
                                     options, current=shown_default(module, param), free=bool(param.get('free')))
    return list(args) + [values[p['name']] for p in todo]


def shown_default(module, param):
    return module.shown(param['default'], param) if 'default' in param else None


def dispatch_env(command=None):
    """The env a help.yaml command runs with: this process's (main applied the robot's); but a command run through
    the sim backend (its run line starts with the sim profile's astro.sim, e.g. crane sim) gets the sim robot's,
    as astro sim does, so a sim never sees another robot's ROS_DOMAIN_ID or state."""
    env = dict(os.environ)
    env.setdefault('ROS_WS', str(config.WS))
    local = str(remote.local_bin())          # crane and other installed tools, when this shell's PATH lacks it
    if local not in env.get('PATH', '').split(os.pathsep):
        env['PATH'] = os.pathsep.join(p for p in (env.get('PATH'), local) if p)
    robot = sim_backend_robot(command) if command else None
    if robot is not None:
        env.update(robot.env())
    return env


def choices_run(command, line):
    """(argv, env) a picker's choices_from LINE runs with: bash here in the env COMMAND runs with (dispatch_env);
    on a computer without ROS (help.MOVED), in the dev container for the robot of that env, unless COMMAND runs
    on this computer (place host; one with host: is forwarded to a robot computer with ROS, so its choices need
    the workspace too); with no running container, nothing (no choices; the command says why)."""
    env = dispatch_env(command)
    if not helping.MOVED or command['place'] == 'host':
        return ['bash', '-c', line], env
    container = config.dev_container()
    if not container:
        return ['true'], env
    robot = {'ASTRO_ROBOT': env['ASTRO_ROBOT']} if env.get('ASTRO_ROBOT') else {}
    return remote.container_words(container, ['bash', '-c', line], robot, tty=False), None


def sim_backend_robot(command):
    """The sim robot when COMMAND's run line is its astro.sim backend (or a verb of it), else None."""
    try:
        robot = remote.sim_robot()
    except config.Error:
        return None
    def words(text):                      # a default may hold $HOME itself: expand twice, compare real paths
        out = remote.backend_words(remote.expand(text or ''))
        return [os.path.realpath(out[0]), *out[1:]] if out else []
    backend, run = words(robot.astro.get('sim')), words(command.get('run'))
    return robot if backend and run[:len(backend)] == backend else None


def crane_missing(word):
    """One line naming how to install crane, when WORD is crane and no crane help.yaml was found."""
    if word != 'crane':
        return None
    found = shutil.which('crane') or shutil.which('crane', path=str(remote.local_bin()))
    if found:                             # a crane from before it linked its root for host tools
        return (f'astro: crane ({found}) does not list its commands for astro yet (no {CRANE_HELP}); update it: '
                f'crane update, or its install line: {CRANE_INSTALL}')
    return f'astro: crane is not installed here; install it: {CRANE_INSTALL}'


CRANE_HELP = '~/.local/share/crane/root/help.yaml'   # crane's install points root at the install `crane` runs
CRANE_INSTALL = ('curl -fsSL https://github.com/1unarzDev/crane_sim/releases/latest/download/install.sh | bash -s -- '
                 '--release (or for development: git clone https://github.com/1unarzDev/crane_sim.git ~/crane_sim && '
                 '~/crane_sim/install.sh; a checkout and a release live side by side, crane doctor says which runs)')


def nouns(packages, word):
    """[(package, command)] whose name starts with WORD and a space: the subcommands of a noun."""
    return [(p, c) for p in packages for c in p['commands'] if c['name'].startswith(word + ' ')]


def dispatch(argv, s):
    """`astro NAME [args]`: the help.yaml command whose name is the longest prefix of argv. A noun alone
    (astro thrusters) lists its subcommands; a command with `host:` runs there, forwarded like the ROS verbs.
    S: the Session (its robot)."""
    module = help_module()
    packages, _ = module.discover()
    best = None
    for package in packages:
        for command in package['commands']:
            words = command['name'].split()
            if argv[:len(words)] == words and (best is None or len(words) > len(best[0])):
                best = (words, command)
    if not best:
        subs = nouns(packages, argv[0])
        if not subs:
            print(crane_missing(argv[0]) or f'astro: no verb or help.yaml command {argv[0]!r} (astro help)',
                  file=sys.stderr)
            return 2
        width = max(len(c['name']) for _, c in subs)
        for _, c in subs:          # one line each, like the overview: the moves marker, the name, its short
            mark = module.MOVES if c.get('control') else ' '
            print(f'{mark} astro {c["name"]:<{width}}  {module.short(c)}')
        print(f'astro help {argv[0]} COMMAND for its options')
        return 0
    words, command = best
    rest = argv[len(words):]
    if any(a in ('-h', '--help') for a in rest):     # help asked: never run the command
        package = next(p['package'] for p in packages if command in p['commands'])
        sys.stdout.write(module.text(packages, exact=(package, command['name']),
                                     more=any(a in ('--more', '-v') for a in rest)))
        return 0
    if command['run'].startswith('astro '):
        print(f'astro: {command["name"]} is an astro verb', file=sys.stderr)
        return 2
    here = os.environ.get('ASTRO_HERE') == '1'
    stacked = command['needs'] or command['conflicts']
    off = '--here' in rest or os.environ.get('ASTRO_NO_AUTOSTART') == '1'   # --here: no needs/conflicts either
    if (command['host'] or stacked) and '--here' in rest:
        rest, here = [a for a in rest if a != '--here'], True
    try:
        rest = fill(module, command, rest)
        robot = s.robot if stacked or command['host'] else s._robot      # needed, or loaded when there is one
        if robot is not None and sim_backend_robot(command) is None:     # the sim backend gets the sim's env
            guard(robot)
        if stacked and not off:           # its stacks first: conflicts stopped, needs started
            code = stacks.ensure(robot, robot.data_root(), command['name'], command['needs'], command['conflicts'])
            if code:
                return code
        target = None
        if command['host'] and not here:
            target = entry_host(robot, command, here, config.this_host(), remote.in_container())
    except NoChoice:
        return 2
    except Cancelled:
        print(f'astro {command["name"]}: cancelled, nothing run', file=sys.stderr)
        return 1
    except config.Error as error:
        print(f'astro {command["name"]}: {error}', file=sys.stderr)
        return 1
    line = command['run'] + ''.join(' ' + shlex.quote(a) for a in rest)
    if target:
        host, spec = target
        # the container's own view of this robot's (and sim instance's) data dir, e.g. for trial home
        line = f'export ASTRO_DATA={stacks.robot_data(robot)}; {line}'
        dim = sys.stderr.isatty() and 'NO_COLOR' not in os.environ
        print(f'\033[2m(on {host})\033[0m' if dim else f'(on {host})', file=sys.stderr)
        tty = remote._tty()
        try:
            if remote.is_here(host, spec):           # this machine, outside its container: exec into it
                argv_, env = remote.local_words(robot, spec['container'], line, tty)
            else:
                argv_, env = remote.ssh_command(robot, host, spec, [line], tty), None
            return run_logged(s, command['name'], argv_, env, plain=command.get('interactive'))
        except config.Error as error:
            print(f'astro {command["name"]}: {error}', file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 130
    return run_logged(s, command['name'], ['bash', '-c', line], dispatch_env(command),
                      plain=command.get('interactive'))


def data_root(s):
    """The robot's data dir; without a robot (or a stand-in without one), the user's state dir."""
    try:
        return Path(s.robot.data_root())
    except Exception:
        return Path.home() / '.local' / 'state' / 'astro'


def run_logged(s, name, argv, env=None, plain=False):
    """Run a help.yaml command with everything it prints also kept in <data>/<date>/logs/NAME-HHMMSS.log (a
    pty through `script`, so colours, redraws and Ctrl-C behave as before), and say where in the day's log.
    Without `script` or a writable data dir it runs unlogged; PLAIN (an interactive entry: raw keys, full
    screen) runs straight in the terminal, its start still noted in the day's log."""
    import shutil
    if plain:
        try:
            log.write(data_root(s), 'cmd', f'{name} (interactive, not logged)', echo=False)
        except Exception:
            pass
        try:
            return subprocess.call(argv, env=env)
        except KeyboardInterrupt:
            return 130
    root = data_root(s)
    try:
        directory = log.day_dir(root) / 'logs'
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f'{name.replace(" ", "-")}-{datetime.datetime.now():%H%M%S}.log'
        log.write(root, 'cmd', f'{name} -> logs/{path.name}', echo=False)
    except OSError:
        path = None
    try:
        if path and shutil.which('script') and sys.stdout.isatty():
            return subprocess.call(['script', '-qefc', shlex.join(argv), str(path)], env=env)
        if path:                          # no terminal: tee, keeping the command's exit status
            return subprocess.call(['bash', '-c', f'{shlex.join(argv)} 2>&1 | tee -a {shlex.quote(str(path))}; '
                                    'exit ${PIPESTATUS[0]}'], env=env)
        return subprocess.call(argv, env=env)
    except KeyboardInterrupt:
        return 130


def parser():
    p = argparse.ArgumentParser(prog='astro', add_help=False)
    sub = p.add_subparsers(dest='verb')
    sub.add_parser('start', add_help=False)
    on = sub.add_parser('on', add_help=False)
    on.add_argument('host', nargs='?')
    on.add_argument('cmd', nargs=argparse.REMAINDER)
    u = sub.add_parser('up', add_help=False)
    u.add_argument('names', nargs='*')
    u.add_argument('--with', dest='options', action='append', default=[])
    u.add_argument('--force', action='store_true')    # start even when it runs outside astro
    sub.add_parser('down', add_help=False).add_argument('names', nargs='*')
    g = sub.add_parser('logs', add_help=False)
    g.add_argument('name', nargs='?')
    g.add_argument('-f', dest='follow', action='store_true')
    st = sub.add_parser('status', add_help=False)
    st.add_argument('--watch', action='store_true')
    st.add_argument('--json', action='store_true')
    st.add_argument('only', nargs='*')
    r = sub.add_parser('rec', add_help=False)
    r.add_argument('action', choices=('start', 'stop', 'ls', 'fetch', 'sync'))
    r.add_argument('words', nargs='*')
    m = sub.add_parser('mark', add_help=False)
    m.add_argument('text', nargs='+')
    m.add_argument('--at')                       # a forwarded or pending mark's original time (ISO)
    sub.add_parser('log', add_help=False).add_argument('-n', type=int, default=0)
    t = sub.add_parser('test', add_help=False)
    t.add_argument('name', nargs='?')
    t.add_argument('--space', default='large')
    t.add_argument('--amp', type=float)
    sub.add_parser('apply', add_help=False).add_argument('result', nargs='?')
    u = sub.add_parser('undo', add_help=False)
    u.add_argument('--last', action='store_true')
    u.add_argument('--list', dest='listing', action='store_true')
    sub.add_parser('bundle', add_help=False).add_argument('--bags', action='store_true')
    sim = sub.add_parser('sim', add_help=False)
    sim.add_argument('action')   # passed to the backend (up, down, status, check, restart …)
    sim.add_argument('args', nargs=argparse.REMAINDER)
    c = sub.add_parser('check', add_help=False)
    c.add_argument('name', nargs='?')
    c.add_argument('--list', dest='listing', action='store_true')
    i = sub.add_parser('issue', add_help=False)
    i.add_argument('text', nargs='+')
    i.add_argument('--label', dest='labels', action='append', default=[])
    sub.add_parser('sync', add_help=False).add_argument('--pack')   # DATE: the day's tar for a remote sync
    sub.add_parser('show', add_help=False).add_argument('date', nargs='?')
    sub.add_parser('docs', add_help=False)
    sub.add_parser('clock', add_help=False).add_argument('--fix', action='store_true')
    for name in ('snapshot', 'restore'):
        sn = sub.add_parser(name, add_help=False)
        sn.add_argument('--host', action='append')
        if name == 'snapshot':
            sn.add_argument('label', nargs='?')
            sn.add_argument('--list', action='store_true')
            sn.add_argument('--ws', default='')
        else:
            sn.add_argument('id', nargs='?')
            sn.add_argument('--dry-run', action='store_true')
    up = sub.add_parser('update', add_help=False)
    up.add_argument('--dry-run', action='store_true')
    up.add_argument('--no-build', action='store_true')
    return p


def rec_fetch(s, args):
    """`astro rec fetch ...` (fetch.main), with astro's one-line failures."""
    try:
        return fetch.main(s.robot, args, choose)
    except NoChoice:
        return 2
    except (Cancelled, fetch.Cancelled):
        print('astro rec fetch: cancelled, nothing copied', file=sys.stderr)
        return 1
    except config.Error as error:
        print(f'astro rec fetch: {error}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        argv = select(argv)
    except config.Error as error:
        print(f'astro: {error}', file=sys.stderr)
        return 2
    if not argv or argv[0] in ('-h', '--help'):
        argv = ['help', '--list']
    verb = argv[0]
    asked = verb in ('use', 'env') and argv[1:2] and not argv[1].startswith('-')
    if asked:                             # astro use R / astro env R: R as if --robot R
        os.environ['ASTRO_ROBOT'] = argv[1]
    chosen = os.environ.get('ASTRO_ROBOT', '')
    robot, error = load_robot()           # once, before anything imports ROS
    helping.EXTRA, helping.PLACED = help_files(robot)
    helping.CHOICES_RUN = choices_run     # a picker's choices_from runs where and as its command does
    helping.ROBOT = robot                 # its day plan groups the help overview
    s = Session(robot, error)
    here = os.environ.get('ASTRO_HERE') == '1'
    ros, inside = config.have_ros(), remote.in_container()
    helping.MOVED = not (ros or inside)
    if verb == '_choices':
        if '--here' in argv:
            argv, here = [a for a in argv if a != '--here'], True
        try:
            return print_choices(s, argv[1] if argv[1:] else '', here)
        except config.Error as error:
            print(f'astro _choices: {error}', file=sys.stderr)
            return 1
    asks_help = verb == 'help' or any(a in ('-h', '--help') for a in argv[1:])      # help text runs anywhere
    place = 'host' if asks_help else helping.placement(help_module().discover()[0], argv)
    home = ''
    if place == 'home':
        try:
            home = s.robot.astro.get('home') or ''
        except config.Error:              # no robot here: the container says why
            pass
    spot = where(place, here or '--here' in argv, ros, inside, home)
    if spot == 'container':
        try:
            if verb not in UNGUARDED and robot is not None:
                guard(robot)              # this shell's domain, refused before the container is asked
        except config.Error as error:
            print(f'astro {verb}: {error}', file=sys.stderr)
            return 1
        return contained(argv, robot, chosen)
    if verb not in VERBS:
        return dispatch(argv, s)
    if verb == 'help':
        return help_module().main(argv[1:])
    if any(a in ('-h', '--help') for a in argv[1:]) and (verb != 'on' or argv[1:2] in (['-h'], ['--help'])):
        sub = argv[1] if verb == 'rec' and argv[1] in ('start', 'stop', 'ls', 'fetch', 'sync') else None
        return verb_help(f'rec {sub}' if sub else verb, any(a in ('--more', '-v') for a in argv[1:]))
    if verb in ('use', 'env'):
        if robot is None:
            print(f'astro {verb}: {error}', file=sys.stderr)
            return 1
        if verb == 'env':
            print('\n'.join(env_lines(robot)))
            return 0
        return use(robot)
    if verb == 'rec' and argv[1:2] == ['fetch']:          # runs here: it searches every computer itself
        return rec_fetch(s, argv[2:])
    if verb == 'rec' and argv[1:2] == ['sync']:           # runs here: it pulls from every robot computer
        from . import sync
        try:
            return sync.main(s.robot, argv[2:])
        except config.Error as error:
            print(f'astro rec sync: {error}', file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 130
    flag_here = '--here' in argv
    if place == 'home' and flag_here:
        argv, here = [a for a in argv if a != '--here'], True
    args = parser().parse_args(argv)
    s.no_autostart = s.no_autostart or flag_here
    try:
        if verb not in UNGUARDED:
            guard(s.robot)
        if spot == 'home':
            home = s.robot.astro.get('home')
            if verb == 'status' and args.json and stacks_shown(s):
                # the stacks from here (as ssh reaches them), merged into home's JSON
                with concurrent.futures.ThreadPoolExecutor(1) as pool:
                    found = pool.submit(stacks.rows, s.robot)
                    code, page, host = forward(s.robot, str(home), argv, env={'ASTRO_NO_STACKS': '1'},
                                               capture=True)
                    try:
                        out = json.loads(page.strip().splitlines()[-1])
                    except (ValueError, IndexError):
                        out = {'error': f'no JSON from {host}', 'raw': page[-500:]}
                    try:
                        out['stacks'] = [dict(zip(('name', 'state', 'host', 'uptime', 'rates', 'log'), r[:6]))
                                         for r in found.result()]
                    except config.Error as error:
                        out['stacks'] = [{'error': str(error)}]
                out['on'] = host
                print(json.dumps(out, default=str))
                return code
            if verb == 'status' and not args.watch and stacks_shown(s):
                # the stacks from here (as ssh reaches them), measured while home makes the rest of the page
                with concurrent.futures.ThreadPoolExecutor(1) as pool:
                    shown = pool.submit(stack_lines, s)
                    code, page, host = forward(s.robot, str(home), argv, env={'ASTRO_NO_STACKS': '1'},
                                               capture=True)
                    print('\n'.join(status.stacks_block(shown.result())), flush=True)
                dim = sys.stderr.isatty() and 'NO_COLOR' not in os.environ
                print(f'\033[2m(on {host})\033[0m' if dim else f'(on {host})', file=sys.stderr, flush=True)
                sys.stdout.write(page)
                return code
            if verb == 'test' and args.name not in (None, 'list', 'status') and not s.no_autostart:
                code = stacks.ensure(s.robot, s.root, f'test {args.name}', test_needs(s, args.name))
                if code:
                    return code
                s.no_autostart = True     # resolved here, once: not again on home
            return forward(s.robot, str(home), argv,
                           env={'ASTRO_NO_AUTOSTART': '1'} if s.no_autostart else None)
        if verb in HEADER and not (verb == 'test' and args.name == 'list'):
            # with --json stdout is the JSON alone; the context line goes to stderr
            print(header(verb, s.robot), file=sys.stderr if getattr(args, 'json', False) else sys.stdout)
        if verb == 'start':
            return remote.start(robot=s._robot)
        if verb == 'on':
            return remote.on(s._robot, args.host or choose('Pick a host to open a shell on:', choices(s, 'on'),
                                                 config.this_host()), args.cmd)
        if verb == 'sim':
            try:
                return remote.sim(args.action, args.args)
            except FileNotFoundError as error:      # the backend's program is not on this machine
                if remote.in_container():           # crane is installed on the computer, not in its container
                    print(f'astro sim: the sim backend ({error.filename}) runs on the computer, not in this '
                          f'container: run astro sim {args.action} in a terminal outside it', file=sys.stderr)
                else:
                    print(f'astro sim: the sim backend is not installed ({error.filename}); install crane: '
                          f'{CRANE_INSTALL}', file=sys.stderr)
                return 2
        if verb == 'up':
            return stacks.main_up(s.robot, s.root, args)
        if verb == 'down':
            return stacks.down(s.robot, s.root, args.names)
        if verb == 'logs':
            return stacks.logs(s.robot, args.name or choose('Pick a stack to show its log:', choices(s, 'stacks')),
                               args.follow)
        if verb == 'check':
            return field.check(s.robot, args.name or choose('Pick a checklist to go through:', choices(s, 'check')),
                               args.listing)
        if verb == 'clock':
            return clock.main(s.robot, config.this_host(), args.fix)
        if verb == 'update':
            from . import update
            return update.main(s._robot, args.dry_run, args.no_build)
        if verb in ('snapshot', 'restore'):
            from . import snapshot
            return snapshot.main(s.robot, args)
        if verb == 'issue':
            return field.issue(s.robot, ' '.join(args.text), args.labels)
        if verb == 'sync':
            if args.pack:
                return field.pack(s.robot, args.pack, sys.stdout.buffer)
            return field.sync(s.robot, field_home(s.robot, here))
        if verb == 'show':
            return field.show(s.robot, args.date, field_home(s.robot, here))
        if verb == 'docs':
            from . import docs
            return docs.main(s.robot)
        if verb == 'mark':
            log.write(s.root, 'mark', ' '.join(args.text), s.events,
                      when=remote.mark_time(args.at) if args.at else None)
            return 0
        if verb == 'rec':
            if args.action == 'ls':
                return rec.ls(s.robot)
            need_ros('rec')
            return rec.start(s.robot, args.words) if args.action == 'start' else rec.stop(s.robot)
        return {'test': cmd_test, 'apply': cmd_apply, 'undo': cmd_undo, 'bundle': cmd_bundle,
                'status': cmd_status, 'log': cmd_log}[verb](s, args)
    except NoChoice:
        return 2
    except Cancelled:
        print(f'astro {verb}: cancelled, nothing run', file=sys.stderr)
        return 1
    except (config.Error, applying.Broken) as error:
        print(f'astro {verb}: {error}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
