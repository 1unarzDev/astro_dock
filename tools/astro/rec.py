"""`astro rec start [preset] [label] | stop | ls`: ros2 bag record (mcap, 300 s splits) into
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


def presets(vessel):
    data = config.load_yaml(vessel.path('bags')) or {}
    data = data.get('presets', data) if isinstance(data, dict) else {}
    if not isinstance(data, dict) or not data:
        raise config.Error(f'{vessel.path("bags")}: expected presets, NAME: [topics] or NAME: all')
    return data


def pid_file(root):
    return log.day_dir(root) / '.rec.pid'


def running(root):
    path = pid_file(root)
    if not path.exists():
        return None
    pid, _, directory = path.read_text().partition(' ')
    return (int(pid), directory.strip()) if log.pid_alive(pid) else None


def start(vessel, words, wait=True):
    """Record a bag. WAIT: return once the recorder runs and has subscribed (its start line is in the bag).
    Otherwise return at once a function that waits for that (and raises config.Error when the recorder
    exited), for a caller with other work meanwhile (astro test: its node and gates)."""
    root = vessel.data_root()
    if running(root):
        raise config.Error(f'already recording {running(root)[1]} (astro rec stop)')
    table = presets(vessel)
    preset = words[0] if words and words[0] in table else next(iter(table))
    label = '-'.join(words[1:] if words and words[0] in table else words)
    topics = table[preset]
    now = datetime.datetime.now()
    name = f'{now:%H%M%S}' + (f'-{label}' if label else '')
    bags = log.day_dir(root) / 'bags'
    bags.mkdir(parents=True, exist_ok=True)
    out = bags / name
    command = ['ros2', 'bag', 'record', '-s', 'mcap', '-d', '300', '-o', str(out)]
    if topics == 'all':
        command.append('--all-topics')
        exclude = (config.load_yaml(vessel.path('bags')) or {}).get('exclude')
        if exclude:
            command += ['--exclude-regex', str(exclude)]
    else:
        topics = list(topics)
        events = vessel.astro.get('events')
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
                     vessel.astro.get('events'), echo=False, publisher=True)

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


def stop(vessel):
    root = vessel.data_root()
    found = running(root)
    if not found:
        print('not recording')
        pid_file(root).unlink(missing_ok=True)
        return 0
    pid, directory = found
    log.write(root, 'rec', f'stop  bags/{Path(directory).name}', vessel.astro.get('events'), wait=True)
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


def ls(vessel, day=None):
    """Each bag with the log lines inside it, compared on epoch seconds (the log's clock is its .tz)."""
    root = vessel.data_root()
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
