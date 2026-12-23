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
stack's name and host as written; a stack's `launch: PKG/FILE` there is the launch file its line ends up starting,
read only to recognise one started by hand, and its programs once their launch is gone (look.py). A stack whose
host is a list runs on each, as NAME@HOST (its `ready` may map each host to its topics); `astro up NAME` means all of them, and another stack's need of NAME the one on its
own host when there is one.

A stack whose own process is down but whose ready topics already have publishers was started outside astro:
up and a command's needs use it rather than start a second copy (`astro up --force` starts one anyway), and
status shows it `up (external)`. One that runs there but publishes none of them is neither used nor started again:
up fails and names it, as down does with whatever it finds running outside astro. Before up starts a stack on a host it removes the Fast DDS shared-memory
files (/dev/shm/fastrtps_*) that no live process holds, left by dead ROS processes."""
from collections import Counter
import concurrent.futures
from dataclasses import dataclass, field
import datetime
import json
import os
from pathlib import Path
import re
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
LOOK = Path(__file__).with_name('look.py')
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
    launch: str = ''       # PKG/FILE its line starts in the end (the stacks file's), to recognise one by hand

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
    merged = {str(name): {k: v for k, v in (spec or {}).items() if k in KEYS | {'launch'}} for name, spec in data['stacks'].items()}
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
                              str(spec.get('stop') or '').replace('{name}', str(name)).replace('{host}', host),
                              str(spec.get('launch') or ''))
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


def launched(words, anywhere=False):
    """(package, file, {argument: value}) when WORDS are a `ros2 launch` command, else None; package is '' for a
    launch file given by its path. A process has ros2 first, or after its interpreter; ANYWHERE: a run line."""
    at = next((i for i, w in enumerate(words if anywhere else words[:2]) if os.path.basename(w) == 'ros2'), None)
    rest = [] if at is None else [w for w in words[at + 1:] if not w.startswith('-')]
    if rest[:1] != ['launch'] or len(rest) < 2:
        return None
    path = rest[1].endswith(('.py', '.xml', '.yaml', '.yml'))
    package, file, rest = ('', rest[1], rest[2:]) if path else (rest[1], (rest[2:] or [''])[0], rest[3:])
    args, last = {}, ''
    for word in rest:
        if ':=' in word:
            last, value = word.split(':=', 1)
            args[last] = value
        elif last:                        # ps shows layers:='a, b' without its quotes
            args[last] += ' ' + word
    return package, os.path.basename(file), args


def runs(stack, stacks, args):
    """Whether the process with command line ARGS (as ps shows it) runs STACK on the stack's own computer, however it
    was started: the stack's own launch file, or the run line's with other arguments. There the argument that holds
    the stack's name (layers:=drive) is a list, whose stacks start their needs too unless deps:=false, and without
    it the default stacks start. Another kind of run line counts when it is in ARGS."""
    try:
        line = launched(shlex.split(stack.run), anywhere=True)
    except ValueError:
        line = None
    words = args.split()
    here = launched(words)
    if not line:
        return 'astro-' not in args and ' '.join(stack.run.split()) in ' '.join(words)
    if not here:
        return False
    package, _, file = stack.launch.rpartition('/')
    if file and here[1] == file and here[0] in ('', package):
        return True
    if here[1] != line[1] or here[0] not in ('', line[0]):
        return False
    given, asked = here[2], line[2]
    if any(value == stack.host and key in given and stack.host not in re.split(r'[,\s]+', given[key])
           for key, value in asked.items()):
        return False                      # role:= another computer's
    key = next((k for k, value in asked.items() if value == stack.group), None)
    if key is None:                       # nothing names the stack: its file, or its arguments where others share it
        shared = any(o.group != stack.group and (launched(o.run.split(), anywhere=True) or line)[:2] == line[:2]
                     for o in stacks.values() if o.run)
        return not shared or all(given.get(k) == value for k, value in asked.items())
    names = [n for n in re.split(r'[,\s]+', given.get(key, '')) if n]
    if given.get('deps', '').lower() in ('false', '0'):
        return stack.group in names if names else stack.default
    names = [n for n in names if named(stacks, n)] if names else [n for n, o in stacks.items() if o.default]
    return bool(names) and stack.group in {o.group for o in select(stacks, names)}


def command(stack, options=()):
    """The stack's run line with the `--with` options it knows appended."""
    return ' '.join([stack.run] + [stack.options[o] for o in dict.fromkeys(options) if o in stack.options])


def keys(stack, option):
    """The launch arguments OPTION sets ({'preset'} of 'preset:=pool')."""
    return {word.split(':=', 1)[0] for word in stack.options.get(option, '').split() if ':=' in word}


def kept(stack, present, asked):
    """The options a restart of STACK starts with: ASKED, and those it ran with (PRESENT) that set none of
    the same arguments (navigation with pool asked for ladder_04 drops pool: one preset)."""
    taken = set().union(*(keys(stack, o) for o in asked)) if asked else set()
    return [o for o in present if o in stack.options and o not in asked and not keys(stack, o) & taken] + \
        list(asked)


# ---- the shell run on the stack's host -------------------------------------------------------------

def data_expr(section, instance=0):
    """The data root as the host's shell sees it: astro.data (workspace-relative: under $ROS_WS), else
    $ASTRO_DATA, else the workspace's bags, as config.Robot.data_root. That last one must be where up's full
    shell puts it: a light script (down, logs) has no $ASTRO_DATA in a container made before the compose file
    set it, and looking elsewhere it finds no pid file and calls a running stack down. A sim instance N >= 1
    has its own <astro.data>/iN, so its stacks' pid and state files never mix with another world's."""
    data = section.get('data')
    if not data:
        return '"${ASTRO_DATA:-${ROS_WS:-$PWD}/bags}"'
    data = str(data) + (f'/i{instance}' if instance else '')
    if data.startswith('~/'):
        return '"$HOME"/' + shlex.quote(data[2:])
    return shlex.quote(data) if data.startswith('/') else '"${ROS_WS:-$PWD}"/' + shlex.quote(data)


def robot_data(robot):
    """data_expr of VESSEL's astro section and sim instance."""
    return data_expr(robot.astro, getattr(robot, 'instance', 0))


def prelude(data):
    """Shell: d (data root), s (pid dir), and alive NAME (sets p, t, l from its pid file; true while its
    process group runs and the pid is not a later process's). The pid is astro's when its command line is
    the stack's wrapper script; only without /proc does it fall back to comparing the process's age with the
    pid file's epoch, which a clock step (astro clock --fix, chrony makestep) breaks: a step back of more than
    5 s made a running stack look dead, and up then started it again."""
    return (f'd={data}; s="$d/stacks"; mkdir -p "$s"\n'
            'alive() { p=; t=; l=; [ -f "$s/$1.pid" ] || return 1; read -r p t l < "$s/$1.pid"; '
            'kill -0 -- "-$p" 2>/dev/null || return 1; '
            'if [ -r "/proc/$p/cmdline" ]; then c=$(tr "\\0" " " < "/proc/$p/cmdline" 2>/dev/null); '
            'case "$c" in *"stacks/$1.sh "*) return 0;; esac; [ -z "$c" ] || return 1; fi; '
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


def launch_files(stack, stacks):
    """PKG/FILE of the launch files that name STACK's programs: its `launch`, else its run line's file and the
    `launch` of the stacks that line names (layers:=sensors)."""
    if stack.launch:
        return [stack.launch]
    try:
        line = launched(shlex.split(stack.run), anywhere=True)
    except ValueError:
        line = None
    return [f'{line[0]}/{line[1]}'] + [o.launch for o in stacks.values() if o.launch and o.group in line[2].values()] \
        if line else []


def look_script(lines, stacks=None):
    """Shell, after prelude: look.py's answer to what runs outside astro (in no process group of a pid file here):
    every `ros2 launch` and what holds one of the run LINES (runs() decides), and the programs of STACKS."""
    asked = {'lines': lines, 'launches': {s.group: launch_files(s, stacks) for s in (stacks or {}).values()}}
    return f'''own=" "; for f in "$s"/*.pid; do f=${{f##*/}}; alive "${{f%.pid}}" && own="$own$p "; done
python3 -I -S - "$own" {shlex.quote(json.dumps(asked))} <<'ASTRO_LOOK_EOF'
{LOOK.read_text()}ASTRO_LOOK_EOF
'''


def looked(lines):
    """[(pid, command line)] of look_script's launches; None when it could not look."""
    if 'astro-looked' not in lines:
        return None
    return [tuple(row.split(None, 1)) for row in tagged(lines, 'astro-proc') if len(row.split(None, 1)) == 2]


def left_over(stack, stacks, lines):
    """What look_script saw of STACK outside astro: (rows, unsure), each [(pid, command line, the signal that ends it)],
    or None when it could not look. Rows: the launches that run it (runs()), and its own programs under no launch or
    another one, but not those that are also another stack's and run under its launch. Unsure: programs that lost
    their launch and stand in no stack's launch file."""
    launches = looked(lines)
    if launches is None:
        return None
    rows, unsure = [(pid, args, 'INT') for pid, args in launches if runs(stack, stacks, args)], []
    for line in tagged(lines, 'astro-prog'):
        pid, launch, whose, args = line.split(None, 3)
        start, whose = dict(launches).get(launch), whose.split(',')
        if whose == ['-'] and launch == 'lost':
            unsure.append((pid, args, 'TERM'))
        elif stack.group in whose and not (start and any(o.group in whose and runs(o, stacks, start)
                                                         for o in stacks.values())):
            row = (launch, start, 'INT') if start else (pid, args, 'TERM')     # a live launch may start it again
            rows += [row] if row not in rows else []
    return rows, unsure


def listing(rows, host):
    """left_over's ROWS as text, then what ends them: SIGINT for a launch, which stops its programs; SIGTERM for a program
    alone: it ends cleanly on both, but ignores SIGINT when its launch was started in a script's background."""
    out = [f'    {pid}  {args[:150]}' for pid, args, _ in rows]
    for signal, how in (('INT', 'end it where it was started, or'),
                        ('TERM', 'end the programs (never with -KILL: it leaves on what they drive)')):
        pids = ' '.join(pid for pid, _, by in rows if by == signal)
        out += [f'    {how}: astro on {host} kill -{signal} {pids}'] if pids else []
    return out


def stop_script(name, data, left=''):
    """SIGINT to the process group, 20 s, then SIGTERM (5 s), then SIGKILL; prints `astro-stack ...`. With LEFT
    (look_script's) also what may still run it with no pid file here, started by hand or under another data root."""
    return prelude(data) + f'''n={shlex.quote(name)}
if ! alive "$n"; then echo "astro-stack down"
{left}exit 0; fi
kill -INT -- "-$p"; i=0
while kill -0 -- "-$p" 2>/dev/null && [ $i -lt 100 ]; do sleep 0.2; i=$((i+1)); done
how=stopped
if kill -0 -- "-$p" 2>/dev/null; then how=terminated; kill -TERM -- "-$p"; i=0
  while kill -0 -- "-$p" 2>/dev/null && [ $i -lt 25 ]; do sleep 0.2; i=$((i+1)); done
  kill -0 -- "-$p" 2>/dev/null && {{ how=killed; kill -KILL -- "-$p"; }}
fi
command -v tmux >/dev/null 2>&1 && tmux -L astro kill-session -t "=$n" 2>/dev/null
echo "astro-stack $how $p $t $l"
{left}'''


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


def outside_all(robot, stacks, settle=UP_DISCOVER_S):
    """{name: 'external' or 'down'} of STACKS whose own process is down (states_of said so): one publisher
    listing per host for all their ready topics together, the hosts at once ('unreachable': no answer)."""
    groups, out = {}, {}
    for stack in stacks:
        if stack.ready:
            groups.setdefault(stack.host, []).append(stack)
        else:
            out[stack.name] = 'down'

    def ask(group):
        topics = list(dict.fromkeys(t for s in group for t in s.ready))
        words = ' '.join(shlex.quote(t) for t in topics)
        lines = run_on(robot, group[0], f'python3 - pubs {settle:g} {words} || echo "astro-pubs {{}}"',
                       PROBE.read_text(), tag='astro-pubs', quiet=True)[1]
        found = tagged(lines, 'astro-pubs')
        try:
            return json.loads(found[-1]) if found else None
        except ValueError:
            return None
    for group, pubs in zip(groups.values(), fan_out(ask, groups.values())):
        for stack in group:
            out[stack.name] = 'unreachable' if pubs is None else \
                classify(False, {t: pubs.get(t) or [] for t in stack.ready})
    return out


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


def up(robot, root, names, options, force=False, by='', seen=None):
    """Start NAMES (none: the default stacks) and their needs; a stack already running outside astro is used,
    not started again, unless FORCE. One state check per host first: a stack astro already runs with every
    asked option is left alone, with no ROS probe (astro status measures it), and counts as up for the
    stacks that need it, so re-running up takes one state check and restarts nothing. Those whose own process
    is down are looked for outside astro in one publisher listing per host. One running without an asked option
    is restarted alone, with the options it had that the asked ones do not replace; the stacks that need it
    keep running. A stack starts once its needs are up, so stacks with nothing between them (other hosts, or
    no needs) start together; each prints its lines when it is done. A failed stack that others need stops
    the rest (those under way finish), unless its ready topics publish from a copy started elsewhere: that
    one is used. OPTIONS: --with names for every chosen stack that has them, or {stack: [option]} (a command's
    needs: each stack only its own, never refused). BY: the command the stacks are for (it said why already).
    SEEN: {stack: 'external' or 'down'} the caller already found outside astro."""
    stacks = parse(robot.astro)
    chosen = select(stacks, names)
    per = options if isinstance(options, dict) else None
    options = sorted({o for opts in per.values() for o in opts}) if per is not None else list(options)
    unknown = [] if per is not None else [o for o in options if not any(o in s.options for s in chosen)]
    if unknown:
        raise config.Error(f'--with {", ".join(unknown)}: no chosen stack has that option '
                           f'({", ".join(sorted({o for s in stacks.values() for o in s.options})) or "none"})')
    own = [s for s in chosen if s.run]
    states, hand = states_and_hand(robot, own, sorted({o for s in own for o in s.options}), say=False) \
        if own else ({}, {})
    hand = {n: rows for n, rows in hand.items() if rows}

    def wants(stack):
        return [o for o in (per.get(stack.name, []) if per is not None else options) if o in stack.options]

    def present(stack):
        return [o for o, on in ((states.get(stack.name) or (False, {}))[1]).items() if on]

    running = {s.name for s in own if (states.get(s.name) or (False,))[0]
               and all(o in present(s) for o in wants(s))}
    starting = [s for s in own if s.name not in running]
    # a stack whose own process is down may run outside astro: its publishers, one listing per host
    seen = dict(seen or {})
    where = {} if force else dict(seen, **outside_all(robot, [
        s for s in starting if states.get(s.name) is not None and not states[s.name][0] and s.name not in seen]))
    if starting and not clock.guard(robot, list(dict.fromkeys(host_of(robot, s) for s in starting))):
        return 1
    width, cleaned, lock = max(len(s.name) for s in chosen), set(), threading.Lock()

    def use_outside(stack, why):
        """True, with the using line, when STACK's own copy is not up but its ready topics publish."""
        if not (stack.run and stack.ready) or outside(robot, stack)[0] != 'external':
            return False
        with lock:
            print(USING.format(stack.name) + f' (astro\'s own start: {why})')
        log.write(root, 'stack', f'outside {stack.name}  {host_of(robot, stack)}', robot.astro.get('events'),
                  echo=False)
        return True

    def one(stack):
        """True when STACK is up (or used as it runs outside astro); prints its lines in one block."""
        host = host_of(robot, stack)
        how, tail, out = 'external', [], []
        t0 = time.monotonic()
        took = {}
        asked = wants(stack)
        line = command(stack, asked)
        if asked and not stack.run:
            with lock:
                print(f'{stack.name} is started elsewhere (run: null): --with {", ".join(asked)} not applied')
        if stack.name in running:
            how = 'running'
        else:
            up_now = bool((states.get(stack.name) or (False,))[0])
            if stack.run and not up_now and not force and stack.name not in where:
                where[stack.name] = outside(robot, stack)[0]       # its host did not answer the state check
            external = stack.run and where.get(stack.name) == 'external'
            left = None if force or external else hand.get(stack.name)
            if left and stack.ready:      # it gives nothing: look again, as a busy graph can hide a running one
                external = outside(robot, stack)[0] == 'external'
            if left and not external and (stack.ready or not any(by == 'INT' for *_, by in left)):
                why = 'runs outside astro' + (f' but gives none of {" ".join(stack.ready)}' if stack.ready else '')
                with lock:
                    print('\n'.join([f'{stack.name:<{width}}  FAILED  {host}  {why}: not started beside it']
                                    + listing(left, host)))
                log.write(root, 'stack', f'fail  {stack.name}  {host}  {why}', robot.astro.get('events'), echo=False)
                return False
            external = external or bool(left)
            took['check'] = time.monotonic() - t0
            if external:
                if not (asked and stack.stop):
                    if not (stack.name in seen and not asked):     # the caller said so already
                        with lock:
                            print(USING.format(stack.name) + (f'; --with {", ".join(asked)} not applied (it has '
                                                              'no stop: line to restart it with)' if asked else ''))
                    log.write(root, 'stack', f'outside {stack.name}  {host}', robot.astro.get('events'), echo=False)
                    return True
                with lock:
                    print(f'{stack.name} runs outside astro: restarting it with {", ".join(asked)}')
                run_on(robot, stack, stack.stop, light=True)
                deadline = time.time() + STOP_S
                while outside(robot, stack)[0] == 'external' and time.time() < deadline:
                    time.sleep(1)
            elif up_now:     # astro's own copy without an asked option: it alone stops and starts again
                had = present(stack)
                line = command(stack, kept(stack, had, asked))
                missing = [o for o in asked if o not in had]
                if not by:     # a command's needs: ensure said it before anything moved
                    with lock:
                        print(f'restarting {stack.name} alone to add {", ".join(missing)}; starts with '
                              f'{", ".join(kept(stack, had, asked))}, what needs it keeps running')
                run_on(robot, stack, stop_script(stack.name, robot_data(robot)), light=True)
        with lock:                  # a host's stale files go once, before its first start
            clean = bool(stack.run) and how != 'running' and host not in cleaned
            if clean:
                cleaned.add(host)
        if clean:
            clean_shm(robot, stack)
        if stack.run and how != 'running':
            t1 = time.monotonic()
            code, lines = run_on(robot, stack, start_script(stack.name, line, robot_data(robot)))
            took['start'] = time.monotonic() - t1
            state = (tagged(lines, 'astro-stack') or ['failed'])[-1].split()[0]
            tail = tagged(lines, 'astro-log')
            how = state
        if how in ('failed', 'exited'):
            rates, ok = {}, False
        elif how == 'running':      # its process runs with every asked option: no ROS probe (astro status has rates)
            rates, ok = {}, True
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
        if how == 'running':
            text = 'already running' + (f' with {", ".join(present(stack))}' if present(stack) else '')
        if ok:
            out.append(f'{stack.name:<{width}}  up      {host}  {text}'.rstrip())
            log.write(root, 'stack', f'{"ok   " if how == "running" else "up   "} {stack.name}  {host}  {text}',
                      robot.astro.get('events'), echo=False)
        else:
            why = 'not running' if how in ('failed', 'exited') or rates.get('_dead') else f'not ready in {READY_S:.0f} s'
            if how != 'running' and use_outside(stack, why):
                return True
            out.append(f'{stack.name:<{width}}  FAILED  {host}  {why}  {text}'.rstrip())
            out += [f'    {line}' for line in tail]
            log.write(root, 'stack', f'fail  {stack.name}  {host}  {why}  {text}', robot.astro.get('events'),
                      echo=False)
            fieldlog.auto(robot, 'stack', stack.name, why, '\n'.join([f'{host}: {line}'] + tail))
        with lock:
            print('\n'.join(out))
        return ok

    pending, live, ready, failed, stop = list(chosen), {}, set(running), 0, False
    with concurrent.futures.ThreadPoolExecutor(len(chosen)) as pool:
        while True:
            for stack in [] if stop else list(pending):
                if all(n in ready for n in stack.needs):
                    pending.remove(stack)
                    live[pool.submit(one, stack)] = stack
            if not live:
                break
            done, _ = concurrent.futures.wait(live, return_when=concurrent.futures.FIRST_COMPLETED)
            for future in done:
                stack = live.pop(future)
                if future.result():
                    ready.add(stack.name)
                    continue
                failed += 1
                later = [s.name for s in chosen if stack.name in s.needs]
                if later and not stop and stack.name not in running:   # one already running: the rest run on it
                    stop = True
                    with lock:
                        print(f'stopping here: {", ".join(later)} need {stack.name} (astro logs {stack.name})')
    return 1 if failed else 0


def dependents(stacks, names):
    """NAMES and every stack that needs one of them, directly or through another, in profile order. Never
    NAMES' own needs: stopping drive stops navigation, not the sensors drive runs on."""
    for name in names:
        if not named(stacks, name):
            raise config.Error(f'no stack {name!r} (stacks: {", ".join(stacks) or "none in astro.stacks"})')
    hit = {n for name in names for n in named(stacks, name)}
    grew = True
    while grew:
        more = {s.name for s in stacks.values() if s.name not in hit and hit & set(s.needs)}
        hit |= more
        grew = bool(more)
    return [s for s in stacks.values() if s.name in hit]


def down(robot, root, names):
    """Stop NAMES (none: every stack) and what needs them, dependents first. Returns 1 when one may still run."""
    return 1 if stop_stacks(robot, root, names) else 0


def stop_stacks(robot, root, names):
    """down's work; returns the names of the stacks that may still run: their host was not reached, they or programs
    of theirs run outside astro's pid files (left_over), which are named and not stopped, since they may be somebody's
    own, or that could not be told. A simulator's containers see each other's processes, so there only pid files
    count."""
    stacks, running = parse(robot.astro), []
    look = not getattr(robot, 'is_sim', False)
    asked = {n for name in names or () for n in named(stacks, name)}
    for stack in reversed(dependents(stacks, names) if names else list(stacks.values())):
        host = host_of(robot, stack)
        if not stack.run:
            if not asked or stack.name in asked:
                print(f'{stack.name}  not astro\'s to stop  {host}: something else starts it (run: null)')
            continue
        _, lines = run_on(robot, stack, stop_script(stack.name, robot_data(robot),
                                                    look_script([stack.run], stacks) if look else ''), light=True)
        how = (tagged(lines, 'astro-stack') or ['unreachable'])[-1].split()[0]
        found = left_over(stack, stacks, lines) if look and how != 'unreachable' else ([], [])
        left, unsure = found or ([], [])
        if how != 'down' or found is not None and not left and not unsure:
            print(f'{stack.name}  {how}  {host}')
        if found is None:
            print(f'{stack.name}  NOT CHECKED  {host}: no answer whether it runs outside astro')
        if left:
            what = 'started outside astro' if any(by == 'INT' for *_, by in left) else 'its programs run without a launch'
            print('\n'.join([f'{stack.name}  STILL RUNNING  {host}: {what}, so not stopped'] + listing(left, host)))
        if unsure:
            print('\n'.join([f'{stack.name}  NOT CHECKED  {host}: programs left by a launch that ended, and no stack\'s '
                             'launch file names them'] + listing(unsure, host)))
        if left or unsure or found is None or how == 'unreachable':
            running.append(stack.name)
        if how != 'down' or left or unsure:
            word = f'{how:<5} {stack.name}  {host}' + ''.join(
                f'  {text}: {" ".join(pid for pid, *_ in rows)}' for text, rows in (
                    ('still running outside astro', left), ('left by a launch, not known whose', unsure)) if rows)
            log.write(root, 'stack', word, robot.astro.get('events'), echo=False)
    return running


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


def states_of(robot, stacks, options, say=True):
    """{name: (up, {option: in its running command})} for STACKS, one ssh per host; None for those on a host
    not reached (SAY: print that they are skipped)."""
    return states_and_hand(robot, stacks, options, say)[0]


def states_and_hand(robot, stacks, options, say=True):
    """(states_of's map, {name: left_over's rows} of those whose own process is down but which run outside astro, with
    no rows when that could not be told): process and pid-file checks only, no ROS, in one light call per host, the
    hosts at once. Not on a simulator: its containers see the whole host's processes (pid: host), where a parallel
    sim instance runs the same lines in another ROS domain."""
    data, out, hand, known = robot_data(robot), {}, {}, parse(robot.astro)
    look = not getattr(robot, 'is_sim', False)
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
        body += look_script([s.run for s in group], known) if look else ''
        return run_on(robot, group[0], prelude(data) + body, quiet=True, light=True)[1]
    for group, lines in zip(groups.values(), fan_out(ask, groups.values())):
        if not tagged(lines, 'astro-ps'):     # not reached: neither started nor stopped
            if say:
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
        for stack in group if look else ():
            left = left_over(stack, known, lines)
            if not found[stack.name][0] and (left is None or any(left)):
                hand[stack.name] = left[0] if left else []
    return out, hand


def ensure(robot, root, by, needs=(), conflicts=()):
    """Before command BY runs: stop its conflicts that are up, start its needs that are down and restart
    alone those up without a needed option, keeping the stacks that need them running (one line each saying
    why, before anything moves). Returns 0, up's exit code when a needed stack failed, or 1 when a conflict may still
    run: started outside astro, it is named and left alone, or whether it runs could not be told."""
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
    states, hand = states_and_hand(robot, involved, asked)
    seen = {n: (True, {}) if state is None or n in hand else state for n, state in states.items()}
    stop = plan(stacks, (), conflicts, seen)[0]      # a conflict started by hand too, or that may run for all we know
    _, start, restart, _ = plan(stacks, needs, conflicts, states)
    per = {}                      # each stack only the options asked of it
    for w in needs:
        name, opts = split_need(w)
        for n in named(stacks, name):
            per.setdefault(n, []).extend(o for o in opts if o in stacks[n].options)
    for name, why in stop:
        print(f'stopping {name} ({why or by + " conflicts with it"})')
        if name in stop_stacks(robot, root, [name]):
            print(f'{by} not started: {name} may still run; end it first')
            return 1
    where = outside_all(robot, [stacks[name] for name in start])
    for name in list(start):    # one started outside astro is used, never started a second time
        if where.get(name) == 'external':
            print(USING.format(name))
            start.remove(name)
    for name in start:
        if not hand.get(name):    # else up says why it does not start beside it
            print(f'starting {name} (needed by {by})')
    for name in restart:
        missing = [o for o in per.get(name, []) if not (states.get(name) or (False, {}))[1].get(o)]
        users = [s.name for s in dependents(stacks, [name])[1:] if (states.get(s.name) or (False,))[0]]
        print(f'restarting {name} alone to add {", ".join(missing)} ({by} needs '
              f'{"+".join([stacks[name].group] + missing)})' + (f'; {", ".join(users)} keep running' if users else ''))
    if not start and not restart:
        return 0
    return up(robot, root, start + restart, per, by=by, seen=where)


def main_up(robot, root, args):
    try:
        return up(robot, root, args.names, [o for words in args.options for o in words.split(',') if o],
                  args.force)
    except KeyboardInterrupt:
        print('\ninterrupted: started stacks keep running (astro status, astro down)', file=sys.stderr)
        return 130
