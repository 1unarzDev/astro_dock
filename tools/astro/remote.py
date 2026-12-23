"""`astro on NAME [cmd...]` and `astro sim VERB`: where a command runs.

NAME is a registry host of the robot (exact name, else a unique substring; any robot's registry when the
current one has none) reached over ssh, then `docker exec` into its dev container; or a robot profile
whose registry has no ssh host (the sim), run on this machine with that robot's environment: inside the
registry host's `container:` when it names one, else this checkout's dev container, else (already in a
container with ROS) right here."""
import contextlib
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys

from . import config
from .engine import log


def _tty():
    return sys.stdin.isatty() and sys.stdout.isatty()


def _members(root):
    return sorted(d.name for d in Path(root).iterdir() if (d / 'profile.yaml').exists()) if root else []


def find_host(here, name):
    """(robot, host name, spec) for NAME among the registry hosts: HERE's (the current robot, or None) first."""
    robots = [here] if here else []
    root = config.profiles_root()
    for member in _members(root):
        if not here or member != here.name:
            try:
                robots.append(config.Robot(member))
            except config.Error:
                continue
    for exact in (True, False):
        for robot in robots:
            hosts = robot.hosts()
            found = [h for h in hosts if (h == name if exact else name in h) and hosts[h]['ssh']]
            if len(found) == 1:
                return robot, found[0], hosts[found[0]]
            if len(found) > 1:
                raise config.Error(f'{name!r} matches several hosts of {robot.name}: {", ".join(found)}')
    listed = sorted({h for v in robots for h, s in v.hosts().items() if s['ssh']})
    raise config.Error(f'no ssh host matches {name!r} (hosts: {", ".join(listed) or "none"}; '
                       f'local robots: {", ".join(local_robots()) or "none"})')


def local_robots():
    out = []
    for member in _members(config.profiles_root()):
        try:
            robot = config.Robot(member)
        except config.Error:
            continue
        hosts = robot.hosts()
        if robot.registry and hosts and not any(spec['ssh'] for spec in hosts.values()):
            out.append(member)
    return out


MUX_PERSIST_S = 60     # an idle shared ssh connection stays open this long after its last call


def mux_dir():
    """The private directory (0700, ours) for shared ssh connection sockets: $XDG_RUNTIME_DIR/astro-ssh, else
    /tmp/astro-ssh-UID; None when neither is safe, or ASTRO_SSH_MUX=0 (no sharing)."""
    if os.environ.get('ASTRO_SSH_MUX') == '0':
        return None
    run = os.environ.get('XDG_RUNTIME_DIR')
    path = Path(run, 'astro-ssh') if run and os.access(run, os.W_OK) else Path(f'/tmp/astro-ssh-{os.getuid()}')
    try:
        path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
    except OSError:
        return None
    ok = stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
    return path if ok else None


def mux_options():
    """ssh -o words sharing one connection per destination (ControlMaster=auto): the first call opens it,
    the next ones within MUX_PERSIST_S s reuse it (no new handshake, no new jump)."""
    path = mux_dir()
    if path is None:
        return []
    return ['-o', 'ControlMaster=auto', '-o', f'ControlPersist={MUX_PERSIST_S}', '-o', f'ControlPath={path}/%C']


def ssh_base(robot, host, spec):
    """(ssh words, target) reaching HOST's own shell: the operator key and the via jump host when set, over
    a shared connection (mux_options)."""
    if not spec['address']:
        raise config.Error(f'{host} has no address in {robot.registry}')
    target = f'{spec["user"]}@{spec["address"]}' if spec['user'] else spec['address']
    # an unreachable host fails in seconds, never hangs; a shared connection the Wi-Fi dropped is noticed in
    # about 4 s (keepalives), so the next command opens a fresh one instead of waiting on a dead socket
    words = ['ssh', '-o', 'ConnectTimeout=8', '-o', 'ServerAliveInterval=2', '-o', 'ServerAliveCountMax=2'] \
        + mux_options()
    key_dir = robot.hosts_kind.get('operator_key')
    if key_dir:
        base = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / str(key_dir)
        if (base / 'id_ed25519').exists():
            words += ['-i', str(base / 'id_ed25519'), '-o', f'UserKnownHostsFile={base / "known_hosts"}']
    if spec['via']:
        via = robot.hosts().get(spec['via'])
        if via and via['address']:
            words += ['-J', f'{via["user"]}@{via["address"]}' if via['user'] else via['address']]
    return words, target


def host_shell(robot, host, spec, script):
    """argv running SCRIPT (bash) in HOST's own shell over ssh, outside its container (clocks, chrony)."""
    words, target = ssh_base(robot, host, spec)
    return words + ['-o', 'BatchMode=yes', target, 'bash -c ' + shlex.quote(script)]


def container_find(robot, spec):
    """(shell that sets c, the container word) naming a registry host's dev container in its own shell."""
    name = spec['container'] or (robot.hosts_kind.get('container') or {}).get('name') \
        or config.compose_default_container()
    project = robot.hosts_kind.get('compose_project')
    find = ''
    if not spec['container']:   # the dev service of the host's compose project, else any compose dev service, else the name
        dev = '--filter label=com.docker.compose.service=dev'
        if project:
            find = f'c=$(docker ps -q --filter label=com.docker.compose.project={shlex.quote(project)} {dev} | head -n1); '
        find += f'[ -n "$c" ] || c=$(docker ps -q {dev} | head -n1); '
    return find, (f'"${{c:-{name}}}"' if find else shlex.quote(name))


def ssh_command(robot, host, spec, cmd, tty, light=False):
    """argv running CMD (none: a shell) in HOST's dev container. LIGHT: without the container's BASH_ENV
    shell setup (ROS, DDS pinning: seconds on a robot computer), for scripts that need no ROS."""
    words, target = ssh_base(robot, host, spec)
    find, container = container_find(robot, spec)
    words += ['-t'] if tty else []
    tz = '-e TZ="$(tail -n1 /etc/localtime 2>/dev/null)" '   # one clock: the container keeps its host's
    tz += '-e BASH_ENV= ' if light else ''
    remote = f'{find}docker exec {"-it" if tty else "-i"} {tz}{container} bash'
    if cmd:
        remote += ' -c ' + shlex.quote(' '.join(cmd))
    return words + [target, remote]


def local_env(robot, inside):
    """The robot's variables; paths stay as written (~, workspace-relative) when they cross into a container,
    whose own shell resolves the network env and registry from ASTRO_ROBOT (dev.bashrc)."""
    env = robot.env()
    if not inside:
        for key in ('ASTRO_DATA', 'ASTRO_NETWORK_ENV', 'ASTRO_REGISTRY', 'ASTRO_VESSEL'):
            env.pop(key, None)                    # the container resolves its own from the profile
        raw = robot.state_raw() if robot.astro.get('state') else ''
        for key in ('ASTRO_STATE', str(robot.astro.get('state_env') or '')):
            if key in env and raw:
                env[key] = raw
        layers = [container_path(layer) for layer in env.get('TETHER_MAP', '').split(':')]
        if all(layers):
            env['TETHER_MAP'] = ':'.join(layers)
        else:                                     # a layer outside this checkout: the container resolves its own
            env.pop('TETHER_MAP', None)
    return env


def container_path(path):
    """PATH inside this checkout's dev container (the workspace is mounted at the compose file's ROS_WS), or ''
    when it lies outside the checkout."""
    compose = config.WS / '.devcontainer' / 'docker-compose.yml'
    try:
        ws = next((line.split(':', 1)[1].strip() for line in compose.read_text().splitlines()
                   if line.strip().startswith('ROS_WS:')), '')
        relative = Path(path).relative_to(config.WS)
    except (OSError, ValueError):
        return ''
    return f'{ws}/{relative}' if ws and path else ''


def in_container():
    return Path('/.dockerenv').exists() or bool(os.environ.get('ROS_DISTRO'))


def local_words(robot, container, cmd, tty, light=False):
    """(argv, env) running `bash -c cmd` (no cmd: a shell) with the robot's environment on this machine:
    in CONTAINER, else this checkout's dev container, else right here when already in a container. LIGHT:
    as ssh_command."""
    if not container and in_container():
        args = ['bash', '-c', cmd] if cmd else ['bash', '-i']
        env = dict(os.environ, **local_env(robot, True))
        if light:
            env.pop('BASH_ENV', None)
        return args, env
    if not container:
        container = config.dev_container()
        if not container:
            raise config.Error('no running dev container for this checkout (start it, or name one with '
                               f'container: on the {robot.name} registry host)')
    words = ['docker', 'exec', '-it' if tty else '-i'] + (['-e', 'BASH_ENV='] if light else [])
    if log.posix_tz():
        words += ['-e', f'TZ={log.posix_tz()}']      # one clock: the container keeps the host's
    for key, value in local_env(robot, False).items():
        words += ['-e', f'{key}={value}']
    return words + [container, 'bash'] + (['-c', cmd] if cmd else []), None


LOCAL_ADDRESSES = ('127.0.0.1', 'localhost', '::1')


def is_here(host, spec, me=None):
    """True when registry HOST is this machine: this machine's own registry name (ME, else config.this_host()),
    the name localhost, or an address that is the loopback (a sim profile's one host)."""
    me = config.this_host() if me is None else me
    return bool(host) and (host == me or host == 'localhost' or str(spec.get('address') or '') in LOCAL_ADDRESSES)


def place(robot, host):
    """(name, spec) of HOST in the robot's registry: a host name, else the one host with that role."""
    hosts = robot.hosts()
    if host in hosts:
        return host, hosts[host]
    found = [h for h, spec in hosts.items() if host in spec['roles']]
    if len(found) != 1:
        raise config.Error(f'{host!r} is {"several hosts" if found else "no host or role"} of {robot.name} '
                           f'({", ".join(found or hosts) or "no registry"})')
    return found[0], hosts[found[0]]


def words(robot, host, spec, cmd, tty=False, light=False):
    """(argv, env) running `bash -c cmd` in HOST's dev container: ssh + docker exec, or here when HOST is this
    machine (its own host shell must not ssh to itself) or has ssh: false. LIGHT: as ssh_command."""
    if spec['ssh'] and not is_here(host, spec):
        return ssh_command(robot, host, spec, [cmd] if cmd else [], tty, light), None
    return local_words(robot, spec['container'], cmd, tty, light)


def home_words(robot, home, args, tty, env=None):
    """(host name, argv, env) running `astro ARGS` on HOME (a registry host or role) in its dev container,
    with ENV's variables set. ASTRO_HERE=1 keeps it there."""
    host, spec = place(robot, home)
    env = {'ASTRO_ROBOT': robot.name, **(env or {})}         # the same robot there
    sets = ''.join(f'{k}={shlex.quote(str(v))} ' for k, v in env.items())
    cmd = f'ASTRO_HERE=1 {sets}astro' + ''.join(' ' + shlex.quote(a) for a in args)
    argv, env = words(robot, host, spec, cmd, tty)
    return host, argv, env


# ---- forwarded marks: never lost ----------------------------------------------------------------------
# A forwarded mark is sent in the background (deliver_mark). When its ssh fails it is appended to a local
# pending file (ISO time, a tab, the text) and sent again, with its original time (`astro mark --at ISO`),
# after the next forwarded command that succeeds or by astro sync.

MARK_TIMEOUT = 20      # seconds a forwarded mark's ssh may take


def pending_path(robot):
    base = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state')
    return base / 'astro' / f'{robot.name}-marks.pending'


@contextlib.contextmanager
def _locked(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a+') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        yield handle


def queue_mark(robot, at, text):
    path = pending_path(robot)
    with _locked(path) as handle:
        handle.write(f'{at}\t{" ".join(str(text).split())}\n')
        handle.flush()
        os.fsync(handle.fileno())     # a queued mark survives a power cut
    return path


def send_mark(robot, home, at, words):
    """True when `astro mark --at AT WORDS` ran on HOME (exit 0) within MARK_TIMEOUT s."""
    try:
        _, argv, env = home_words(robot, home, ['mark', '--at', at, *words], False)
        done = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=MARK_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired, config.Error):
        return False
    return done.returncode == 0


def replay_marks(robot, home):
    """Send the pending marks to HOME in order, keeping those from the first failure on. (sent, left)."""
    path = pending_path(robot)
    if not path.exists():
        return 0, 0
    with _locked(path) as handle:
        rows = [line.rstrip('\n').split('\t', 1) for line in handle if '\t' in line]
        sent = 0
        for at, text in rows:
            if not send_mark(robot, home, at, text.split()):
                break
            sent += 1
        handle.seek(0)
        handle.truncate()
        handle.writelines(f'{at}\t{text}\n' for at, text in rows[sent:])
        handle.flush()
        os.fsync(handle.fileno())
    if not rows[sent:]:
        path.unlink(missing_ok=True)
    if sent:
        print(f'astro: sent {sent} pending mark{"s" if sent > 1 else ""} to {home}'
              + (f'; {len(rows) - sent} still pending in {path}' if rows[sent:] else ''), file=sys.stderr)
    return sent, len(rows) - sent


def deliver_mark(robot, home, at, words):
    """The background half of a forwarded mark: send it, else keep it pending and say so in one line."""
    if send_mark(robot, home, at, words):
        replay_marks(robot, home)
        return 0
    path = queue_mark(robot, at, ' '.join(words))
    print(f'astro mark: {home} not reachable; kept in {path} (sent on the next forwarded command or astro sync)',
          file=sys.stderr)
    return 1


def mark_time(at):
    """A mark's --at (ISO, with or without an offset) as a local naive datetime."""
    try:
        when = datetime.datetime.fromisoformat(at)
    except ValueError:
        raise config.Error(f'--at {at}: expected an ISO time (YYYY-MM-DDTHH:MM:SS[+HH:MM])') from None
    return when.astimezone().replace(tzinfo=None) if when.tzinfo else when


def on(here, name, cmd):
    """`astro on NAME [cmd]`: HERE is the current robot (or None)."""
    tty = _tty()
    root = config.profiles_root()
    if name in _members(root) and name in local_robots():
        robot = config.Robot(name)
        container = next((s['container'] for s in robot.hosts().values() if s['container']), '')
        argv, env = local_words(robot, container, ' '.join(cmd), tty)
        if env is not None:
            os.execvpe(argv[0], argv, env)
        return subprocess.call(argv)
    robot, host, spec = find_host(here, name)
    argv, env = words(robot, host, spec, ' '.join(cmd or []), tty)     # typed on HOST itself: right here, no ssh
    return subprocess.call(argv, env=env)


def wake(root=config.WS, run=subprocess.call, who='astro'):
    """(this checkout's running dev container or '', exit code): a stopped one is started as it is (docker
    start, said in one line by WHO), never rebuilt; '' when there is none at all."""
    container = config.dev_container(root)
    stopped = '' if container else config.dev_container(root, stopped=True)
    if stopped:
        print(f'{who}: starting the stopped dev container as it is (docker start {stopped})', file=sys.stderr)
        code = run(['docker', 'start', stopped])
        if code:
            return '', code
        container = config.dev_container(root)
        if not container:
            raise config.Error(f'the dev container {stopped} did not start (docker logs {stopped} says why)')
    return container, 0


def container_cwd(container, cwd):
    """CWD as CONTAINER sees it, through the mount holding it (one mounted at the same path first), or ''
    when no mount holds it."""
    run = subprocess.run(['docker', 'inspect', '--format', '{{json .Mounts}}', container],
                         capture_output=True, text=True)
    try:
        mounts = json.loads(run.stdout) or []
    except ValueError:
        return ''
    best = None
    for mount in mounts:
        source, target = mount.get('Source') or '', mount.get('Destination') or ''
        try:
            rest = Path(cwd).relative_to(source)
        except ValueError:
            continue
        rank = (len(source), source == target)
        if best is None or rank > best[0]:
            best = (rank, str(Path(target) / rest) if str(rest) != '.' else target)
    return best[1] if best else ''


def into_container(args, env, tty=None, root=config.WS, run=subprocess.call):
    """(argv, exit code) running `astro ARGS` in this checkout's dev container (wake starts a stopped one),
    in the same directory when it is mounted there, with ENV's variables; argv is None with a one-line hint
    when this computer has no dev container."""
    container, code = wake(root, run)
    if code:
        return None, code
    if not container:
        print('astro: this computer has no ROS and no dev container to run it in; create one with astro start '
              '(first time: ./setup.linux.sh)', file=sys.stderr)
        return None, 1
    # argv, never a joined string: the container's bash (its BASH_ENV gives the robot's ROS) runs astro "$@"
    return container_words(container, ['bash', '-c', 'exec astro "$@"', 'astro', *args], env, tty), 0


def container_words(container, argv, env, tty=None):
    """docker exec words running ARGV in CONTAINER in this directory (when mounted there), with ENV's variables
    and this computer's clock; -it on a terminal."""
    tty = _tty() if tty is None else tty
    words = ['docker', 'exec', '-it' if tty else '-i']
    workdir = container_cwd(container, os.getcwd())
    if workdir:
        words += ['-w', workdir]
    if log.posix_tz():
        words += ['-e', f'TZ={log.posix_tz()}']      # one clock: the container keeps the host's
    for key, value in env.items():
        words += ['-e', f'{key}={value}']
    return words + [container, *argv]


def start(root=config.WS, run=subprocess.call, robot=None):
    """`astro start`: a shell in this checkout's dev container, in this terminal with the robot's environment
    (as `astro on` gives one). A running container opens as it is and a stopped one is started as it is
    (`docker start`): neither is rebuilt or recreated. Only with no container at all is one created: prebuild.sh
    first, every time (it writes the robot's ROS domain, container name and config dir from the profile; an
    old override or a missing .env would give Compose's generic defaults), then `devcontainer up`, else
    `docker compose up -d --no-recreate dev`."""
    if in_container():
        print('astro start: already inside a container (astro on HOST opens one of the robot\'s)')
        return 0
    container, code = wake(root, run, 'astro start')
    if code:
        return code
    if not container:
        dev = Path(root) / '.devcontainer'
        print('astro start: no dev container yet; prebuild.sh writes its settings from the robot profile first')
        code = run([str(dev / 'prebuild.sh')])
        if code:
            return code
        up = (['devcontainer', 'up', '--workspace-folder', str(root)] if shutil.which('devcontainer') else
              ['docker', 'compose', '-f', str(dev / 'docker-compose.yml'), '-f',
               str(dev / 'docker-compose.override.yml'), 'up', '-d', '--no-recreate', 'dev'])
        print(f'astro start: no dev container yet, creating it ({shlex.join(up[:2])})')
        code = run(up)
        if code:
            return code
        container = config.dev_container(root)
        if not container:
            raise config.Error('the dev container did not come up (docker ps shows what runs)')
    if robot is None:                     # no profile set yet: a plain shell, no robot environment
        argv = ['docker', 'exec', '-it' if _tty() else '-i', container, 'bash']
    else:
        argv, _ = local_words(robot, container, '', _tty())
    argv[3:3] = display_words()
    os.execvp(argv[0], argv)


def display_words(env=None):
    """`docker exec` words that give a shell this desktop's display, so rviz2 opens a window: DISPLAY as it is now
    (the container keeps the one it was created with, which a later login changes), and this user allowed on the X
    server (xhost +SI:localuser, which a container user of the same uid passes; Wayland desktops serve it through
    Xwayland). Nothing without a display."""
    env = os.environ if env is None else env
    display = env.get('DISPLAY')
    if not display:
        return []
    if shutil.which('xhost'):
        user = env.get('USER') or env.get('LOGNAME') or ''
        if user:
            try:
                subprocess.run(['xhost', f'+SI:localuser:{user}'], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass
    return ['-e', f'DISPLAY={display}']


VAR = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}|\$([A-Za-z_][A-Za-z0-9_]*)')


def expand(text, env=None):
    """~ and $VAR / ${VAR} / ${VAR:-default}, from env (default os.environ)."""
    env = os.environ if env is None else env

    def one(match):
        name = match.group(1) or match.group(3)
        value = env.get(name, '')
        return value if value else (match.group(2) or '')
    return os.path.expanduser(VAR.sub(one, str(text)))


def sim_robot():
    wanted = os.environ.get('ASTRO_SIM')
    if wanted:
        return config.Robot(wanted)
    found = []
    for member in _members(config.profiles_root()):
        try:
            robot = config.Robot(member)
        except config.Error:
            continue
        if robot.astro.get('sim'):
            found.append(robot)
    if len(found) != 1:
        raise config.Error('no robot profile has astro.sim (the sim backend command: CMD up|down|status)'
                           if not found else f'several profiles have astro.sim ({", ".join(v.name for v in found)}); '
                                             'set ASTRO_SIM=NAME')
    return found[0]


def backend_words(command, env=None):
    """A sim profile's astro.sim (or update line) as argv, its program found: a bare name on PATH, else in
    ~/.local/bin (where install scripts put programs; a non-login shell may not have it on PATH); a path as written
    when it exists, else the same name found that way (a profile from when it named a checkout's launcher)."""
    words = shlex.split(expand(command, env))
    if not words or (os.sep not in words[0] and shutil.which(words[0], path=(env or os.environ).get('PATH'))) \
            or (os.sep in words[0] and os.path.exists(words[0])):
        return words
    name = os.path.basename(words[0])
    found = shutil.which(name, path=(env or os.environ).get('PATH')) or shutil.which(name, path=str(local_bin()))
    if found:
        words[0] = found
    return words


def local_bin():
    """~/.local/bin: where install scripts (crane's, uv's) put programs."""
    return Path(os.path.expanduser('~/.local/bin'))


def sim(verb, args):
    robot = sim_robot()
    command = robot.astro.get('sim')
    if not command:
        raise config.Error(f'robot profile {robot.name} has no astro.sim (the sim backend command)')
    env = dict(os.environ, **robot.env())
    words = backend_words(command, env) + [verb] + list(args)
    return subprocess.call(words, env=env)
