"""`astro rec sync [--once] [--every S] [--date DATE] [--from HOST] [--bwlimit KBPS]`: keep this computer's
data folder up to date with the robot's, while it records.

Runs here (the operator laptop), never on the robot: every EVERY s it lists each robot computer's
DATE/bags, DATE/images and DATE/results and copies, with rsync over the same ssh as `astro on`, every file
that is new or changed and has been quiet for SETTLE_S s - a bag's closed splits (astro rec records in
short splits), finished images - so the file being written is left until it closes. Nothing on the robot
is changed or deleted. Unreachable computers are retried on the next round, so it can run all day across
link drops; a copy cut off resumes (--partial).

Each round writes DATA/.sync.json (per host: files and bytes waiting, copied, last error) for astro status.
"""
import datetime
import json
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import config, durable, fetch, remote

SETTLE_S = 20          # a file unchanged this long is closed (rec splits every minute)
EVERY_S = 15
PARTS = ('bags', 'images', 'results')
STATE = '.sync.json'


def days():
    """The day folders a round looks in: today and yesterday here, and today in UTC, so files written just
    before midnight (or by a robot whose clock is in UTC) are still copied after the date changes."""
    today = datetime.date.today()
    utc = datetime.datetime.now(datetime.timezone.utc).date()
    return sorted({(today - datetime.timedelta(days=1)).isoformat(), today.isoformat(), utc.isoformat()})


def list_script(root, date):
    dates = date if isinstance(date, (list, tuple)) else [date]
    parts = ' '.join(shlex.quote(f'{d}/{p}') for d in dates for p in PARTS)
    return (f'cd {shlex.quote(root)} 2>/dev/null || exit 0; '
            f'find {parts} -type f -printf "%p\\t%s\\t%T@\\n" 2>/dev/null; echo "astro-now $(date +%s)"')


def hosts(robot, only=None):
    """[(name, spec)] of the robot's ssh computers but this one (and not the operator laptops)."""
    me = config.this_host()
    out = []
    for name, spec in robot.hosts().items():
        if not spec['ssh'] or not spec['address'] or name == me:
            continue
        if only and name not in only:
            continue
        if not only and set(spec['roles']) & {'operator', 'gateway'}:
            continue
        out.append((name, spec))
    return out


def parse_listing(text):
    """({rel: (size, mtime)}, host now or None) from list_script's output."""
    files, now = {}, None
    for line in text.splitlines():
        if line.startswith('astro-now '):
            now = float(line.split()[1])
            continue
        rel, _, rest = line.partition('\t')
        size, _, mtime = rest.partition('\t')
        try:
            files[rel] = (int(size), float(mtime))
        except ValueError:
            pass
    return files, now


def remote_files(robot, host, spec, root, date):
    """{rel under root: (size, mtime)}, now (host clock); raises RuntimeError when the host can't be listed."""
    done = subprocess.run(remote.host_shell(robot, host, spec, list_script(root, date)), capture_output=True,
                          text=True, timeout=30, stdin=subprocess.DEVNULL)
    files, now = parse_listing(done.stdout)
    if now is None:
        raise RuntimeError((done.stderr.strip().splitlines() or [f'ssh exited {done.returncode}'])[-1])
    return files, now


def due(files, now, local_root):
    """The files to copy: quiet for SETTLE_S and not here at the same size."""
    out, waiting = [], 0
    for rel, (size, mtime) in sorted(files.items()):
        here = Path(local_root, rel)
        if here.exists() and here.stat().st_size == size:
            continue
        if now - mtime < SETTLE_S:
            waiting += size
            continue
        out.append((rel, size))
    return out, waiting


def pull(robot, host, spec, root, rels, local_root, bwlimit=0):
    shell, target = fetch.ssh_e(robot, host, spec)
    with tempfile.NamedTemporaryFile('w', delete=False, suffix='.list') as listing:
        listing.write('\n'.join(rels) + '\n')
    argv = ['rsync', '-a', '--partial', '--files-from', listing.name, '-e', shell]
    if bwlimit:
        argv.append(f'--bwlimit={bwlimit}')
    argv += [f'{target}:{root.rstrip("/")}/', f'{str(local_root).rstrip("/")}/']
    try:
        return subprocess.call(argv, stdin=subprocess.DEVNULL)
    finally:
        Path(listing.name).unlink(missing_ok=True)


def size_text(n):
    return fetch.size_text(n)


def round_once(robot, targets, roots, date, local_root, bwlimit, state, say=print):
    for host, spec in targets:
        entry = state.setdefault(host, {'copied_bytes': 0, 'copied_files': 0})
        try:
            if host not in roots:
                found = fetch.scan_host(robot, host, spec)
                if found['error'] or not found['root']:
                    raise RuntimeError(found['error'] or 'no data root')
                roots[host] = found['root']
            files, now = remote_files(robot, host, spec, roots[host], date)
            todo, waiting = due(files, now, local_root)
            entry.update(waiting_bytes=waiting, error='', seen=time.time(),
                         pending_bytes=sum(s for _, s in todo), pending_files=len(todo))
            if todo:
                t0 = time.monotonic()
                code = pull(robot, host, spec, roots[host], [r for r, _ in todo], local_root, bwlimit)
                if code:
                    raise RuntimeError(f'rsync exited {code}; next round resumes')
                got = sum(s for _, s in todo)
                entry['copied_bytes'] += got
                entry['copied_files'] += len(todo)
                entry.update(pending_bytes=0, pending_files=0, last_copy=time.time())
                rate = got / max(time.monotonic() - t0, 0.1)
                say(f'{time.strftime("%H:%M:%S")} {host}: {len(todo)} files {size_text(got)} '
                    f'({size_text(rate)}/s); {size_text(waiting)} still being written')
        except (RuntimeError, subprocess.SubprocessError, OSError) as error:
            entry['error'] = str(error)[:200]
            roots.pop(host, None)
            say(f'{time.strftime("%H:%M:%S")} {host}: {entry["error"]}')
    durable.write_text(local_root / STATE, json.dumps({'time': time.time(), 'date': date, 'hosts': state}))


def summary(local_root):
    """One status line from DATA/.sync.json, or None when no sync ran in the last minute."""
    try:
        data = json.loads((Path(local_root) / STATE).read_text())
    except (OSError, ValueError):
        return None
    age = time.time() - data.get('time', 0)
    if age > 60:
        return f'off (last round {age / 60:.0f} min ago)'
    parts = []
    for host, e in data.get('hosts', {}).items():
        bit = f'{host} {size_text(e.get("copied_bytes", 0))} copied'
        if e.get('pending_bytes') or e.get('waiting_bytes'):
            bit += f', {size_text(e.get("pending_bytes", 0) + e.get("waiting_bytes", 0))} behind'
        if e.get('error'):
            bit += f' ({e["error"][:60]})'
        parts.append(bit)
    return '; '.join(parts) or 'no hosts'


def parser():
    import argparse
    p = argparse.ArgumentParser(prog='astro rec sync', add_help=False)
    p.add_argument('--once', action='store_true')
    p.add_argument('--every', type=float, default=EVERY_S)
    p.add_argument('--date', default=None)
    p.add_argument('--from', dest='only', action='append')
    p.add_argument('--bwlimit', type=int, default=0)
    return p


def main(robot, argv, say=print):
    args = parser().parse_args(argv)
    targets = hosts(robot, args.only)
    if not targets:
        raise config.Error('no robot computers to sync from (registry hosts with ssh, not operator/gateway)')
    local_root = robot.data_root()
    local_root.mkdir(parents=True, exist_ok=True)
    roots, state = {}, {}
    say(f'syncing {", ".join(h for h, _ in targets)} -> {local_root} every {args.every:g} s '
        f'(files quiet {SETTLE_S} s; Ctrl-C stops, nothing on the robot changes)')
    while True:
        date = [args.date] if args.date else days()
        round_once(robot, targets, roots, date, local_root, args.bwlimit, state, say)
        if args.once:
            failed = [h for h, e in state.items() if e.get('error')]
            return 1 if failed else 0
        sys.stdout.flush()
        time.sleep(args.every)
