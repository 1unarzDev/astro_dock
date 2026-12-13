"""`astro rec start [preset] [label] | stop | ls`: ros2 bag record (mcap, zstd chunks, 60 s splits: the bags
file's record: section) into
<data>/<date>/bags/<HHMMSS>[-label]/, its pid in <data>/<date>/.rec.pid; ls shows each bag's span and the
log lines inside it. `rec fetch` (finding and copying bags between the computers) is fetch.py."""
import datetime
import os
from pathlib import Path
import signal
import subprocess
import time


from . import config, durable
from .engine import log


def presets(robot):
    data = config.load_yaml(robot.path('bags')) or {}
    data = data.get('presets', data) if isinstance(data, dict) else {}
    if not isinstance(data, dict) or not data:
        raise config.Error(f'{robot.path("bags")}: expected presets, NAME: [topics] or NAME: all')
    return data


def settings(robot):
    """The bags file's record: section with defaults: split_s (one file per this many s, so finished pieces
    can be copied while recording goes on) and storage_preset (mcap chunk compression)."""
    data = config.load_yaml(robot.path('bags')) or {}
    out = {'split_s': 60, 'storage_preset': 'zstd_fast'}
    out.update((data.get('record') or {}) if isinstance(data, dict) else {})
    return out


def parts(table, name):
    """[(preset, topics, host or None)] a preset records: NAME: [topics] | all, NAME: {topics, host}, or
    NAME: {with: [preset, ...]} (several presets at once, each on its own host)."""
    value = table[name]
    if isinstance(value, dict) and 'with' in value:
        return [p for sub in value['with'] for p in parts(table, sub)]
    if isinstance(value, dict):
        return [(name, value.get('topics', 'all'), value.get('host'))]
    return [(name, value, None)]


def remote_file(root):
    return log.day_dir(root) / '.rec.remote'


def elsewhere(robot, host):
    """(name, spec) of HOST when it is another computer than this one, else None (record here)."""
    if not host or os.environ.get('ASTRO_REC_LOCAL') == '1':
        return None
    from . import remote
    name, spec = remote.place(robot, host)
    return None if remote.is_here(name, spec) else (name, spec)


def on_host(robot, name, spec, words):
    """Run `astro rec WORDS` in NAME's dev container, recording there; returns (code, output)."""
    from . import remote
    import shlex
    argv, env = remote.words(robot, name, spec, 'ASTRO_REC_LOCAL=1 astro rec ' + shlex.join(words + ['--here']))
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    return done.returncode, (done.stdout + done.stderr).strip()


def pid_file(root):
    return log.day_dir(root) / '.rec.pid'


def running(root):
    path = pid_file(root)
    if not path.exists():
        return None
    pid, _, directory = path.read_text().partition(' ')
    return (int(pid), directory.strip()) if log.pid_alive(pid) else None


def start(robot, words, wait=True):
    """Record a bag. WAIT: return once the recorder runs and has subscribed (its start line is in the bag).
    Otherwise return at once a function that waits for that (and raises config.Error when the recorder
    exited), for a caller with other work meanwhile (astro test: its node and gates)."""
    root = robot.data_root()
    if running(root):
        raise config.Error(f'already recording {running(root)[1]} (astro rec stop)')
    table = presets(robot)
    preset = words[0] if words and words[0] in table else next(iter(table))
    label = '-'.join(words[1:] if words and words[0] in table else words)
    chosen = parts(table, preset)
    local = [p for p in chosen if not elsewhere(robot, p[2])]
    for sub, _, host in chosen:
        away = elsewhere(robot, host)
        if away:
            code, said = on_host(robot, *away, ['start', sub] + ([label] if label else []))
            print(f'{away[0]}: {said.splitlines()[-1] if said else ""}' if code == 0
                  else f'{away[0]}: rec start {sub} failed ({said.splitlines()[-1] if said else code})', flush=True)
            if code == 0:
                with open(remote_file(root), 'a') as f:
                    f.write(f'{away[0]} {sub}\n')
    if not local:
        return (lambda: None) if not wait else 0
    if len(local) > 1:                      # several local presets: one recorder of all their topics
        topics = 'all' if any(t == 'all' for _, t, _ in local) else [x for _, t, _ in local for x in t]
    else:
        topics = local[0][1]
    tag = local[0][0] if local[0][2] else ''
    record = settings(robot)
    now = datetime.datetime.now()
    name = f'{now:%H%M%S}' + (f'-{label}' if label else '') + (f'-{tag}' if tag else '')
    bags = log.day_dir(root) / 'bags'
    bags.mkdir(parents=True, exist_ok=True)
    out = bags / name
    command = ['ros2', 'bag', 'record', '-s', 'mcap', '-d', str(int(record['split_s'])), '-o', str(out)]
    if record.get('storage_preset') and record['storage_preset'] != 'none':
        command += ['--storage-preset-profile', str(record['storage_preset'])]
    if topics == 'all':
        command.append('--all-topics')
        exclude = (config.load_yaml(robot.path('bags')) or {}).get('exclude')
        if exclude:
            command += ['--exclude-regex', str(exclude)]
    else:
        topics = list(dict.fromkeys(topics))
        events = robot.astro.get('events')
        if events and events not in topics:
            topics.append(events)
        command += topics
    with open(bags / f'{name}.log', 'w') as output:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                   start_new_session=True)
    durable.write_text(pid_file(root), f'{process.pid} {out}')
    # The name was fixed before the recorder started (-o), so the line names the bag; its publisher waits
    # until the recorder has subscribed, so the line is in the bag too.
    line = log.write(root, 'rec', f'start {out.relative_to(log.day_dir(root))} ({preset})',
                     robot.astro.get('events'), echo=False, publisher=True)

    def ready():
        if line[1]:
            line[1].wait()            # the recorder subscribed (or 8 s passed)
        else:                         # no events topic: a second to see it does not exit at once
            try:
                process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        if process.poll() is not None:
            pid_file(root).unlink(missing_ok=True)
            raise config.Error(f'ros2 bag record exited: see {bags / (name + ".log")}')
        print(line[0], flush=True)
    if not wait:
        return ready
    ready()
    return 0


def stop(robot):
    root = robot.data_root()
    if remote_file(root).exists() and os.environ.get('ASTRO_REC_LOCAL') != '1':
        from . import remote
        for line in dict.fromkeys(remote_file(root).read_text().split('\n')):
            if line.strip():
                host = line.split()[0]
                name, spec = remote.place(robot, host)
                code, said = on_host(robot, name, spec, ['stop'])
                print(f'{host}: {"stopped" if code == 0 else "rec stop failed: " + said[-200:]}', flush=True)
        remote_file(root).unlink(missing_ok=True)
    found = running(root)
    if not found:
        print('not recording')
        pid_file(root).unlink(missing_ok=True)
        return 0
    pid, directory = found
    log.write(root, 'rec', f'stop  bags/{Path(directory).name}', robot.astro.get('events'), wait=True)
    os.killpg(pid, signal.SIGINT)
    # the recorder writes its cache and the bag's index after SIGINT: killed sooner, the last file is cut off
    for _ in range(600):
        if not log.pid_alive(pid):
            break
        time.sleep(0.1)
    else:
        os.killpg(pid, signal.SIGTERM)
    pid_file(root).unlink(missing_ok=True)
    if not (Path(directory) / 'metadata.yaml').exists():
        note_issues(directory, 'rec stop', [dict(what='the recorder did not close the bag (no metadata.yaml): the '
                                                     'last file is cut off', fix='read it with a streaming mcap reader')])
    return 0


ISSUES = 'ISSUES.yaml'     # in each bag directory: what was wrong with that recording, for people and agents


def note_issues(directory, source, problems, **facts):
    """Add what was wrong with a bag to its ISSUES.yaml (the convention: `issues:` a list of {what, fix, source,
    at}, plus facts such as the result file and quality score). Never fails the caller."""
    path = Path(directory) / ISSUES
    try:
        data = config.load_yaml(path) if path.exists() else {}
        data = data if isinstance(data, dict) else {}
        data.setdefault('bag', Path(directory).name)
        at = datetime.datetime.now().astimezone().isoformat(timespec='seconds')
        data.setdefault('issues', []).extend(dict(p, source=source, at=at) for p in problems)
        data.update({k: v for k, v in facts.items() if v is not None})
        import yaml
        durable.write_text(path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    except (OSError, ValueError):
        pass


def span(directory):
    """(start, end) epoch seconds from a bag's metadata.yaml, or None while it records."""
    meta = config.load_yaml(Path(directory) / 'metadata.yaml')
    info = (meta or {}).get('rosbag2_bagfile_information') if isinstance(meta, dict) else None
    if not info:
        return None
    start = info['starting_time']['nanoseconds_since_epoch'] / 1e9
    return start, start + info['duration']['nanoseconds'] / 1e9


def ls(robot, day=None):
    """Each bag with the log lines inside it, compared on epoch seconds (the log's clock is its .tz)."""
    root = robot.data_root()
    day = day or datetime.date.today()
    lines = [line for line in map(log.parse_line, log.read(root, day)) if line]
    stamped = [(log.epoch(root, day, stamp), stamp, kind, message) for stamp, kind, message in lines]
    bags = sorted(p for p in (log.day_dir(root, day) / 'bags').glob('*') if p.is_dir())
    if not bags:
        print(f'no bags in {log.day_dir(root, day) / "bags"}')
    for bag in bags:
        found = span(bag)
        if found:
            low, high = found
            head = (f'{datetime.datetime.fromtimestamp(low):%H:%M:%S}-'
                    f'{datetime.datetime.fromtimestamp(high):%H:%M:%S}')
        else:
            starts = [e for e, _, kind, message in stamped if kind == 'rec' and bag.name in message]
            low, high = (starts[-1] if starts else 0.0), time.time()
            head = f'{datetime.datetime.fromtimestamp(low):%H:%M:%S}-(recording)' if starts else '(recording)'
        print(f'{head}  {bag.relative_to(root)}')
        for when, stamp, kind, message in stamped:
            if low - 1 <= when <= high + 1:
                print(f'    {stamp}  {kind:<{log.WIDTH}} {message}')
    return 0
