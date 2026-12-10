"""`astro update`: this computer's checkouts fast-forwarded to their remote, what changed rebuilt, then the
robot profile's own updaters run. `astro hot` is what puts code on the robot's computers; this is for here.

The checkouts are astro_dock (the workspace), the profile set when it is a git checkout, and every git
repository under src/ that is not a submodule of the workspace (those move with astro_dock's own commits).
All fetch in parallel. A repository on its default branch (the profile's sources.NAME.branch for a src/ repo,
else its remote's HEAD) with no local changes to tracked files is fast-forwarded (git merge --ff-only);
anything else is skipped with the reason and left as it is: astro never stashes, resets, merges or rebases.
The profile set hw.sh profile sync keeps (ASTRO_PROFILES_URL) goes where ASTRO_PROFILES_REF puts it
(devices/profile.py follow, the rule hw.sh uses): followed, the remote's default branch or the REF branch moves
forward the same way (a detached checkout as profile sync moves it); pinned to a commit or tag, it stays.

The packages (package.xml) whose files changed are rebuilt with the workspace's one build, hw.sh build
(colcon here when it is on PATH, else in this checkout's dev container), with their dependents
(colcon --packages-above). Last, each command of the robot profile's astro.update (e.g. [TOOL update]) runs;
one whose program is not installed here is noted and passed over.
"""
import concurrent.futures
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from . import config, remote, style

FETCH_TIMEOUT = 120                       # seconds one git fetch may take
IGNORES = ('COLCON_IGNORE', 'AMENT_IGNORE', 'CATKIN_IGNORE')
SKIPPED = 'skipped'


def git(path, *args, timeout=None):
    """(exit code, stdout stripped) of git ARGS in PATH; never prompts for credentials."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0')
    try:
        run = subprocess.run(['git', '-C', str(path), *args], capture_output=True, text=True, env=env,
                             timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 124, f'timed out after {timeout} s'
    return run.returncode, (run.stdout.strip() if run.returncode == 0 else (run.stderr.strip() or run.stdout.strip()))


def is_top(path):
    """True when PATH is the top of its own git work tree."""
    code, top = git(path, 'rev-parse', '--show-toplevel')
    return code == 0 and Path(top).resolve() == Path(path).resolve()


def repos(ws, robot=None, source=None):
    """[{name, path, branch, ref}] of this computer's checkouts in WS (module doc). BRANCH: the default branch
    the profile names (else None: the remote's HEAD); REF: for the profile set hw.sh profile sync checks out,
    its ASTRO_PROFILES_REF ('' when unset: the remote's default branch), else None."""
    ws = Path(ws)
    source = config.profile.source() if source is None else source
    out = [{'name': ws.name, 'path': ws, 'branch': None, 'ref': None}]
    root = config.profiles_root()
    if root is not None and Path(root).resolve() != ws.resolve() and is_top(root):
        root = Path(root)
        synced = source.get('ASTRO_PROFILES_URL') and not os.environ.get('ASTRO_PROFILES',
                                                                         source.get('ASTRO_PROFILES'))
        name = str(root.relative_to(ws)) if root.resolve().is_relative_to(ws.resolve()) else str(root)
        out.append({'name': name, 'path': root, 'branch': None,
                    'ref': (source.get('ASTRO_PROFILES_REF') or '') if synced else None})
    code, listed = git(ws, 'config', '-f', str(ws / '.gitmodules'), '--get-regexp', r'\.path$')
    submodules = {line.split(None, 1)[1] for line in listed.splitlines()} if code == 0 else set()
    sources = (robot.hosts_kind.get('sources') if robot is not None else None) or {}
    for path in sorted((ws / 'src').glob('*/.git')):
        repo = path.parent
        if f'src/{repo.name}' in submodules or not is_top(repo):
            continue
        spec = sources.get(repo.name)
        out.append({'name': f'src/{repo.name}', 'path': repo, 'ref': None,
                    'branch': spec.get('branch') if isinstance(spec, dict) else None})
    return out


def missing_submodules(ws):
    """The workspace's submodule paths never checked out (git submodule status marks them -)."""
    code, listed = git(ws, 'submodule', 'status')
    return [line.split()[1] for line in listed.splitlines() if line.startswith('-')] if code == 0 else []


def package_names(path):
    """The ROS package names under PATH (each package.xml's <name>)."""
    out = []
    for xml in sorted(Path(path).rglob('package.xml')):
        m = re.search(r'<name>\s*([^<\s]+)\s*</name>', xml.read_text(errors='replace'))
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def short(sha):
    return sha[:7]


def commits(n, what='commit'):
    return f'{n} {what}{"s" * (n != 1)}'


def step(repo, dry_run=False):
    """REPO fetched and, when it is safe, fast-forwarded (DRY_RUN: only fetched). Returns REPO with state
    (updated | current | pinned | skipped), text (the summary) and old/new commits when it moves."""
    path, out, note = repo['path'], dict(repo, old=None, new=None), ['']

    def done(state, text):
        out.update(state=state, text=(f'skipped: {text}' if state == SKIPPED else text) + note[0])
        return out

    def last(error, code):
        return (error.splitlines() or [f'exit {code}'])[-1]
    code, branch = git(path, 'symbolic-ref', '-q', '--short', 'HEAD')
    branch = None if code else branch
    _, head = git(path, 'rev-parse', 'HEAD')
    if repo['ref'] is not None:           # the profile set as hw.sh profile sync keeps it (profile.py follow)
        code, error = git(path, 'fetch', '--quiet', '--tags', 'origin', timeout=FETCH_TIMEOUT)
        if code:
            return done(SKIPPED, f'fetch failed: {last(error, code)}')
        if not repo['ref']:               # the remote's default branch as it is now
            git(path, 'remote', 'set-head', 'origin', '--auto', timeout=FETCH_TIMEOUT)
        how = config.profile.follow(path, repo['ref'])
        note[0] = f' ({how["stale"]})' if how['stale'] else ''
        if how['pin']:
            pin = short(repo['ref']) if re.fullmatch('[0-9a-f]{40}', repo['ref']) else repo['ref']
            if how['pin'] == head:
                return done('pinned', f'pinned to {pin} by ASTRO_PROFILES_REF (astro profile sync URL follows the '
                                      'latest)')
            return done(SKIPPED, f'at {branch or short(head)}, not its pin {pin}: astro profile sync checks it out')
        if not how['target']:
            return done(SKIPPED, f'origin has no {repo["ref"] or "default branch (origin/HEAD)"}: astro profile sync')
        target = f'refs/remotes/origin/{how["branch"]}'
        if branch and branch != how['branch']:
            return done(SKIPPED, f'on {branch}, not {how["branch"]} it follows')
    else:
        if not branch:
            return done(SKIPPED, 'not on a branch (detached HEAD)')
        code, target = git(path, 'rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{upstream}')
        if code:
            return done(SKIPPED, f'no upstream for {branch} (git branch -u REMOTE/{branch})')
        remote_name = target.split('/', 1)[0]
        code, error = git(path, 'fetch', '--quiet', remote_name, timeout=FETCH_TIMEOUT)
        if code:
            return done(SKIPPED, f'fetch failed: {last(error, code)}')
        want = repo['branch']
        if not want:
            code, default = git(path, 'symbolic-ref', '-q', '--short', f'refs/remotes/{remote_name}/HEAD')
            want = default.split('/', 1)[1] if code == 0 and '/' in default else branch
        if branch != want:
            return done(SKIPPED, f'on {branch}, not its default branch {want}')
    _, counts = git(path, 'rev-list', '--left-right', '--count', f'HEAD...{target}')
    ahead, behind = (int(n) for n in counts.split())
    if behind and ahead:
        return done(SKIPPED, f'diverged ({commits(ahead, "local commit")}, {behind} new; merge or rebase it yourself)')
    if not behind:
        return done('current', 'up to date' + (f' ({commits(ahead, "local commit")} not pushed)' if ahead else ''))
    _, dirty = git(path, 'status', '--porcelain', '--untracked-files=no')
    if dirty:
        return done(SKIPPED, f'local changes, {commits(behind, "new commit")} waiting (commit or discard them, then update)')
    _, new = git(path, 'rev-parse', target)
    out.update(old=head, new=new)
    moved = f'{short(head)}..{short(new)} ({commits(behind)})'
    if dry_run:
        return done('updated', f'would update {moved}')
    # on a branch a fast-forward; detached (hw.sh profile sync's checkout) the same move as profile sync makes
    move = ['merge', '--ff-only', '--quiet', target] if branch else ['checkout', '-q', '--detach', new]
    code, error = git(path, *move)
    if code:
        out.update(old=None, new=None)
        return done(SKIPPED, f'fast-forward failed: {last(error, code)}')
    return done('updated', f'updated {moved}')


def packages(path, old, new):
    """The names of the packages (package.xml, not under a COLCON_IGNORE) at commit NEW whose files changed
    from OLD, in order."""
    _, tree = git(path, 'ls-tree', '-r', '--name-only', new)
    files = tree.splitlines()
    homes = {os.path.dirname(f): f for f in files if os.path.basename(f) == 'package.xml'}
    ignored = {os.path.dirname(f) for f in files if os.path.basename(f) in IGNORES}
    found = []
    _, changed = git(path, 'diff', '--name-only', old, new)
    for name in changed.splitlines():
        parts = Path(name).parent.parts
        dirs = ['/'.join(parts[:i]) for i in range(len(parts), -1, -1)]      # nearest first, '' the top
        if any(d in ignored for d in dirs):
            continue
        home = next((homes[d] for d in dirs if d in homes), None)
        if home:
            _, xml = git(path, 'show', f'{new}:{home}')
            match = re.search(r'<name>\s*([^<\s]+)', xml)
            if match and match.group(1) not in found:
                found.append(match.group(1))
    return found


def build(ws, names, dry_run=False):
    """Exit code of hw.sh build for NAMES and their dependents: colcon here when on PATH, else in this
    checkout's dev container (a stopped one is started)."""
    args = ['--', '--packages-above', *names]
    if shutil.which('colcon'):
        where, target = 'here', ['--ws', str(ws)]
    else:
        container = config.dev_container(ws, stopped=dry_run)
        if not dry_run and not container:
            container, code = remote.wake(ws, who='astro update')
            if code:
                return code
        if not container:
            print('build: this computer has no dev container to build in; create one with astro start, then '
                  f'astro build ({" ".join(names)})', file=sys.stderr)
            return 1
        where, target = f'in {container}', ['--container', container]
    print(f'build {where}: colcon build --packages-above {" ".join(names)}', flush=True)
    if dry_run:
        return 0
    return subprocess.call([str(ws / 'hw.sh'), 'build', *target, *args])


def tool(line, dry_run=False):
    """(state, text) of one astro.update command: run (DRY_RUN: not), or not installed here."""
    words = remote.backend_words(line)      # a checkout's launcher, else the same program on PATH (a release)
    program = words[0] if words else ''
    if not program or not (shutil.which(program) or os.access(program, os.X_OK)):
        return 'absent', f'not installed here ({program or "empty"}): nothing to update'
    if dry_run:
        return 'current', 'would run'
    print(f'{line}:', flush=True)
    code = subprocess.call(words)
    return ('updated', 'ok') if code == 0 else (SKIPPED, f'failed (exit {code})')


def main(robot, dry_run=False, no_build=False, ws=None):
    ws = Path(ws or config.WS)
    on = style.colour()
    found = repos(ws, robot)
    print(f'astro update{" (dry run: fetch only, nothing changed)" if dry_run else ""}: '
          f'fetching {len(found)} repositories', flush=True)
    with concurrent.futures.ThreadPoolExecutor(min(8, len(found))) as pool:
        done = list(pool.map(lambda r: step(r, dry_run), found))
    width = max(len(r['name']) for r in done)
    for r in done:
        text = style.paint('dim', r['text'], on) if r['state'] in ('current', 'pinned') else r['text']
        print(f'  {r["name"]:<{width}}  {text}')
    failed = any(r['state'] == SKIPPED for r in done)
    names = []
    for path in [] if dry_run else missing_submodules(ws):   # a clone without --recurse-submodules: empty dirs
        code, error = git(ws, 'submodule', 'update', '--init', '--', path, timeout=FETCH_TIMEOUT)
        print(f'  {path:<{width}}  {"checked out (it was never cloned)" if code == 0 else "skipped: " + error}')
        failed = failed or code != 0
        names += [n for n in package_names(ws / path) if n not in names] if code == 0 else []
    for r in done:
        if r['new']:
            names += [n for n in packages(r['path'], r['old'], r['new']) if n not in names]
    if no_build:
        print(f'build: skipped (--no-build){": " + " ".join(names) + " changed" if names else ""}')
    elif names:
        failed = build(ws, names, dry_run) != 0 or failed
    else:
        print(style.paint('dim', 'build: nothing to rebuild', on))
    lines = [str(line) for line in (robot.astro.get('update') or [] if robot is not None else [])]
    results = [(line, *tool(line, dry_run)) for line in lines]
    if results:
        width = max(len(line) for line in lines)
        for line, state, text in results:
            print(f'  {line:<{width}}  {style.paint("dim", text, on) if state != SKIPPED else text}')
    failed = failed or any(state == SKIPPED for _, state, _ in results)
    return 1 if failed else 0
