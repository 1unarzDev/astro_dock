"""`astro up|down|logs` and the stacks part of `astro status`: the robot's long-running stacks, each started on its own host, so an ssh drop never
stops one. The robot profile's `astro.stacks` is an ordered map:

    stacks:
      NAME: {host: HOST|ROLE, run: 'COMMAND', ready: [topics], needs: [NAMES], default: true,
             with: {OPTION: 'ARGS'}}

`host` is a registry host or role; `run: null` marks a stack something else starts (up only waits for its
ready topics); `with` names extra arguments `astro up --with OPTION` appends. `astro up NAME --with OPTION`
restarts a running copy that lacks the option: astro's own with its stop, one started elsewhere with the
stack's `stop: 'COMMAND'` (optional; without it up uses that copy as it is and says the option was not
applied). On its host a stack runs in
the dev container in a private tmux server (`tmux -L astro`, session NAME) when tmux is there, else under
setsid; either way its process group is in DATA/stacks/NAME.pid (`PID EPOCH LOG`) and its output in
DATA/DATE/stacks/NAME.log.

`astro.stacks_file: PKG/FILE.yaml` (package-relative) reads the stacks from a team file instead: its `stacks:`
map, in the same keys (others in it are its other readers'), with its `run:` the line of every stack that has
none; `astro.stacks` then changes or adds stacks over it, key by key. A run line's {name} and {host} are the
stack's name and host as written. A stack whose host is a list runs on each, as NAME@HOST (its `ready` may map
each host to its topics); `astro up NAME` means all of them, and another stack's need of NAME the one on its
own host when there is one.

A stack whose own process is down but whose ready topics already have publishers was started outside astro:
up and a command's needs use it rather than start a second copy (`astro up --force` starts one anyway), and
status shows it `up (external)`. Before up starts a stack on a host it removes the Fast DDS shared-memory
files (/dev/shm/fastrtps_*) that no live process holds, left by dead ROS processes."""
from collections import Counter
import concurrent.futures
from dataclasses import dataclass, field
import datetime
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import threading
import time

from . import clock, config, remote
from . import field as fieldlog
from .engine import log

from .probe import DISCOVER_S, READY_S, STATUS_TIMEOUT_S, WINDOW_S   # every probe wait, in one place

PROBE = Path(__file__).with_name('probe.py')
KEYS = {'host', 'run', 'ready', 'needs', 'default', 'with', 'stop'}
UP_DISCOVER_S = DISCOVER_S   # astro up: look this long for a copy running outside astro (it stops as soon as
#   every ready topic has a publisher; 2.5 s missed a running drive stack on a busy graph and started a second one)
UP_WINDOW_S = WINDOW_S       # astro up: the ready rate window (1 s was too short for a 1 Hz topic)
STOP_S = 30       # how long up waits for a stack's stop line to take its outside copy down
USING = '{} already running (started outside astro); using it'


@dataclass
class Stack:
    name: str
    host: str
    run: str = ''
    ready: list = field(default_factory=list)
    needs: list = field(default_factory=list)
    default: bool = True
    options: dict = field(default_factory=dict)
    group: str = ''        # the name as written: NAME of NAME@HOST, else the name
    stop: str = ''         # how to stop a copy started outside astro (up restarts it to add --with options)

    def __post_init__(self):
        self.group = self.group or self.name


def raw_stacks(section):
    """(the stacks map: the stacks file's under astro.stacks, key by key; the file's run line). Keys astro does
    not know are refused in the profile, left alone in the file (its other readers')."""
    own = section.get('stacks') or {}
    if not isinstance(own, dict):
        raise config.Error('astro.stacks must be a map NAME: {host, run, ready, needs, default, with, stop}')
    for name, spec in own.items():
        unknown = set(spec or {}) - KEYS
        if unknown:
            raise config.Error(f'astro.stacks.{name}: unknown {", ".join(sorted(unknown))} (keys: {", ".join(sorted(KEYS))})')
    if not section.get('stacks_file'):
        return own, ''
    path = config.find(section['stacks_file'])
    data = config.load_yaml(path)
    if not isinstance(data, dict) or not isinstance(data.get('stacks'), dict):
        raise config.Error(f'{path}: no stacks: map (astro.stacks_file)')
    merged = {str(name): {k: v for k, v in (spec or {}).items() if k in KEYS} for name, spec in data['stacks'].items()}
    for name, spec in own.items():
        merged[str(name)] = {**merged.get(str(name), {}), **(spec or {})}
    return merged, str(data.get('run') or '')


def parse(section):
    """{name: Stack} in profile order from the astro section's stacks (raw_stacks); a stack on several hosts is
    one Stack per host, NAME@HOST, each with .group NAME."""
    raw, line = raw_stacks(section)
    out, groups = {}, {}
    for name, spec in raw.items():
        spec = spec if isinstance(spec, dict) else {}
        hosts = spec.get('host') if isinstance(spec.get('host'), list) else [spec.get('host')]
        if not all(hosts) or not hosts:
            raise config.Error(f'astro.stacks.{name}: needs host (a registry host or role, or a list)')
        ready = spec.get('ready') or []
        for host in map(str, hosts):
            here = f'{name}@{host}' if len(hosts) > 1 else str(name)
            run = str((spec['run'] if 'run' in spec else line) or '').replace('{name}', str(name)).replace('{host}', host)
            topics = ready.get(host) or [] if isinstance(ready, dict) else ready
            out[here] = Stack(here, host, run, [str(t) for t in topics], [str(n) for n in spec.get('needs') or []],
                              spec.get('default', True) is not False,
                              {str(k): str(v) for k, v in (spec.get('with') or {}).items()}, str(name),
                              str(spec.get('stop') or '').replace('{name}', str(name)).replace('{host}', host))
            groups.setdefault(str(name), []).append(here)
    for stack in out.values():
        needs = []
        for need in stack.needs:
            if need not in groups:
                raise config.Error(f'astro.stacks.{stack.group}: needs {need!r}, which is not a stack')
            local = [n for n in groups[need] if out[n].host == stack.host]
            needs += local if len(groups[need]) > 1 and local else groups[need]
        stack.needs = needs
    return out


def named(stacks, name):
    """The stacks NAME means: itself, or every NAME@HOST of a stack on several hosts ([] when none)."""
    return [name] if name in stacks else [n for n, s in stacks.items() if s.group == name]


def select(stacks, names=()):
    """The stacks to start, needs first, else profile order: NAMES (none: the default ones) and their needs."""
    for name in names:
        if not named(stacks, name):
            raise config.Error(f'no stack {name!r} (stacks: {", ".join(stacks) or "none in astro.stacks"})')
    names = [n for name in names for n in named(stacks, name)]
    out, visiting = [], set()

    def visit(name):
        if name in out:
            return
        if name in visiting:
            raise config.Error(f'astro.stacks: {name} needs itself (through {", ".join(sorted(visiting))})')
        visiting.add(name)
        for need in stacks[name].needs:
            visit(need)
        visiting.discard(name)
        out.append(name)
    for name in stacks:
        if (name in names) if names else stacks[name].default:
            visit(name)
    return [stacks[n] for n in out]


def command(stack, options=()):
    """The stack's run line with the `--with` options it knows appended."""
    return ' '.join([stack.run] + [stack.options[o] for o in options if o in stack.options])


# ---- the shell run on the stack's host -------------------------------------------------------------

def data_expr(section, instance=0):
    """The data root as the host's shell sees it: astro.data (workspace-relative: under $ROS_WS), else
    $ASTRO_DATA, else ~/.local/state/astro. A sim instance N >= 1 has its own <astro.data>/iN (as
    config.Robot.data_root), so its stacks' pid and state files never mix with another world's."""
    data = section.get('data')
    if not data:
        return '"${ASTRO_DATA:-$HOME/.local/state/astro}"'
    data = str(data) + (f'/i{instance}' if instance else '')
    if data.startswith('~/'):
        return '"$HOME"/' + shlex.quote(data[2:])
    return shlex.quote(data) if data.startswith('/') else '"${ROS_WS:-$PWD}"/' + shlex.quote(data)


def robot_data(robot):
    """data_expr of VESSEL's astro section and sim instance."""
    return data_expr(robot.astro, getattr(robot, 'instance', 0))


def prelude(data):
    """Shell: d (data root), s (pid dir), and alive NAME (sets p, t, l from its pid file; true while its
    process group runs and the pid is not a later process's)."""
    return (f'd={data}; s="$d/stacks"; mkdir -p "$s"\n'
            'alive() { p=; t=; l=; [ -f "$s/$1.pid" ] || return 1; read -r p t l < "$s/$1.pid"; '
            'kill -0 -- "-$p" 2>/dev/null || return 1; '
            'e=$(ps -o etimes= -p "$p" 2>/dev/null | tr -d " ") || return 0; '
            '[ -z "$e" ] || [ "$e" -le $(( $(date +%s) - t + 5 )) ]; }\n')


def start_script(name, line, data, env=None):
    """Start LINE as stack NAME unless it runs: a wrapper script, then tmux -L astro or setsid. Prints
    `astro-stack running|started PID EPOCH LOG` (or `astro-stack exited` and `astro-log` lines)."""
    exports = ''.join(f'export {k}={shlex.quote(str(v))}\n' for k, v in (env or {}).items())
    n = shlex.quote(name)
    return prelude(data) + f'''n={n}
if alive "$n"; then echo "astro-stack running $p $t $l"; exit 0; fi
day="$d/$(date +%F)/stacks"; mkdir -p "$day"; l="$day/$n.log"
cat > "$s/$n.sh" <<'ASTRO_STACK_EOF'
echo "$$ $(date +%s) $1" > "$2"
{exports}{{ {line}
}} 2>&1 | tee -ia "$1"
ASTRO_STACK_EOF
printf '=== %s  %s\\n' "$(date '+%F %T')" {shlex.quote(line)} >> "$l"
rm -f "$s/$n.pid"
if command -v tmux >/dev/null 2>&1; then
  tmux -L astro kill-session -t "=$n" 2>/dev/null
  tmux -L astro new-session -d -s "$n" bash "$s/$n.sh" "$l" "$s/$n.pid"
else   # in the foreground: an & job would ignore SIGINT, so down could not stop it cleanly
  setsid -f bash "$s/$n.sh" "$l" "$s/$n.pid" > /dev/null 2>&1 < /dev/null
fi
i=0; while [ ! -s "$s/$n.pid" ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done; sleep 0.3
if alive "$n"; then echo "astro-stack started $p $t $l"
else echo "astro-stack exited - - $day/$n.log"; tail -n 5 "$day/$n.log" | sed 's/^/astro-log /'; exit 1; fi
'''


def probe_script(name, topics, data, timeout, window):
    """Shell: the probe (stdin) on NAME's process group, then on failure the log's last lines."""
    words = ' '.join(shlex.quote(t) for t in topics)
    return prelude(data) + f'''n={shlex.quote(name)}; alive "$n" || p=0; [ -n "$p" ] || p=0
python3 - {timeout:g} {window:g} "$p" 0 {words} || echo "astro-rates {{}}"
'''


def stop_script(name, data):
    """SIGINT to the process group, 20 s, then SIGTERM (5 s), then SIGKILL; prints `astro-stack ...`."""
    return prelude(data) + f'''n={shlex.quote(name)}
if ! alive "$n"; then echo "astro-stack down"; exit 0; fi
kill -INT -- "-$p"; i=0
while kill -0 -- "-$p" 2>/dev/null && [ $i -lt 100 ]; do sleep 0.2; i=$((i+1)); done
how=stopped
if kill -0 -- "-$p" 2>/dev/null; then how=terminated; kill -TERM -- "-$p"; i=0
  while kill -0 -- "-$p" 2>/dev/null && [ $i -lt 25 ]; do sleep 0.2; i=$((i+1)); done
  kill -0 -- "-$p" 2>/dev/null && {{ how=killed; kill -KILL -- "-$p"; }}
fi
command -v tmux >/dev/null 2>&1 && tmux -L astro kill-session -t "=$n" 2>/dev/null
echo "astro-stack $how $p $t $l"
'''


def survey_script(group, data, timeout, window, absent=DISCOVER_S):
    """Shell for one host's stacks: `astro-reached`, ps_script's line per stack with a run, then one probe
    (stdin) of all their ready topics together: `astro-rates {...}` with every topic's publishers."""
    body = 'echo astro-reached\n' + ''.join(
        f'if alive {shlex.quote(s.name)}; then echo "astro-ps {s.name} up $p $t $l"; '
        f'else echo "astro-ps {s.name} down - - ${{l:--}}"; fi\n' for s in group if s.run)
    topics = list(dict.fromkeys(t for s in group for t in s.ready))
    if topics:
        words = ' '.join(shlex.quote(t) for t in topics)
        body += f'python3 - {timeout:g} {window:g} 0 {absent:g} {words} || echo "astro-rates {{}}"\n'
    return prelude(data) + body


def outside_script(name, topics, data, settle):
    """Shell: ps_script's `astro-ps NAME up|down PID EPOCH LOG` line; when NAME's own process group is down,
    also the probe's (stdin) publishers of TOPICS."""
    n, words = shlex.quote(name), ' '.join(shlex.quote(t) for t in topics)
    pubs = f'python3 - pubs {settle:g} {words} || echo "astro-pubs {{}}"' if topics else 'echo "astro-pubs {}"'
    return prelude(data) + (f'if alive {n}; then echo "astro-ps {name} up $p $t $l"; '
                            f'else echo "astro-ps {name} down - - ${{l:--}}"; {pubs}; fi\n')


# Fast DDS files that no process holds open or mapped (fd and maps; fuser too where it exists), older than 10 s
SHM_SCRIPT = r'''held=$( { find /proc/[0-9]*/fd -maxdepth 1 -type l -printf '%l\n' 2>/dev/null | grep '^/dev/shm/'
  grep -ho '/dev/shm/[^ ]*' /proc/[0-9]*/maps 2>/dev/null; } | sort -u)
n=0; now=$(date +%s)
for f in /dev/shm/fastrtps_* /dev/shm/sem.fastrtps_*; do
  [ -f "$f" ] || continue
  printf '%s\n' "$held" | grep -qxF -- "$f" && continue
  command -v fuser >/dev/null 2>&1 && fuser -s "$f" 2>/dev/null && continue
  [ $(( now - $(stat -c %Y "$f" 2>/dev/null || echo "$now") )) -ge 10 ] || continue
  rm -f -- "$f" 2>/dev/null; [ -e "$f" ] || n=$((n+1))
done
echo "astro-shm $n"
'''


def ps_script(names, data):
    body = ''.join(f'if alive {shlex.quote(n)}; then echo "astro-ps {n} up $p $t $l"; '
                   f'else echo "astro-ps {n} down - - ${{l:--}}"; fi\n' for n in names)
    return prelude(data) + body


def logs_script(name, data, follow):
    return prelude(data) + f'''alive {shlex.quote(name)}
[ -n "$l" ] || {{ echo "no log for {name} (astro up {name})" >&2; exit 1; }}
exec tail -n 40 {"-F " if follow else ""}"$l"
'''


# ---- verbs --------------------------------------------------------------------------------------------

def words_on(robot, stack, script, light=False):
    """(host name, argv, env) running SCRIPT on the stack's host: right here when this is a dev container on that
    host (or a container without docker beside a host without ssh), else ssh + docker exec. LIGHT: a script that
    needs no ROS (pid files, signals, logs) skips the container's shell setup (remote.ssh_command)."""
    host, spec = remote.place(robot, stack.host)
    if not remote.in_container() or not (remote.is_here(host, spec) or not spec['ssh'] and not shutil.which('docker')):
        return (host, *remote.words(robot, host, spec, script, light=light))
    env = dict(os.environ, **remote.local_env(robot, True))
    if light:
        env.pop('BASH_ENV', None)
    return host, ['bash', '-c', script], env


def run_on(robot, stack, script, stdin=None, tag='astro-', quiet=False, light=False):
    """(returncode, stdout lines) of SCRIPT on the stack's host (words_on, LIGHT as there). Its stderr is shown only
    when no line carries TAG (the host was not reached, or the script broke), unless QUIET."""
    host, argv, env = words_on(robot, stack, script, light)
    try:
        done = subprocess.run(argv, env=env, input=stdin or '', capture_output=True, text=True)
    except OSError as error:              # no ssh or docker here
        done = subprocess.CompletedProcess(argv, 127, '', f'{host}: {error}\n')
    lines = done.stdout.splitlines()
    if not quiet and not any(line.startswith(tag) for line in lines):
        sys.stderr.write(done.stderr[-2000:])
    return done.returncode, lines


def tagged(lines, tag):
    return [line[len(tag) + 1:] for line in lines if line.startswith(tag + ' ')]


def rate_text(rates, pubs=None):
    """`topic 30Hz ...`, with each topic's publisher count when PUBS ({topic: [node]}) is given."""
    def hz(value):
        return 'none' if not value else f'{value:.0f}Hz' if value >= 1 else f'{value:.1f}Hz'

    def count(topic):
        if pubs is None:
            return ''
        n = len(pubs.get(topic) or [])
        return f' ({n} pub{"" if n == 1 else "s"})'
    return ' '.join(f'{t} {hz(v)}{count(t)}' for t, v in rates.items() if not t.startswith('_'))


def classify(own_up, pubs):
    """'up' when the stack's own process runs, 'external' when it does not but one of its ready topics has a
    publisher (started outside astro), else 'down'. PUBS: {topic: [node]}."""
    if own_up:
        return 'up'
    return 'external' if any(pubs.values()) else 'down'


def duplicates(pubs):
    """A DUPLICATE line per ready topic with more than one publisher (a ready topic has one source; two mean
    two copies of a stack, e.g. one started by hand and one by astro)."""
    out = []
    for topic, nodes in pubs.items():
        if len(nodes) > 1:
            counts = Counter('?' if 'UNKNOWN' in n else n.rsplit('/', 1)[-1] for n in nodes)
            who = ', '.join(f'{n} x{c}' if c > 1 else n for n, c in sorted(counts.items()))
            out.append(f'DUPLICATE: {topic} has {len(nodes)} publishers ({who})')
    return out


def outside(robot, stack, settle=UP_DISCOVER_S):
    """(classify(...) or 'unreachable', {topic: [node]}, [name, up|down, pid, epoch, log]) of the stack on
    its host, in one call."""
    _, lines = run_on(robot, stack, outside_script(stack.name, stack.ready, robot_data(robot), settle),
                      PROBE.read_text())
    row = tagged(lines, 'astro-ps')
    if not row:
        return 'unreachable', {}, [stack.name, 'unreachable', '-', '-', '-']
    found = tagged(lines, 'astro-pubs')
    pubs = json.loads(found[-1]) if found else {}
    fields = (row[-1].split() + ['-'] * 5)[:5]
    return classify(fields[1] == 'up', pubs), pubs, fields


def clean_shm(robot, stack):
    """Remove the host's stale Fast DDS shared-memory files (in its container); one line with the count.
    Off unless ASTRO_CLEAN_SHM=1: containers share /dev/shm with the host and each other (host IPC), so a file
    held outside this container looks unheld from here and removing it kills that process's DDS."""
    # Off until the holder check covers the whole machine: containers share /dev/shm with the host (host IPC),
    # and a check inside one container cannot see files held by the host or by other containers.
    if not os.environ.get('ASTRO_CLEAN_SHM'):
        return
    _, lines = run_on(robot, stack, SHM_SCRIPT, tag='astro-shm')
    found = tagged(lines, 'astro-shm')
    if found and found[-1].isdigit():
        n = int(found[-1])
        print(f'{host_of(robot, stack)}: removed {n} stale Fast DDS shared-memory file{"" if n == 1 else "s"}')


def probe(robot, stack, timeout, window=UP_WINDOW_S):
    """{topic: hz, '_dead': bool} measured on the stack's host."""
    if not stack.ready:
        return {}
    _, lines = run_on(robot, stack, probe_script(stack.name, stack.ready, robot_data(robot), timeout, window),
                      PROBE.read_text())
    found = tagged(lines, 'astro-rates')
    return json.loads(found[-1]) if found else {}


def host_of(robot, stack):
    return remote.place(robot, stack.host)[0]


def up(robot, root, names, options, force=False):
    """Start NAMES (none: the default stacks) and their needs; a stack already running outside astro is used,
    not started again, unless FORCE. A stack starts once its needs are up, so stacks with nothing between
    them (other hosts, or no needs) start together; each prints its lines when it is done. A failed stack
    that others need stops the rest (those under way finish)."""
    stacks = parse(robot.astro)
    chosen = select(stacks, names)
    unknown = [o for o in options if not any(o in s.options for s in chosen)]
    if unknown:
        raise config.Error(f'--with {", ".join(unknown)}: no chosen stack has that option '
                           f'({", ".join(sorted({o for s in stacks.values() for o in s.options})) or "none"})')
    if not clock.guard(robot, list(dict.fromkeys(host_of(robot, s) for s in chosen if s.run))):
        return 1
    width, cleaned, lock = max(len(s.name) for s in chosen), set(), threading.Lock()

    def one(stack):
        """True when STACK is up (or used as it runs outside astro); prints its lines in one block."""
        host = host_of(robot, stack)
        how, tail, out = 'external', [], []
        t0 = time.monotonic()
        took = {}
        asked = [o for o in options if o in stack.options]
        if asked and not stack.run:
            with lock:
                print(f'{stack.name} is started elsewhere (run: null): --with {", ".join(asked)} not applied')
        external = stack.run and not force and outside(robot, stack)[0] == 'external'
        took['check'] = time.monotonic() - t0
        if external:
            if not (asked and stack.stop):
                with lock:
                    print(USING.format(stack.name) + (f'; --with {", ".join(asked)} not applied (it has no stop: '
                                                      'line to restart it with)' if asked else ''))
                log.write(root, 'stack', f'outside {stack.name}  {host}', robot.astro.get('events'), echo=False)
                return True
            with lock:
                print(f'{stack.name} runs outside astro: restarting it with {", ".join(asked)}')
            run_on(robot, stack, stack.stop, light=True)
            deadline = time.time() + STOP_S
            while outside(robot, stack)[0] == 'external' and time.time() < deadline:
                time.sleep(1)
        elif stack.run and asked:     # astro's own copy without an asked option: the same rule, stop and start
            up_now, present = (states_of(robot, [stack], asked).get(stack.name) or (False, {}))
            missing = [o for o in asked if not present.get(o)]
            if up_now and missing:
                with lock:
                    print(f'{stack.name} runs without {", ".join(missing)}: restarting it with {", ".join(asked)}')
                run_on(robot, stack, stop_script(stack.name, robot_data(robot)), light=True)
        with lock:                  # a host's stale files go once, before its first start
            clean = bool(stack.run) and host not in cleaned
            if clean:
                cleaned.add(host)
        if clean:
            clean_shm(robot, stack)
        if stack.run:
            line = command(stack, options)
            t1 = time.monotonic()
            code, lines = run_on(robot, stack, start_script(stack.name, line, robot_data(robot)))
            took['start'] = time.monotonic() - t1
            state = (tagged(lines, 'astro-stack') or ['failed'])[-1].split()[0]
            tail = tagged(lines, 'astro-log')
            how = state
        if how in ('failed', 'exited'):
            rates, ok = {}, False
        else:
            t1 = time.monotonic()
            rates = probe(robot, stack, READY_S)
            took['ready'] = time.monotonic() - t1
            ok = not rates.get('_dead') and all(rates.get(t) for t in stack.ready)
            if not ok and stack.run:
                _, lines = run_on(robot, stack, prelude(robot_data(robot))
                                  + f'alive {shlex.quote(stack.name)}; [ -n "$l" ] && tail -n 5 "$l" | sed "s/^/astro-log /"',
                                  light=True)
                tail = tagged(lines, 'astro-log')
        text = rate_text(rates)
        text += f'  {time.monotonic() - t0:.1f}s [' + ' / '.join(f'{k} {v:.1f}' for k, v in took.items()) + ']'
        if ok:
            note = '  (already running; astro down first to change it)' if how == 'running' else ''
            out.append(f'{stack.name:<{width}}  up      {host}  {text}{note}'.rstrip())
            log.write(root, 'stack', f'up    {stack.name}  {host}  {text}', robot.astro.get('events'), echo=False)
        else:
            why = 'not running' if how in ('failed', 'exited') or rates.get('_dead') else f'not ready in {READY_S:.0f} s'
            out.append(f'{stack.name:<{width}}  FAILED  {host}  {why}  {text}'.rstrip())
            out += [f'    {line}' for line in tail]
            log.write(root, 'stack', f'fail  {stack.name}  {host}  {why}  {text}', robot.astro.get('events'),
                      echo=False)
            fieldlog.auto(robot, 'stack', stack.name, why, '\n'.join([f'{host}: {command(stack, options)}'] + tail))
        with lock:
            print('\n'.join(out))
        return ok

    pending, running, ready, failed, stop = list(chosen), {}, set(), 0, False
    with concurrent.futures.ThreadPoolExecutor(len(chosen)) as pool:
        while True:
            for stack in [] if stop else list(pending):
                if all(n in ready for n in stack.needs):
                    pending.remove(stack)
                    running[pool.submit(one, stack)] = stack
            if not running:
                break
            done, _ = concurrent.futures.wait(running, return_when=concurrent.futures.FIRST_COMPLETED)
            for future in done:
                stack = running.pop(future)
                if future.result():
                    ready.add(stack.name)
                    continue
                failed += 1
                later = [s.name for s in chosen if stack.name in s.needs]
                if later and not stop:
                    stop = True
                    with lock:
                        print(f'stopping here: {", ".join(later)} need {stack.name} (astro logs {stack.name})')
    return 1 if failed else 0


def down(robot, root, names):
    stacks = parse(robot.astro)
    chosen = [s for s in (select(stacks, names) if names else stacks.values()) if s.run]
    if names:          # what needs a stopped stack goes first
        stopped = {n for name in names for n in named(stacks, name)}
        chosen += [s for s in stacks.values() if s.run and s not in chosen and stopped & set(s.needs)]
        chosen = [s for s in stacks.values() if s in chosen]
    for stack in reversed(chosen):
        host = host_of(robot, stack)
        _, lines = run_on(robot, stack, stop_script(stack.name, robot_data(robot)), light=True)
        how = (tagged(lines, 'astro-stack') or ['unreachable'])[-1].split()[0]
        print(f'{stack.name}  {how}  {host}')
        if how != 'down':
            log.write(root, 'stack', f'{how:<5} {stack.name}  {host}', robot.astro.get('events'), echo=False)
    return 0


def by_host(robot, stacks):
    """{host: [stack, ...]} in profile order."""
    out = {}
    for stack in stacks:
        out.setdefault(host_of(robot, stack), []).append(stack)
    return out


def fan_out(job, items):
    """[job(item)] in ITEMS' order, each in its own thread (one per host: they wait on the network)."""
    items = list(items)
    if len(items) <= 1:
        return [job(i) for i in items]
    with concurrent.futures.ThreadPoolExecutor(len(items)) as pool:
        return list(pool.map(job, items))


def survey(robot, group):
    """{name: (reached, [name, up|down, pid, epoch, log] or None, {topic: hz, '_pubs': ...})} of one host's
    stacks, in one call."""
    _, lines = run_on(robot, group[0], survey_script(group, robot_data(robot), STATUS_TIMEOUT_S, WINDOW_S),
                      PROBE.read_text(), tag='astro-reached')
    reached = 'astro-reached' in lines
    ps = {f.split()[0]: (f.split() + ['-'] * 5)[:5] for f in tagged(lines, 'astro-ps')}
    found = tagged(lines, 'astro-rates')
    try:
        rates = json.loads(found[-1]) if found else {}
    except ValueError:
        rates = {}
    return {s.name: (reached, ps.get(s.name), rates) for s in group}


def row(stack, host, reached, fields, measured):
    """One rows() entry from survey's answer for STACK."""
    state, since, logfile = 'external', '', ''
    pubs_all = measured.get('_pubs') or {}
    pubs = {t: pubs_all.get(t) or [] for t in stack.ready}
    if stack.run:
        if not reached or not fields:
            fields = [stack.name, 'unreachable', '-', '-', '-']
        state, epoch, logfile = fields[1], fields[3], fields[4] if fields[4] != '-' else ''
        if state == 'up' and epoch.isdigit():
            since = str(datetime.timedelta(seconds=int(time.time()) - int(epoch)))
        if state == 'down' and classify(False, pubs) == 'external':
            state = 'up (external)'
    rates = {}
    if stack.ready and reached and state in ('up', 'external', 'up (external)') and '_pubs' in measured:
        rates = {t: measured.get(t, 0.0) for t in stack.ready}
        rates['_pubs'] = pubs
    if state == 'external':
        state = ('up' if all(rates.get(t) for t in stack.ready) else 'down') + '*'
    return (stack.name, state, host, since, rate_text(rates, pubs if '_pubs' in rates else None), logfile,
            duplicates(pubs) if rates else [])


def rows(robot):
    """[(name, state, host, uptime, rates text, log path, DUPLICATE lines)] of every stack, measured on its
    host: state is up, up (external) (its ready topics publish but its own process does not run), down or
    unreachable, with * when the stack is started outside astro (run: null: its ready topics only). One call
    per host (survey), the hosts at once."""
    stacks = list(parse(robot.astro).values())
    groups = by_host(robot, stacks)
    found = {}
    for answer in fan_out(lambda group: survey(robot, group), groups.values()):
        found.update(answer)
    return [row(stack, host_of(robot, stack), *found[stack.name]) for stack in stacks]


def table(found):
    """The stack rows as text lines (astro status)."""
    width = max((len(r[0]) for r in found), default=0)
    wide = max((len(r[1]) for r in found), default=0)
    lines = [f'{name:<{width}}  {state:<{wide}} {host}  {since:>8}  {rates}  {logfile}'.rstrip()
             for name, state, host, since, rates, logfile, *_ in found]
    if any(r[1].endswith('*') for r in found):
        lines.append('* started outside astro (run: null): its ready topics only')
    lines += [warning for r in found for warning in (r[6] if len(r) > 6 else [])]
    return lines


def logs(robot, name, follow):
    stacks = parse(robot.astro)
    if len(named(stacks, name)) != 1:
        raise config.Error(f'no stack {name!r} (stacks: {", ".join(stacks)})')
    stack = stacks[named(stacks, name)[0]]
    name = stack.name
    _, argv, env = words_on(robot, stack, logs_script(name, robot_data(robot), follow), light=True)
    try:
        return subprocess.call(argv, env=env)
    except KeyboardInterrupt:
        return 0


# ---- a command's stacks: help.yaml needs/conflicts ------------------------------------------------------
# A help.yaml entry may name stacks: `needs: [nav, drive+controller]` (NAME+OPTION: started with that `with`
# option) start first when down; `conflicts: [drive]` or `[{drive: why}]` stop first when up. Stacks the
# robot does not have are skipped. --here or ASTRO_NO_AUTOSTART=1 skips it all.

def split_need(word):
    """('drive', ['controller']) from 'drive+controller'."""
    name, *options = str(word).split('+')
    return name, [o for o in options if o]


def split_conflict(item):
    """(stack, why) from 'drive' or {drive: 'why'}."""
    if isinstance(item, dict) and len(item) == 1:
        (name, why), = item.items()
        return str(name), str(why or '')
    return str(item), ''


def plan(stacks, needs, conflicts, states):
    """(stop, start, restart, options) for a command: STOP [(name, why)] of its conflicts that are up; START
    the needed stacks (and their needs, needs first) that are down; RESTART those up without a needed
    option; OPTIONS the `with` options asked. STATES maps a stack name to (up, {option: present}), or None when its host was not reached (skipped)."""
    stop = [(n, why) for name, why in map(split_conflict, conflicts) for n in named(stacks, name)
            if (states.get(n) or (False,))[0]]
    wanted = {}
    for name, options in map(split_need, needs):
        for n in named(stacks, name):
            wanted.setdefault(n, []).extend(o for o in options if o in stacks[n].options)
    start, restart = [], []
    for stack in select(stacks, list(wanted)) if wanted else []:
        if not stack.run or (stack.name in states and states[stack.name] is None):
            continue                      # started elsewhere (up only waits for it), or its host not reached
        up, present = states.get(stack.name, (False, {}))
        if not up:
            start.append(stack.name)
        elif not all(present.get(o) for o in wanted.get(stack.name, [])):
            restart.append(stack.name)
    options = sorted({o for opts in wanted.values() for o in opts})
    return stop, start, restart, options


def states_of(robot, stacks, options):
    """{name: (up, {option: in its running command})} for STACKS, one ssh per host."""
    data, out = robot_data(robot), {}
    groups = {}
    for stack in stacks:
        if stack.run:
            groups.setdefault(stack.host, []).append(stack)

    def ask(group):
        body = ''
        for stack in group:
            n = shlex.quote(stack.name)
            body += f'if alive {n}; then echo "astro-ps {stack.name} up"; else echo "astro-ps {stack.name} down"; fi\n'
            for o in options:
                if o in stack.options:
                    body += (f'grep -qF -- {shlex.quote(stack.options[o])} "$s/"{n}.sh 2>/dev/null '
                             f'&& echo "astro-opt {stack.name} {o}"\n')
        return run_on(robot, group[0], prelude(data) + body, quiet=True, light=True)[1]
    for group, lines in zip(groups.values(), fan_out(ask, groups.values())):
        if not tagged(lines, 'astro-ps'):     # not reached: neither started nor stopped
            print(f'{host_of(robot, group[0])} not reached: skipping {", ".join(s.name for s in group)}')
            out.update({s.name: None for s in group})
            continue
        found = {s.name: (False, {}) for s in group}
        for row in tagged(lines, 'astro-ps'):
            name, state = row.split()[:2]
            found[name] = (state == 'up', {})
        for row in tagged(lines, 'astro-opt'):
            name, option = row.split()[:2]
            if name in found:
                found[name][1][option] = True
        out.update(found)
    return out


def ensure(robot, root, by, needs=(), conflicts=()):
    """Before command BY runs: stop its conflicts that are up, start its needs that are down (one line each
    saying why). Returns 0, or up's exit code when a needed stack failed."""
    if not needs and not conflicts:
        return 0
    stacks = parse(robot.astro)
    names = {n for w in needs for n in named(stacks, split_need(w)[0])} \
        | {n for c in conflicts for n in named(stacks, split_conflict(c)[0])}
    if not names:
        return 0
    asked = sorted({o for w in needs for o in split_need(w)[1]})
    wanted = [n for w in needs for n in named(stacks, split_need(w)[0])]
    needed = {s.name for s in select(stacks, wanted)} if wanted else set()
    involved = [s for s in stacks.values() if s.name in names or s.name in needed]
    stop, start, restart, options = plan(stacks, needs, conflicts, states_of(robot, involved, asked))
    for name, why in stop:
        print(f'stopping {name} ({why or by + " conflicts with it"})')
        down(robot, root, [name])
    for name in restart:
        print(f'restarting {name} with {", ".join(o for o in options if o in stacks[name].options)} (needed by {by})')
        down(robot, root, [name])
    where = fan_out(lambda name: outside(robot, stacks[name])[0], start)
    for name, how in zip(list(start), where):    # one started outside astro is used, never started a second time
        if how == 'external':
            print(USING.format(name))
            start.remove(name)
    for name in start:
        print(f'starting {name} (needed by {by})')
    if not start and not restart:
        return 0
    return up(robot, root, start + restart, options, force=True)     # start: just checked


def main_up(robot, root, args):
    try:
        return up(robot, root, args.names, [o for words in args.options for o in words.split(',') if o],
                  args.force)
    except KeyboardInterrupt:
        print('\ninterrupted: started stacks keep running (astro status, astro down)', file=sys.stderr)
        return 130
