"""python3 -m astro.crane_stacks DIR...: put team stack dirs on crane's stack path (`stacks:` in
~/.config/crane/crane.yaml, or CRANE_CONFIG), so `crane sim up` runs a team's software on its own. A dir already
there stays, the file's other lines and comments stay, and a stack path that is not one line is left for a person
(with the line to add). Paths under $HOME are written as ~/...
"""
import os
from pathlib import Path
import sys

import yaml

HEADER = '# crane on this machine (crane sim show explains each value).\n'


def config_path(env=None):
    env = os.environ if env is None else env
    home = Path(env.get('HOME') or Path.home())
    return Path(env.get('CRANE_CONFIG') or home / '.config' / 'crane' / 'crane.yaml')


def short(path, home):
    path, home = str(Path(path).expanduser()), str(home)
    return '~' + path[len(home):] if path == home or path.startswith(home.rstrip('/') + '/') else path


def merge(text, dirs, home):
    """(new text, added dirs) with DIRS on the stack path; None as text when the file's stacks: is not one line."""
    doc = yaml.safe_load(text or '') or {}
    if not isinstance(doc, dict):
        raise ValueError('crane.yaml is not a mapping')
    have = doc.get('stacks') or []
    have = [have] if isinstance(have, str) else list(have)
    known = {os.path.realpath(os.path.expanduser(str(p))) for p in have}
    added = [short(d, home) for d in dirs if os.path.realpath(os.path.expanduser(str(d))) not in known]
    if not added:
        return text, []
    line = 'stacks: [' + ', '.join([*map(str, have), *added]) + ']   # team stack files (crane sim up --stack NAME)\n'
    lines = (text or '').splitlines(keepends=True)
    at = [i for i, l in enumerate(lines) if l.startswith('stacks:')]
    if at:
        i = at[0]
        if i + 1 < len(lines) and lines[i + 1][:1] in (' ', '\t', '-') and lines[i + 1].strip():
            return None, added                    # a block list: a person edits it
        lines[i] = line
        return ''.join(lines), added
    body = ''.join(lines) if lines else HEADER
    return body + ('' if body.endswith('\n') else '\n') + line, added


def main(argv=None):
    dirs = sys.argv[1:] if argv is None else argv
    if not dirs:
        print('usage: python3 -m astro.crane_stacks DIR...', file=sys.stderr)
        return 2
    path = config_path()
    home = Path(os.environ.get('HOME') or Path.home())
    try:
        text = path.read_text()
    except FileNotFoundError:
        text = ''
    new, added = merge(text, dirs, home)
    if not added:
        print(f'crane stacks: already on the stack path in {path}')
        return 0
    if new is None:
        print(f'crane stacks: {path} has a multi-line stacks: list; add {", ".join(added)} to it')
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new)
    print(f'crane stacks: {", ".join(added)} added to {path}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
