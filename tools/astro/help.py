#!/usr/bin/env python3
"""Browse, fill in and run the commands that workspace packages describe in help.yaml (`astro help`).

    astro help                 interactive browser (a terminal is required)
    astro help --list          plain text, one screen: one line per command (no flags), grouped by the
                               robot's day plan (plan.py; by package without one), ▲ marking what moves it
    astro help WORD...         the page of the command named WORD... (or of those under it); else of the
                               commands whose package, name or summary has every WORD as a whole word (exit 1
                               when none does): purpose, whether it moves the robot, examples, common options
    astro help WORD... --more  (-v) everything: every option, the command line, where it runs, its stacks
    astro help --all           also the setup-level commands (host setup, overlays, images)
    astro help --json          every command as data (short, stage and each param's more included)

Plain text wraps to the terminal's width (COLUMNS first; 80 when not a terminal, at least 40).

help.yaml schema (unknown keys are ignored):

    package: NAME               # the group shown; the first file found per package wins
    summary: one line
    place: host                 # optional: every command's place unless it names its own (below)
    commands:
      - name: boat_trial check  # display name
        run: ros2 run pkg boat_trial check   # command prefix (default: name)
        summary: one plain sentence: what it does for you and when to use it (no config keys, topics or paths)
        short: start the robot's software   # optional, at most about 50 characters: the overview's line and the
                                # page title (default: the summary's first clause)
        level: core             # core (default) | setup: setup commands show only with --all
        control: true           # optional: it moves the robot or drives an actuator; its summary is shown
                                # after a [control] tag everywhere, so it is never mistaken for a look
        stop: how to stop it    # optional, with control: one plain line (shown in its details)
        host: ROLE|HOST         # optional: where it runs; `astro NAME` from elsewhere forwards it there
                                # (astro on HOST RUN ..., printing "(on HOST)"); --here runs it here
        place: host|home        # optional: where `astro NAME` runs on a computer without ROS. Unset: in
                                # this computer's dev container (astro re-runs itself there, starting a
                                # stopped one): for what needs ROS or the built workspace; host: right on
                                # this computer (it needs no ROS: it ssh's with this computer's ssh setup,
                                # or manages the computer or its containers); home: on the profile's astro.home
                                # when it names one, else in the dev container. A command with host: is
                                # forwarded there from anywhere. Inside a container or with ROS, all run here.
        ros: optional; the plain ROS 2 an astro verb composes (shown beside it)
        needs: [nav, drive+controller]   # optional: stacks (profile astro.stacks) astro starts first when
                                # down, their needs too; NAME+OPTION starts it with that `with` option
        conflicts: [drive]      # optional: stacks astro stops first when up; {drive: why} says why
        interactive: true       # optional: reads raw keys or redraws full screen; astro runs it straight in
                                # the terminal (no output log), so keyboards and screens work
                                # (--here or ASTRO_NO_AUTOSTART=1 skips both)
        notes: optional, at most two short plain sentences: what you see when it works, the common mistake
                                # and its fix, what to run next
        details: optional; the technical part (config keys, topics, files, exit codes), shown only when the
                                # entry is opened in the browser and at the end of `astro NAME --help`
        params:
          - name: --window      # "-x": option ("--x value", a bare switch when type bool;
                                # a switch defaulting to true turns off as --no-x);
                                # with "ros2 launch": "x:=value"; otherwise positional
            type: str           # str | int | float | bool | path | list (space-separated)
            default: 5.0
            choices: [a, b]
            choices_from: 'CMD' # shell command, run where the command runs: one choice per line, optionally
                                # VALUE<TAB>about; a missing required one (or one with choices) is picked
                                # from that list on a terminal, typing filters it (with default: auto, its
                                # first line is what auto finds). {other} is another param's value,
                                # shell-quoted ('' unset); such a param is asked after the ones it names,
                                # and the command line keeps the declared order
            list: true          # optional: the details page lists choices_from's choices and their about
                                # (for a short list that explains the command, such as a launch's parts)
            description: one line   # what the value means in real terms; core entries: at least 8 words
            more: false         # optional: true shows it only with --more; default: true for --json --here
                                # --seed --loopback --date --vehicle --robot --list (MORE_FLAGS), never when required
                                # and, unless a bool or choice, e.g. VALUE
            free: why it is typed   # a str with no choices: why it cannot be picked (issue text, a label);
                                # with choices_from: pick one, or type a new value (a new name)
            required: false     # positional params default to required
            form: option        # positional | option | switch | launch, overrides the inference
        examples: [full command lines]

Rules: a noun with sub-actions is one entry per action (`rec start`, `rec stop`), never a command/verb param.
A param the program can detect is optional and defaults to auto.

Every command also runs as `astro NAME [args]` (its run line plus the args); the details show both.

Discovery order: astro_dock's own .devcontainer/astro-help.yaml (astro's verbs first), then the workspace
sources ($ROS_WS/src/*/help.yaml and src/*/*/help.yaml), then the EXTRA files (astro sets them from the
robot profile's astro.help), then share/*/help.yaml under each
AMENT_PREFIX_PATH entry. A confirmed command runs in bash, or, when ASTRO_HELP_OUT names a
file, is written there for the calling shell to run (so it keeps the shell's functions).
"""
import curses
import importlib.util
import locale
import os
import re
import shlex
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent                  # tools/astro
OWN = HERE.parents[1] / '.devcontainer' / 'astro-help.yaml'  # astro_dock's own entries, read first
FORMS = ('positional', 'option', 'switch', 'launch')
LEVELS = ('core', 'setup')
PLACES = ('', 'host', 'home')
TRUE = ('true', 'on', 'yes', '1')
EXTRA = []                 # more help.yaml paths, set by the caller (astro: the profile's astro.help)
PLACED = {}                # {one of those paths: its commands' place unless they name one} (astro.help place)
CHOICES_RUN = None         # callable(command, line) -> (argv, env) its choices_from LINE runs with, set by
                           # the caller (astro: where and as the command itself runs); None: bash here
MOVED = False              # set by astro on a computer without ROS: the browser runs what it
                           # picks as `astro NAME ...`, so astro places it (help.yaml place:)


# ---- data -------------------------------------------------------------------------------

def workspace():
    """$ROS_WS, else the workspace holding tools/astro."""
    return os.environ.get('ROS_WS') or str(HERE.parents[1])


def load_style():
    """astro's shared look: style.py beside this file (loaded by path: help.py also runs on its own)."""
    spec = importlib.util.spec_from_file_location('astro_style', HERE / 'style.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


style = load_style()


def candidates(ws=None, prefixes=None):
    """Yield help.yaml paths in priority order."""
    yield OWN
    src = Path(ws or workspace()) / 'src'
    for pattern in ('*/help.yaml', '*/*/help.yaml'):
        yield from sorted(src.glob(pattern))
    for extra in EXTRA:                   # absent ones are skipped (an optional checkout)
        if Path(extra).is_file():
            yield Path(extra)
    if prefixes is None:
        prefixes = os.environ.get('AMENT_PREFIX_PATH', '').split(os.pathsep)
    for prefix in filter(None, prefixes):
        yield from sorted(Path(prefix, 'share').glob('*/help.yaml'))


CONTROL_TAG = '[control] '


def parse(path, default=''):
    """Return one package dict from a help.yaml, normalised (DEFAULT: its commands' place when neither they nor
    the file name one); raise ValueError when malformed."""
    data = yaml.safe_load(Path(path).read_text())
    if not isinstance(data, dict) or not isinstance(data.get('package'), str):
        raise ValueError('needs a "package" name')
    commands = []
    for command in data.get('commands') or []:
        if not isinstance(command, dict) or not command.get('name'):
            raise ValueError('every command needs a "name"')
        params = []
        for param in command.get('params') or []:
            if not isinstance(param, dict) or not param.get('name'):
                raise ValueError(f'{command["name"]}: every param needs a "name"')
            param = dict(param, type=str(param.get('type', 'str')))
            param['name'] = str(param['name'])
            param['form'] = param.get('form') or infer_form(command, param)
            param['more'] = is_more(param)
            if param['form'] not in FORMS:
                raise ValueError(f'{command["name"]}: unknown form {param["form"]}')
            params.append(param)
        level = str(command.get('level') or 'core')
        if level not in LEVELS:
            raise ValueError(f'{command["name"]}: level {level} (core or setup)')
        place = str(command.get('place') or data.get('place') or default or '')
        if place not in PLACES:
            raise ValueError(f'{command["name"]}: place {place} (host or home)')
        commands.append(dict(command, name=str(command['name']), run=str(command.get('run') or command['name']),
                             level=level, host=str(command.get('host') or ''), place=place,
                             short=str(command.get('short') or ''),
                             summary=(CONTROL_TAG if command.get('control') else '') + str(command.get('summary', '')),
                             control=bool(command.get('control')), stop=str(command.get('stop') or ''),
                             notes=str(command.get('notes') or ''),
                             details=str(command.get('details') or ''),
                             ros=str(command.get('ros') or ''),
                             needs=[str(n) for n in command.get('needs') or []],
                             interactive=bool(command.get('interactive')),
                             conflicts=[c if isinstance(c, dict) else str(c) for c in command.get('conflicts') or []],
                             params=params, examples=[str(e) for e in command.get('examples') or []]))
    return {'package': data['package'], 'summary': str(data.get('summary', '')),
            'commands': commands, 'path': str(path)}


def discover(paths=None):
    """Return (packages, errors); the first file per package name wins."""
    packages, errors, seen = [], [], set()
    for path in candidates() if paths is None else paths:
        try:
            package = parse(path, PLACED.get(str(path), ''))
        except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError) as error:
            errors.append(f'help: {path}: {(str(error) or type(error).__name__).splitlines()[0]}')
            continue
        if package['package'] not in seen:
            seen.add(package['package'])
            packages.append(package)
    return packages, errors


def infer_form(command, param):
    name = param['name']
    if name.startswith('-'):
        return 'switch' if param.get('type') == 'bool' else 'option'
    if str(command.get('run') or command.get('name')).split()[:2] == ['ros2', 'launch']:
        return 'launch'
    return 'positional'


def is_required(param):
    return param.get('required', param['form'] == 'positional' and 'default' not in param)


def shown(value, param=None):
    """A value as typed on a command line; bools (and bool-typed strings) as true/false."""
    if isinstance(value, bool) or (param and param['type'] == 'bool' and value is not None):
        return 'true' if str(value).lower() in TRUE else 'false'
    return '' if value is None else str(value)


def build(command, values):
    """Return the command line for the values set; defaults and empty values are omitted."""
    words = [command['run']]
    for param in command['params']:
        name, value = param['name'], values.get(param['name'])
        if value is None or shown(value, param) in ('', shown(param.get('default'), param)):
            if is_required(param):
                hole = f'<{name.lstrip("-")}>'
                words.append({'option': f'{name} {hole}', 'launch': f'{name}:={hole}'}.get(param['form'], hole))
            continue
        if param['form'] == 'switch':
            # Differs from the default: on adds the switch, off (default on) adds --no-NAME.
            words.append(name if shown(value).lower() in TRUE else f'--no-{name.lstrip("-")}')
            continue
        try:
            quoted = (' '.join(map(shlex.quote, shlex.split(str(value)))) if param['type'] == 'list'
                      else shlex.quote(shown(value, param)))
        except ValueError:
            raise ValueError(f'{name}: unbalanced quote') from None
        if param['form'] == 'option':
            words.append(f'{name} {quoted}')
        elif param['form'] == 'launch':
            words.append(f'{name}:={quoted}')
        else:
            words.append(quoted)
    return ' '.join(words)


def missing(command, values):
    return [p['name'] for p in command['params']
            if is_required(p) and shown(values.get(p['name']), p) in ('', shown(p.get('default'), p))]


def wrap(s, width, first='', rest=None):
    """S wrapped to WIDTH columns, FIRST before the first line and REST (default: as many spaces) before the
    others; a word longer than a line is broken, so no line is ever wider."""
    rest = ' ' * len(first) if rest is None else rest
    width = max(width, len(first) + 10, len(rest) + 10)
    return textwrap.wrap(str(s), width, initial_indent=first, subsequent_indent=rest, break_on_hyphens=False)


def words(text):
    return re.findall(r'\w+', str(text).lower())


def matches(package, command, query, prefix=False):
    """True when every word of QUERY is a word of the package name, the command name or its summary (PREFIX:
    starts one, for the browser's filter as it is typed)."""
    have = set(words(f'{package["package"]} {command["name"]} {command["summary"]}'))
    return all(any(w.startswith(q) for w in have) if prefix else q in have for q in words(query))


def kind(param):
    """What a field holds, as the form shows it: choice, switch, or its type."""
    if param.get('choices') or param.get('choices_from'):
        return 'choice'
    return 'switch' if param['form'] == 'switch' else param['type']


def type_text(param):
    """What a field takes, in plain words: number, whole number, on/off, file, text, one of A/B/C, or pick
    from a list (choices found when opened)."""
    if param.get('choices_from') and not param.get('choices'):
        return 'pick or type' if param.get('free') else 'pick from a list'
    if kind(param) == 'switch' or param['type'] == 'bool':
        return 'on/off'
    return style.type_name(param['type'], param.get('choices') or ())


def synopsis(command):
    """The args part of a usage line, from the params: <file> [--seconds N] {a|b} [names...]."""
    words = []
    for param in command['params']:
        name, choices = param['name'], [str(c) for c in param.get('choices') or []]
        if param['type'] == 'bool' and param['form'] == 'launch':
            choices = ['true', 'false']
        if choices and len(choices) <= 4:
            value = '{' + '|'.join(choices) + '}'
        elif param['form'] == 'positional':
            value = name
        elif param['type'] in ('int', 'float'):
            value = 'N'
        else:
            value = 'PATH' if param['type'] == 'path' else name.lstrip('-').upper()
        word = {'switch': name, 'option': f'{name} {value}', 'launch': f'{name}:={value}'}.get(param['form'], value)
        word += '...' if param['type'] == 'list' and param['form'] == 'positional' else ''
        if not is_required(param):
            word = f'[{word}]'
        elif param['form'] == 'positional' and not value.startswith('{'):
            word = f'<{word}>'
        words.append(word)
    return ' '.join(words)


def tree(commands):
    """[(command or None, depth, label)]: names grouped by noun, each sub-entry under its noun (a noun
    without an entry of its own is a header row, None)."""
    root = {'cmd': None, 'kids': {}}
    for command in commands:
        node = root
        for word in command['name'].split():
            node = node['kids'].setdefault(word, {'cmd': None, 'kids': {}})
        node['cmd'] = command
    out = []

    def walk(node, depth):
        for word, kid in node['kids'].items():
            label = word
            while kid['cmd'] is None and len(kid['kids']) == 1:      # a lone chain reads as one name
                (more, kid), = kid['kids'].items()
                label += ' ' + more
            out.append((kid['cmd'], depth, label))
            walk(kid, depth + 1)
    walk(root, 0)
    return out


def parse_choices(text):
    """[(value, about)] from a choices_from command's output: one per line, optionally VALUE<TAB>about."""
    out = []
    for line in text.splitlines():
        value, _, about = line.partition('\t')
        if value.strip():
            out.append((value.strip(), about.strip()))
    return out


def run_choices(command, env=None, timeout=30, argv=None):
    """[(value, about)] printed by a choices_from shell command (run here, or as ARGV); [] when it fails."""
    try:
        done = subprocess.run(argv or ['bash', '-c', command], capture_output=True, text=True, timeout=timeout,
                              env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return parse_choices(done.stdout)


REF = re.compile(r'(?<!\$)\{([\w-]+)\}')       # {name} in choices_from; never a shell ${VAR}


def refs(param, params):
    """The names of PARAMS that PARAM's choices_from takes as {name} (a param's name without dashes)."""
    names = {p['name'].lstrip('-') for p in params}
    own = param['name'].lstrip('-')
    return [n for n in REF.findall(str(param.get('choices_from') or '')) if n in names and n != own]


def ask_order(params):
    """PARAMS in the order they are asked: as declared, but a param whose choices_from names {other} after
    that other (a cycle stays as declared)."""
    out, left = [], list(params)
    while left:
        done = {p['name'].lstrip('-') for p in out}
        ready = next((p for p in left if set(refs(p, left + out)) <= done), left[0])
        out.append(ready)
        left.remove(ready)
    return out


def choices_line(command, param, values):
    """PARAM's choices_from with each {name} replaced by that param's value in VALUES, shell-quoted."""
    by = {p['name'].lstrip('-'): p for p in command['params']}

    def value(match):
        other = by.get(match.group(1))
        if other is None:
            return match.group(0)
        return shlex.quote(shown(values.get(other['name']), other))
    return REF.sub(value, str(param['choices_from']))


def param_choices(command, param, values=None, timeout=30):
    """[(value, about)] of PARAM: its choices, else its choices_from run (with VALUES for {name}) in the env
    where and as the command runs (CHOICES_RUN)."""
    if param.get('choices'):
        return [(str(c), '') for c in param['choices']]
    if not param.get('choices_from'):
        return []
    line = choices_line(command, param, values or {})
    argv, env = CHOICES_RUN(command, line) if CHOICES_RUN else (None, None)
    return run_choices(line, env=env, timeout=timeout, argv=argv)


def filtered(choices, text):
    """The indexes of CHOICES [(value, about)] that every word of TEXT is in (any case, value or about)."""
    want = text.lower().split()
    return [i for i, (value, about) in enumerate(choices)
            if all(w in f'{value} {about}'.lower() for w in want)]


def choice_rows(choices, current=None):
    """[(value column, about)] of a picker: each value, the CURRENT one followed by (current), padded to
    one width so the descriptions line up."""
    heads = [f'{v} {style.CURRENT}' if v == current else str(v) for v, _ in choices]
    width = max(len(h) for h in heads)
    return [(f'{h:<{width}}', about) for h, (_, about) in zip(heads, choices)]


def pick(title, choices, stream=None, current=None, free=False):
    """The chosen value from [(value, about)]: a list on a terminal that typing filters, Esc then moving it with
    neovim keys (menu; a numbered one without curses, where a word filters), the CURRENT value marked (current); FREE: a typed value that is
    no choice is taken too; None when cancelled. Without a terminal it prints the choices and returns None."""
    stream = stream or sys.stderr
    if not choices and not free:
        print(f'{title} nothing to choose from', file=stream)
        return None
    rows = choice_rows(choices, current) if choices else []
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(f'{title} give one of' if choices else f'{title} type one', file=stream)
        for head, about in rows:
            print(f'  {head}  {about}'.rstrip())
        return None
    try:
        locale.setlocale(locale.LC_ALL, '')
        os.environ.setdefault('ESCDELAY', '25')
        return curses.wrapper(lambda screen: Picker(screen, title, choices, current, free).run())
    except curses.error:
        pass
    return pick_lines(title, choices, rows, stream, free)


def pick_lines(title, choices, rows, stream, free=False):
    """pick without curses: the numbered list; a number or a value chooses, another word narrows the list to
    the choices it is in (one left: chosen; FREE: the word itself is offered as a new value after them, or
    taken when it is in none); empty cancels."""
    shown_, new = list(range(len(choices))), None
    while True:
        print(title, file=stream)
        for n, i in enumerate(shown_, 1):
            print(f'{n:>3}) {rows[i][0]}  {rows[i][1]}'.rstrip(), file=stream)
        if new is not None:
            print(f'{len(shown_) + 1:>3}) {new}  (new)', file=stream)
        if len(shown_) < len(choices):
            print(f'     ({len(shown_)} of {len(choices)})', file=stream)
        count = len(shown_) + (new is not None)
        try:
            entered = input(f'number, name or a word to filter{" (or a new value)" if free else ""}'
                            f'{f" [1-{count}" if count else " ["}, empty cancels]: ').strip()
        except EOFError:
            return None
        if not entered:
            return None
        if entered.isdigit() and 1 <= int(entered) <= count:
            return choices[shown_[int(entered) - 1]][0] if int(entered) <= len(shown_) else new
        if entered in [v for v, _ in choices]:
            return entered
        narrowed = filtered(choices, entered)
        if len(narrowed) == 1 and not free or not narrowed and free:
            return choices[narrowed[0]][0] if narrowed else entered
        if free:
            new = entered
        elif not narrowed:
            print(f'nothing matches {entered}', file=stream)
            continue
        shown_ = narrowed


# Neovim keys, one table for the help browser's lists and the pickers. MOTIONS: normal mode (the browser's
# list and form, a picker after Esc), a count first (5j, 3G) repeats or names the row; INSERT: a picker
# while typing to filter (telescope's insert mode), where letters are the filter.
MOTIONS = {'j': 'down', curses.KEY_DOWN: 'down', 'k': 'up', curses.KEY_UP: 'up',
           'gg': 'top', curses.KEY_HOME: 'top', 'G': 'bottom', curses.KEY_END: 'bottom',
           '\x04': 'half_down', '\x15': 'half_up',                                    # Ctrl-d Ctrl-u
           '\x06': 'page_down', curses.KEY_NPAGE: 'page_down', '\x02': 'page_up', curses.KEY_PPAGE: 'page_up',
           'H': 'screen_top', 'M': 'screen_middle', 'L': 'screen_bottom'}
INSERT = {curses.KEY_DOWN: 'down', '\x0e': 'down', '\n': 'down',                     # Ctrl-n Ctrl-j
          curses.KEY_UP: 'up', '\x10': 'up', '\x0b': 'up',                            # Ctrl-p Ctrl-k
          curses.KEY_NPAGE: 'page_down', curses.KEY_PPAGE: 'page_up'}
PENDING = 'pending'                     # Chords.feed: more keys to come (a count, the g of gg)
MENU_KEYS = {'insert': [('type', 'to filter'), ('move', 'move'), ('Enter', 'choose'), ('Esc', 'normal')],
             'normal': [('j k gg G ^d ^u', 'move'), ('i /', 'type'), ('Enter', 'choose'), ('Esc q', 'cancel')]}


class Chords:
    """Reads normal-mode keys: feed one, get (motion, count or None) for a MOTIONS key, PENDING while a count
    or the g of gg is still being typed, or None for a key MOTIONS does not have (the caller's own)."""
    def __init__(self):
        self.count = self.prefix = ''

    def feed(self, key):
        if isinstance(key, str) and key.isdigit() and (key != '0' or self.count):
            self.count += key
            return PENDING
        seq = self.prefix + key if isinstance(key, str) else key
        if isinstance(seq, str) and any(isinstance(k, str) and k != seq and k.startswith(seq) for k in MOTIONS):
            self.prefix = seq
            return PENDING
        count = int(self.count) if self.count else None
        self.count = self.prefix = ''
        return (MOTIONS[seq], count) if seq in MOTIONS else None


def moved(motion, row, count, total, room, top=0):
    """The row MOTION lands on from ROW in a list of TOTAL rows, ROOM of them shown from TOP: COUNT times
    (j, k, the pages) or row COUNT (gg, G); H M L the top, middle and bottom row shown."""
    n, half, seen = count or 1, max(room // 2, 1), max(min(room, total - top), 1)
    target = {'down': row + n, 'up': row - n, 'top': n - 1, 'bottom': count - 1 if count else total - 1,
              'half_down': row + half * n, 'half_up': row - half * n,
              'page_down': row + room * n, 'page_up': row - room * n,
              'screen_top': top, 'screen_middle': top + (seen - 1) // 2, 'screen_bottom': top + seen - 1}[motion]
    return max(0, min(target, total - 1))


def colours():
    """{'accent': attr} once curses colours are set up (the terminal's own background kept); {} with
    NO_COLOR or a terminal without colours."""
    if not curses.has_colors():
        return {}
    try:
        curses.start_color()
        curses.use_default_colors()       # also without colours: else curses paints its own black background
        if 'NO_COLOR' in os.environ:
            return {}
        curses.init_pair(1, curses.COLOR_CYAN, -1)
    except curses.error:
        return {}
    return {'accent': curses.color_pair(1)}


def menu(screen, y, x, h, w, title, choices, row=0, attr=0, current=None, utf=True, rule=False, free=False):
    """Draw and run a picker list in the box (y, x, h, w): the title, one row per choice with its dim
    description (the CURRENT index marked (current); the cursor row marked › and bold, its value in the
    accent ATTR), the mode and keys (and, with RULE, a line closing the box). It starts typing to filter
    (filtered; Backspace edits, Ctrl-u clears, n of m shown; INSERT keys move); Esc is normal mode (MOTIONS,
    i or / types again); FREE adds the typed text as a last row. The chosen index, the typed text when its
    row is chosen, or None (Esc or q in normal mode, Left)."""
    curses.nonl()                                   # Enter reads as \r, so Ctrl-j (\n) can move
    values = [v for v, _ in choices]
    rows = choice_rows(choices, values[current] if current is not None else None) if choices else []
    top, text, mode, chords = None, '', 'insert', Chords()
    sep = ' · ' if utf else ' - '
    while True:
        view = filtered(choices, text) if text else list(range(len(choices)))
        typed = free and text.strip() and text.strip() not in values
        count = len(view) + bool(typed)
        row = max(0, min(row, count - 1))
        room = max(h - 2 - rule, 1)
        last, top = top, max(0, min(row - room // 2, count - room))
        if last is not None and top != last:
            screen.clearok(True)                 # repaint whole when it scrolls (see Browser.draw_list)
        for i in range(h):
            try:
                screen.addstr(y + i, x, ' ' * (w - 1))
            except curses.error:
                pass
        try:
            screen.addstr(y, x, f' {title}'[:w - 1], curses.A_BOLD)
            lines = [rows[i] for i in view] + ([(text.strip(), '(new)')] if typed else [])
            for i, (head, about) in enumerate(lines[top:top + room], 1):
                chosen = top + i - 1 == row
                screen.addstr(y + i, x, f' {style.mark(chosen, utf)}'[:w - 1], curses.A_BOLD if chosen else 0)
                screen.addstr(y + i, x + 3, head[:max(w - 4, 0)], (curses.A_BOLD | attr) if chosen else 0)
                if about and x + 5 + len(head) < x + w - 1:
                    screen.addstr(y + i, x + 5 + len(head), about[:w - 6 - len(head)], curses.A_DIM)
            hints = [f'{k if k != "move" else ("↑↓ ^n ^p" if utf else "up/down ^n ^p")} {label}'
                     for k, label in MENU_KEYS[mode] if not (text and k == 'type')]
            keys = f' -- {mode.upper()} --  ' + (f'/{text}  {len(view)} of {len(choices)}{sep}' if text else '') \
                + sep.join(hints) + (f'  ({row + 1}/{count})' if count > room else '')
            screen.addstr(y + h - 1 - rule, x, keys[:w - 1], curses.A_DIM)
            if rule:
                screen.addstr(y + h - 1, x, ('─' if utf else '-') * (w - 1), curses.A_DIM)
        except curses.error:
            pass
        key = screen.get_wch()
        got = chords.feed(key) if mode == 'normal' else ((INSERT[key], None) if key in INSERT else None)
        if got == PENDING:
            continue
        if got:
            row = moved(got[0], row, got[1], count, room, top)
        elif key in ('\r', curses.KEY_ENTER) or key == ' ' and not text or mode == 'normal' and key == 'l':
            if row < len(view):
                return view[row]
            if typed:
                return text.strip()
        elif key == curses.KEY_LEFT or mode == 'normal' and key in ('\x1b', 'q', 'h'):
            return None
        elif mode == 'normal':
            if key in ('i', '/', 'a'):
                mode = 'insert'
        elif key == '\x1b':
            mode = 'normal'
        elif key in (curses.KEY_BACKSPACE, '\x7f', '\b'):
            text, row = text[:-1], 0
        elif key == '\x15':                                     # Ctrl-u: clear the filter (readline)
            text, row = '', 0
        elif isinstance(key, str) and key.isprintable():
            text, row = text + key, 0


def utf8():
    """True when the terminal takes UTF-8 (Python coerces a C locale itself, so ask the locale variables)."""
    lang = next((os.environ[v] for v in ('LC_ALL', 'LC_CTYPE', 'LANG') if os.environ.get(v)), '')
    return 'utf' in lang.lower().replace('-', '') and os.environ.get('TERM') != 'linux'


class Picker:
    def __init__(self, screen, title, choices, current=None, free=False):
        self.screen, self.title, self.choices, self.free = screen, title, choices, free
        values = [v for v, _ in choices]
        self.current = values.index(current) if current in values else None
        self.accent = colours().get('accent', 0)
        curses.curs_set(0)

    def run(self):
        h, w = self.screen.getmaxyx()
        self.screen.erase()
        index = menu(self.screen, 0, 0, min(h, len(self.choices) + 2 + self.free), w, self.title, self.choices,
                     self.current or 0, self.accent, current=self.current, utf=utf8(), free=self.free)
        return index if index is None or isinstance(index, str) else self.choices[index][0]


# ---- plain text -------------------------------------------------------------------------

def text_width():
    """The width plain text wraps to: the terminal's columns (COLUMNS first; no cap), 80 when not a terminal,
    at least 40."""
    columns = os.environ.get('COLUMNS', '')
    if columns.isdigit():
        width = int(columns)
    else:
        try:
            width = os.get_terminal_size(sys.stdout.fileno()).columns
        except (OSError, ValueError, AttributeError):
            width = 80
    return max(width, 40)


def plain(code, s):
    return s


def head_lines(name, usage, width, indent, paint=plain):
    """NAME (bold) and its USAGE (dim) from column INDENT, wrapped to WIDTH under the usage's start."""
    lines = wrap(f'{name} {usage}'.rstrip(), width, ' ' * indent, ' ' * (indent + len(name) + 1))
    out = []
    for i, line in enumerate(lines):
        cut = indent + (len(name) if i == 0 else len(name) + 1)
        out.append(line[:indent] + paint('1', line[indent:cut]) + paint('2', line[cut:]) if i == 0
                   else line[:cut] + paint('2', line[cut:]))
    return out


TWO_COLUMNS = 80     # narrower than this, a summary goes under its name


def columns(rows, width, paint=plain, indent=2, most=30, two=None):
    """[(name, usage, summary)] as lines: the name and usage, the summary beside them in one column when TWO
    (default: WIDTH is at least TWO_COLUMNS) and the head fits its column (at most MOST wide), else under the
    name; every line within WIDTH."""
    two = width >= TWO_COLUMNS if two is None else two
    heads = [f'{n} {u}'.rstrip() for n, u, _ in rows]
    col = min(max(map(len, heads), default=0), most)
    out = []
    for (name, usage, summary), head in zip(rows, heads):
        beside = two and len(head) <= col
        at = indent + col + 2 if two else indent + 4
        lines = wrap(summary, width - at) or ['']
        if beside:
            painted = head_lines(name, usage, width, indent, paint)[0]
            out.append(f'{painted}{" " * (col - len(head))}  {lines[0]}'.rstrip())
            lines = lines[1:]
        else:
            out.extend(head_lines(name, usage, width, indent, paint))
        out.extend(' ' * at + line for line in lines)
    return out


def dim_lines(text, width, first, rest=None, paint=plain):
    return [paint('2', line) for line in wrap(text, width, first, rest)]


def state_text(param):
    """A param's unset state in plain text: default: X, auto (finds it), required or optional."""
    if 'default' in param:
        default = param['default']
        if shown(default) == 'auto' and 'auto' not in [str(c) for c in param.get('choices') or []]:
            return 'auto (finds it)'
        return f'default: {onoff(default) if type_text(param) == "on/off" else shown(default, param)}'
    return 'required' if is_required(param) else 'optional'


def details(command, paint=plain, width=None):
    """The full description of one command: its command line(s), ros equivalent, notes, params (name, type
    in plain words and state, the description wrapped under them), examples, then its technical details;
    every line wrapped to WIDTH (default text_width)."""
    width = width or text_width()
    line = build(command, {})
    out = dim_lines(f'$ {line}', width, '    ', '      ', paint)
    if not command['run'].startswith('astro '):
        out += dim_lines(f'$ astro {command["name"]}{line[len(command["run"]):]}', width, '    ', '      ', paint)
    if command['ros']:
        out += dim_lines(f'ros: {command["ros"]}', width, '    ', '         ', paint)
    if command['host']:
        out += dim_lines(f'runs on {command["host"]} (forwarded from elsewhere; --here runs it here)', width,
                         '    ', '      ', paint)
    note = stacks_note(command, commands=True)
    for part in note.split('\n') if note else []:
        lead = '    ' + ' ' * (len(part) - len(part.lstrip()))
        out += dim_lines(part.strip(), width, lead, lead + '    ', paint)
    if command['notes']:
        out += wrap(command['notes'], width, '    ')
    if command['params']:
        out.append('')
        name_w = min(max(len(p['name']) for p in command['params']), 18)
    for param in command['params']:
        at = ' ' * (name_w + 6)
        name = f'{param["name"]:<{name_w}}'
        kind_line = wrap(f'{name}  {type_text(param)}{style.SEP}{state_text(param)}', width, '    ', at)
        first = kind_line[0]
        cut = 4 + len(name)
        out.append(first[:4] + paint('1', first[4:cut]) + first[cut:])
        out += [paint('2', line) for line in kind_line[1:]]
        out += dim_lines(param.get('description', ''), width, at, at, paint)
        out += listed(command, param, name_w, width, paint)
    if command['examples']:
        out.append('')
    for example in command['examples']:
        out += dim_lines(example, width, '    e.g. ', ' ' * 9, paint)
    if command.get('details'):
        out.append('')
    out += dim_lines(command.get('details') or '', width, '    ', '    ', paint)
    return out


def listed(command, param, name_w, width, paint=plain):
    """The lines of a `list: true` param's choices on the details page, listed where COMMAND runs
    (param_choices): each value, its about wrapped beside it (under it when the width leaves too little room)."""
    if not (param.get('list') and param.get('choices_from')):
        return []
    choices = param_choices(command, param, timeout=15)
    indent = name_w + 8
    if not choices:
        return dim_lines(f'({param["choices_from"]}: no choices here)', width, ' ' * (name_w + 6), paint=paint)
    rows = [(value, '', about) for value, about in choices]
    return [' ' * indent + line[2:] for line in columns(rows, width - indent + 2, paint, most=18,
                                                         two=width >= TWO_COLUMNS)]


STACK_RUNS = {}    # 'stacks' and 'options' -> astro _choices KIND as a dict, read once per process


def stack_runs(kind='stacks'):
    """What each of the robot's stacks runs ("on HOST: COMMAND"), or each --with option's arguments ("STACK:
    ARGS"), from the profile (astro _choices KIND); {} without one."""
    if kind not in STACK_RUNS:
        STACK_RUNS[kind] = dict(run_choices(f'astro _choices {kind}', timeout=10))
    return STACK_RUNS[kind]


def need_command(need, found, options):
    """NEED (a stack, or STACK+OPTION) as the command it runs: the stack's, with the option's arguments."""
    name, *extra = need.split('+')
    line = found[name].replace('  (not default)', '')
    return ' '.join([line] + [options[o].split(': ', 1)[-1] for o in extra if o in options])


def stacks_note(command, commands=False):
    """The stacks astro starts or stops before the command (needs/conflicts), or ''; then one line per need
    with the command that stack runs (the robot profile's), so the plain-ROS equivalent shows; only with
    COMMANDS (the text pages: the browser never waits on astro for it)."""
    parts, runs = [], []
    if command.get('needs'):
        found, options = (stack_runs(), stack_runs('options')) if commands else ({}, {})
        parts.append('starts first if down: ' + ', '.join(command['needs']))
        runs = [f'{need}: {need_command(need, found, options)}'
                for need in command['needs'] if need.split('+')[0] in found]
    if command.get('conflicts'):
        parts.append('stops first if up: ' + ', '.join(next(iter(c)) if isinstance(c, dict) else c
                                                       for c in command['conflicts']))
    return '; '.join(parts) + (' (--here skips this)' if parts else '') + ''.join('\n  ' + r for r in runs)


def found(packages, word=None, exact=None, levels=('core',)):
    """[(package, its commands)]: those of LEVELS, those matching WORD (any level), or, with EXACT (package,
    name), that package's commands named NAME or under it; packages without one are left out."""
    out = []
    for package in packages:
        if exact:
            commands = [c for c in package['commands'] if package['package'] == exact[0]
                        and (c['name'] == exact[1] or c['name'].startswith(exact[1] + ' '))]
        else:
            commands = [c for c in package['commands']
                        if (matches(package, c, word) if word else c['level'] in levels)]
        if commands:
            out.append((package, [c for c, _, _ in tree(commands) if c]))     # sub-entries after their noun
    return out


MORE_FLAGS = ('--json', '--here', '--seed', '--loopback', '--date', '--vehicle', '--robot', '--list')
SHORT = 50           # a one-line purpose (help.yaml short:) is at most about this long
MOVES = '▲'          # marks a command that moves the robot (help.yaml control:)
ROBOT = None         # the robot profile, set by astro: its day plan (plan.py) groups the overview


def is_more(param):
    """True when PARAM is shown only with --more: help.yaml `more:` when set, else a flag of MORE_FLAGS (for
    scripts and agents); a required param never is."""
    if is_required(param):
        return False
    if 'more' in param and param['more'] is not None:
        return str(param['more']).lower() in TRUE
    return param['name'] in MORE_FLAGS


def clause(text, most=SHORT):
    """The first clause of TEXT, at most MOST long, cut at a sentence or clause end, else at a word (with …);
    no trailing full stop; the first letter lowered unless the word is an acronym."""
    text = ' '.join(str(text).split())
    if text.startswith(CONTROL_TAG):
        text = text[len(CONTROL_TAG):]
    text = re.split(r',? \(?(?:e\.g|i\.e)\.', text)[0]          # an example is never the purpose
    found = re.search(r'\.(\s|$)', text)
    if found:
        text = text[:found.start()]
    if len(text) > most:
        cuts = [m.start() for m in re.finditer(r'; |: | - | — |, | \(', text) if 12 <= m.start() <= most]
        if cuts:
            text = text[:cuts[0]]
    if len(text) > most:
        text = text[:text.rfind(' ', 0, most)].rstrip(',;:-') + '…'
    text = text.rstrip('.').strip()
    if len(text) > 1 and text[0].isupper() and not text.split()[0][1:2].isupper():
        text = text[0].lower() + text[1:]
    return text


def short(command):
    """COMMAND's one-line purpose: its help.yaml short:, else the first clause of its summary."""
    return command.get('short') or clause(command.get('summary', ''))


def plan_words(line):
    """The command words of a plan line: 'astro rec start field --x 1' -> ['rec', 'start', 'field']."""
    words = str(line or '').split()
    words = words[1:] if words[:1] == ['astro'] else words
    out = []
    for word in words:
        if word.startswith(('-', '(')) or not re.fullmatch(r'[\w.:/+-]+', word):
            break
        out.append(word)
    return out


def entry_for(commands, words):
    """The command among COMMANDS whose name is the longest prefix of WORDS, or None."""
    best = None
    for command in commands:
        name = command['name'].split()
        if words[:len(name)] == name and (best is None or len(name) > len(best['name'].split())):
            best = command
    return best


def plan_groups(commands, stages):
    """[(stage, [commands])]: each stage of the day plan with the entries its run, then and also lines name
    (by longest name prefix): its run and then entries always, an also entry only where first named."""
    out, seen = [], set()
    for stage in stages:
        mine = []
        lines = [(stage.get('run'), True), (stage.get('then'), True)] + [(a, False) for a in stage.get('also') or []]
        for line, own in lines:
            command = entry_for(commands, plan_words(line)) if line else None
            if command is None or command in mine or (not own and id(command) in seen):
                continue
            mine.append(command)
            seen.add(id(command))
        out.append((stage, mine))
    return out


def plan_stage_of(commands, stages):
    """{command name: the name of the first plan stage naming it}."""
    out = {}
    for stage, mine in plan_groups(commands, stages):
        for command in mine:
            out.setdefault(command['name'], stage.get('name'))
    return out


def plan_stages():
    """The robot's day plan (plan.py; ROBOT set by astro), or [] (no robot, no plan, or help.py run alone)."""
    if ROBOT is None or not __package__:
        return []
    try:
        return importlib.import_module(f'{__package__}.plan').load(ROBOT)
    except Exception:                    # an advisory grouping: help works without it
        return []


def painter(color):
    def paint(code, s):
        return f'\033[{code}m{s}\033[0m' if color and s else s
    return paint


def folded(commands, least=2, keep=''):
    """COMMANDS with the entries under one noun (LEAST or more sharing all but their last word; not the noun
    KEEP, a package's own name) as one row: a pseudo entry named 'NOUN …' whose purpose lists their last
    words (astro help NOUN shows them)."""
    parents = {}
    for command in commands:
        parents.setdefault(' '.join(command['name'].split()[:-1]), []).append(command)
    out, done = [], set()
    for command in commands:
        parent = ' '.join(command['name'].split()[:-1])
        kids = parents.get(parent, [])
        if not parent or parent == keep or len(kids) < least:
            out.append(command)
        elif parent not in done:
            done.add(parent)
            out.append({'name': f'{parent} …', 'short': ' · '.join(c['name'].split()[-1] for c in kids),
                        'control': any(c['control'] for c in kids), 'level': 'core'})
    return out


def overview(packages, stages=(), color=False, levels=('core',), width=None):
    """One screen: the day plan's stages in order, each with its commands one line each (name and purpose, no
    flags, ▲ when it moves the robot), then the other commands by package; within WIDTH columns."""
    paint, width = painter(color), width or text_width()
    every = [c for p in packages for c in p['commands']]
    groups, shown_ = [], set()        # (label, commands, inline: the label beside the first row)
    for n, (stage, mine) in enumerate(plan_groups(every, stages), 1):
        groups.append((f'{n:>{len(str(len(stages)))}} {stage.get("name", "")}', mine, True))
        shown_.update(id(c) for c in mine)
    for package, commands in found(packages, levels=levels):
        rest = [c for c in commands if id(c) not in shown_]
        rest = folded(rest, keep=package['package']) if stages else rest     # the plan says what matters most
        if rest:
            groups.append(((('other · ' if stages else '') + package['package']), rest, False))
    if not groups:
        return 'No commands.\n'
    moves = any(c['control'] for _, cs, _ in groups for c in cs)
    own = next((p for p in packages if p['package'] == 'astro'), packages[0])
    title = f'{own["package"]} · {clause(own["summary"])}'
    legend = f'{MOVES} moves the robot' if moves else ''
    gap = width - len(title) - len(legend)
    out = [paint('1;36', title) + (' ' * gap + paint('33', legend) if gap >= 2 and legend else '')]
    if legend and gap < 2:
        out.append(paint('33', legend))
    if stages:
        names = ' → '.join(str(s.get('name', '')) for s in stages)
        out += [paint('2', line) for line in wrap(f'Day plan: {names}  (astro status plan shows where you are)',
                                                    width, '', '  ')]
    out.append('')
    label_w = max([len(label) for label, _, inline in groups if inline] or [0])
    name_w = min(max(len(c['name']) for _, cs, _ in groups for c in cs), 18)
    stacked = width - (label_w + 2 + 2 + name_w + 2) < 24          # too narrow: each label on its own line
    left = 2 if stacked or not label_w else label_w + 2
    at = left + 2 + name_w + 2
    for label, commands, inline in groups:
        if stacked or not inline:
            out += [''] * bool(out[-1]) + [paint('1;36', label)]
        for i, command in enumerate(commands):
            head = f'{label:<{label_w}}' if inline and not stacked and i == 0 else ' ' * (left - 2)
            head = paint('1;36', head) if head.strip() else head
            mark = paint('33', MOVES) if command['control'] else ' '
            prefix = head + '  '
            name = command['name']
            lines = wrap(short(command), width - at) or ['']
            if len(name) > name_w:                 # a long name: its purpose on the next line
                out.append(f'{prefix}{mark} {paint("1", name)}')
                out += [' ' * at + line for line in lines]
                continue
            out.append(f'{prefix}{mark} {paint("1", name)}{" " * (name_w - len(name))}  {lines[0]}'.rstrip())
            out += [' ' * at + line for line in lines[1:]]
    if out[-1]:
        out.append('')
    tail = 'astro help COMMAND for its options'
    if levels == ('core',):
        hidden = sum(c['level'] != 'core' for c in every)
        if hidden:
            tail += f' · astro help --all for {hidden} setup commands'
    out += [paint('2', line) for line in wrap(tail, width)]
    return '\n'.join(out).rstrip() + '\n'


def word_of(param):
    """A param as typed, with what it takes: --source auto|local|ntrip, --seconds N, <file>, [port], --watch."""
    name, choices = param['name'], [str(c) for c in param.get('choices') or []]
    if param['type'] == 'bool' and param['form'] == 'launch':
        choices = ['true', 'false']
    if choices and len(choices) <= 5:
        value = '|'.join(choices)
    elif param['form'] == 'positional':
        value = name
    elif param['type'] in ('int', 'float'):
        value = 'N'
    else:
        value = 'PATH' if param['type'] == 'path' else name.lstrip('-').upper()
    if param['form'] == 'switch':
        return name
    if param['form'] == 'option':
        return f'{name} {value}'
    if param['form'] == 'launch':
        return f'{name}:={value}'
    word = value + ('...' if param['type'] == 'list' else '')
    return f'<{word}>' if is_required(param) and not choices else word


def param_line(param, most=44):
    """What a param is for, in a few words (at most MOST), with its default: where corrections come from (auto)."""
    about = param.get('short') or clause(param.get('description', ''), most)
    if is_required(param):
        about += ' (required)'
    elif 'default' in param and param['form'] != 'switch' and shown(param['default'], param) not in ('', 'false'):
        about += f' ({shown(param["default"], param)})'
    return about


def safety_lines(command, paint=plain, width=80):
    """The safety line (of COMMAND, or the line itself) wrapped and painted: a warning colour when it moves."""
    line = command if isinstance(command, str) else safety(command)
    return [paint('33' if line.startswith(MOVES) else '2', part) for part in wrap(line, width, '  ', '    ')]


def safety(command):
    """One line: whether COMMAND moves the robot and how to stop it."""
    if not command['control']:
        return 'Does not move the robot.'
    if not command['stop']:
        return f'{MOVES} Moves the robot or drives an actuator.'
    return f'{MOVES} Moves the robot. Stop: {command["stop"].rstrip(".")}.'


def example_line(command, example):
    """An example as a person types it: `astro NAME ...` for one written as its plumbing (ros2, a script)."""
    example = str(example)
    run, name = command['run'], command['name']
    if run != name and not run.startswith('astro ') and (example == run or example.startswith(run + ' ')):
        return f'astro {name}{example[len(run):]}'
    if not example.startswith(('astro ', run)) and (example == name or example.startswith(name + ' ')) \
            and run != name:
        return f'astro {example}'
    return example


def same_options(a, b):
    key = lambda c: [(p['name'], p['type'], str(p.get('default')), str(p.get('choices')), p.get('description'))
                     for p in c['params']]
    return bool(a['params']) and key(a) == key(b) and a['name'].split()[:-1] == b['name'].split()[:-1]


def families(commands):
    """COMMANDS in runs that share a noun and identical options (hydroid run quick / standard), in order."""
    out = []
    for command in commands:
        if out and same_options(out[-1][-1], command):
            out[-1].append(command)
        else:
            out.append([command])
    return out


def page(members, paint=plain, width=None, more=False):
    """The page of one command, or of a family sharing its options: title (name — purpose), the one safety
    line, its notes, up to three examples, the common options one line each and a hint to --more; with MORE
    everything (every option, the command line, where it runs, its stacks, the technical details)."""
    width = width or text_width()
    out = []
    for command in members:
        title = wrap(f'{command["name"]} — {short(command)}', width, '', '    ')
        title[0] = paint('1', command['name']) + title[0][len(command['name']):]
        out += title
        summary = clause(command['summary'], 10 ** 6)
        if summary.lower() != short(command).lower():         # the summary says more than the title
            out += wrap(command['summary'][len(CONTROL_TAG) if command['control'] else 0:], width, '  ')
        if len(members) > 1 and not more:
            out += wrap(command['notes'], width, '  ')
        elif len(members) == 1:
            out[len(title):len(title)] = safety_lines(command, paint, width)
    said = []
    for command in members:
        if safety(command) not in said:
            said.append(safety(command))
    if len(members) > 1:
        out += [part for line in said for part in safety_lines(line, paint, width)]
    if more:
        for command in members:
            if len(members) > 1:
                out += ['', paint('1', command['name'])]
            out += details(command, paint, width)
        return out
    first = members[0]
    if len(members) == 1:
        out += wrap(first['notes'], width, '  ')
    examples = [example_line(c, e) for c in members for e in c['examples']][:3]
    if examples:
        out.append('')
        out += [paint('2', line) for e in examples for line in wrap(f'$ {e}', width, '  ', '      ')]
    common = [p for p in first['params'] if not p['more']]
    if common:
        out += ['', 'Options' + (' (the same for each)' if len(members) > 1 else '')]
        words_ = [word_of(p) for p in common]
        col = min(max(map(len, words_)), 30)
        for param, word in zip(common, words_):
            about = param_line(param, min(max(width - col - 4 - 10, 30), 60))
            if len(word) > col:
                out.append('  ' + paint('1', word))
                out += [paint('2', s) for s in wrap(about, width, ' ' * (col + 4))]
            else:
                lines = wrap(about, width - col - 4) or ['']
                out.append(f'  {paint("1", word)}{" " * (col - len(word))}  {paint("2", lines[0])}'.rstrip())
                out += [' ' * (col + 4) + paint('2', s) for s in lines[1:]]
    hidden = len(first['params']) - len(common)
    name = ' '.join(os.path.commonprefix([c['name'].split() for c in members])) or first['name']
    hint = (f'{hidden} more option{"s" * (hidden != 1)} and how it runs' if hidden else 'How it runs') + \
        f': astro help {name} --more'
    out += [''] + [paint('2', s) for s in wrap(hint, width)]
    return out


def named(packages, word, levels=LEVELS):
    """[(package, commands)] whose name is WORD or starts with WORD and a space (a noun's entries)."""
    out = []
    for package in packages:
        commands = [c for c in package['commands'] if c['level'] in levels
                    and (c['name'] == word or c['name'].startswith(word + ' '))]
        if commands:
            out.append((package, [c for c, _, _ in tree(commands) if c]))
    return out


def text(packages, word=None, color=False, exact=None, levels=('core',), width=None, more=False, stages=None):
    """With no WORD or EXACT: the overview (one line per command, grouped by the day plan STAGES, default the
    robot's). Else the page of each command named WORD (or under it), else of those whose words have every
    WORD (any level); with EXACT (package, name) that package's command and those under it. MORE: every
    detail. Within WIDTH columns."""
    paint, width = painter(color), width or text_width()
    if not word and not exact:
        return overview(packages, plan_stages() if stages is None else stages, color, levels, width)
    hits = found(packages, exact=exact) if exact else (named(packages, ' '.join(str(word).split()))
                                                       or found(packages, word))
    out = []
    for package, commands in hits:
        for members in families(commands):
            out += page(members, paint, width, more) + ['']
    if not out:
        return f'No command matches {word or exact[1]!r}.\n'
    return '\n'.join(out).rstrip() + '\n'


# ---- browser ----------------------------------------------------------------------------

UNICODE = dict(tl='╭', tr='╮', bl='╰', br='╯', h='─', v='│', lt='├', rt='┤', bt='┴', tt='┬',
               sep=' · ', move='↑↓ gg G', enter='Enter', more='…', dash='—')
ASCII = dict(tl='+', tr='+', bl='+', br='+', h='-', v='|', lt='+', rt='+', bt='+', tt='+',
             sep=' - ', move='up/down gg G', enter='Enter', more='~', dash='-')
# The key line under the screen: groups of (key, what it does), split by meaning (moving, acting).
HINTS = {'list': [[('move', 'move'), ('enter', 'open'), ('Tab', 'group'), ('/', 'filter'), ('x', 'examples')],
                  [('r', 'run'), ('q', 'quit'), ('?', 'keys')]],
         'params': [[('move', 'move'), ('enter', 'change'), ('Tab', 'next'), ('Del', 'default')],
                    [('r', 'run'), ('q', 'back'), ('?', 'keys')]]}
# Every key, shown by ? in the right pane.
KEYS = [('↑↓ / j k', 'move in the list or the form; a count first moves that many (5j)'),
        ('gg / G', 'first / last row (a count first: that row, 3G)'),
        ('^d ^u / ^f ^b', 'half a page / a page down and up'),
        ('H M L', 'top, middle, bottom row on the screen'),
        ('Enter / → / l', 'open the command: its form; on a group: go to it, or fold and unfold it'),
        ('Tab / Shift-Tab', 'in the list: next / previous group; in the form: next / previous field'),
        ('Enter / Space', 'in the form: change the field (pick, type, or switch on/off)'),
        ('Del / d', 'back to its default'),
        ('← / h', 'back to the list'),
        ('/', 'filter by a word, also a group name (Esc clears)'),
        ('x', 'examples instead of the form'),
        ('PgUp / PgDn', 'scroll a long command line'),
        ('r', 'run the line shown at the bottom'),
        ('q / Esc', 'back, then quit'),
        ('in a picker', 'type to filter, ^n ^p or ^j ^k move, ^u clears; Esc: normal mode (j k gg G ^d ^u, '
                        'i or / types again); Esc or q there cancels'),
        ('?', 'this list (any key closes it)')]


def invocation(command, values):
    """The line the browser runs: `astro NAME ...` for a command with a host (so it is forwarded there) or,
    when MOVED, one not placed on this computer (so astro runs it in the dev container), else its run line."""
    line = build(command, values)
    placed = command['host'] or MOVED and command['place'] != 'host'
    return f'astro {command["name"]}{line[len(command["run"]):]}' if placed else line


def place_of(command):
    """COMMAND's place: host for one with host: (astro forwards it there itself), else its place: ('' unset)."""
    return 'host' if command['host'] else command['place']


def placement(packages, argv):
    """The place (help.yaml place:) of the command `astro ARGV` names: its longest-named entry; with none,
    the one place all entries of its noun agree on (astro sim VERB); '' when unknown (place_of)."""
    best = None
    for package in packages:
        for command in package['commands']:
            words = command['name'].split()
            if argv[:len(words)] == words and (best is None or len(words) > len(best['name'].split())):
                best = command
    if best:
        return place_of(best)
    places = {place_of(c) for p in packages for c in p['commands'] if argv and c['name'].startswith(argv[0] + ' ')}
    return places.pop() if len(places) == 1 else ''


def is_set(param, values):
    """True when the form holds a value for PARAM that differs from its default (so it is on the line)."""
    return param['name'] in values and shown(values[param['name']], param) not in ('', shown(param.get('default'), param))


def placeholder(param, detected=None, dash='—'):
    """What an unset field shows: auto: FOUND, auto (finds it), default: X, required — pick one (a choice;
    else required — type it) or not set."""
    default = param.get('default')
    if shown(default) == 'auto' and 'auto' not in [str(c) for c in param.get('choices') or []]:
        return f'auto: {detected}' if detected else 'auto (finds it)'
    if 'default' in param:
        return f'default: {onoff(default) if kind(param) == "switch" else shown(default, param)}'
    if is_required(param):
        return f'required {dash} {"pick one" if kind(param) == "choice" else "type it"}'
    return 'not set'


def onoff(value):
    return 'on' if shown(value).lower() in TRUE else 'off'


def value_text(param, value=None, set_=False, detected=None, dash='—'):
    """A field's value as the form shows it: the value set, else its unset state (placeholder); on/off as
    [x] on / [ ] off."""
    if kind(param) == 'switch' or (param['type'] == 'bool' and not param.get('choices')):
        return f'{style.box(onoff(value if set_ else param.get("default")) == "on")} ' \
               f'{onoff(value if set_ else param.get("default"))}'
    return shown(value, param) if set_ else placeholder(param, detected, dash)


def field_hint(param, focused=False):
    """The short hint after a field's value: its type in plain words; a focused choice says Enter
    changes it."""
    if focused and kind(param) == 'choice':
        return 'Enter to change'
    return type_text(param)


class Browser:
    def __init__(self, screen, packages, levels=('core',)):
        self.screen, self.packages, self.levels = screen, packages, levels
        self.values, self.word, self.status, self.focus = {}, '', '', 'list'
        self.param = self.top = self.cmd_top = 0
        self.row = None                       # the selected row among the selectable ones (None: first command)
        self.here = None                      # that row
        self.collapsed, self.counts = set(), {}   # folded package groups; commands shown per group
        self.examples = self.keys = False
        self.opened = None                    # the entry Enter opened (its details show), when it has no params
        self.detected = {}                    # (package, command, param) -> what auto finds ('' none)
        self.pending = set()                  # those keys still being detected, in the background
        self.g = UNICODE if utf8() else ASCII
        self.color = colours()
        self.chords, self.height = Chords(), 1    # the keys of a count or gg so far; the list's rows shown
        curses.curs_set(0)

    def style(self, name):
        return {'dim': curses.A_DIM, 'bold': curses.A_BOLD}.get(name, self.color.get(name, 0))

    def put(self, y, x, s, attr=0, width=None):
        h, w = self.screen.getmaxyx()
        width = min(width or w, w - x)
        if 0 <= y < h and width > 0:
            try:
                self.screen.addstr(y, x, s[:width], attr)
            except curses.error:  # the bottom-right cell
                pass

    def rows(self):
        """[(package, command or None, depth, label)]: a group index (a 'groups' label, depth -4, then one
        row per package, -3) when there are several, then each package (its header, -1) with its commands
        grouped by noun unless folded; a blank row (-2) between them."""
        groups = []
        for package in self.packages:
            commands = [c for c in package['commands']
                        if (matches(package, c, self.word, prefix=True) if self.word else c['level'] in self.levels)]
            if commands:
                groups.append((package, commands))
        self.counts = {p['package']: len(c) for p, c in groups}
        out = []
        if len(groups) > 1:
            out.append((None, None, -4, 'groups'))
            out.extend((package, None, -3, package['package']) for package, _ in groups)
        for package, commands in groups:
            if out:
                out.append((package, None, -2, ''))
            out.append((package, None, -1, package['package']))
            if not self.folded(package):
                out.extend((package, c, depth, label) for c, depth, label in tree(commands))
        return out

    def folded(self, package):
        return package['package'] in self.collapsed and not self.word     # a filter shows every match

    @staticmethod
    def selectable(rows):
        """The rows the cursor stops on: commands, group index rows and package headers."""
        return [r for r in rows if r[1] or r[2] in (-3, -1)]

    def selected(self, rows):
        """(package, command or None) under the cursor (None, None when nothing is listed)."""
        items = self.selectable(rows)
        if not items:
            self.here = None
            return None, None
        if self.row is None:
            self.row = next((i for i, r in enumerate(items) if r[1]), 0)
        self.row = max(0, min(self.row, len(items) - 1))
        self.here = items[self.row]
        return self.here[:2]

    def go_group(self, package):
        """Select PACKAGE's header (unfolded) and scroll the list so the group starts at the top."""
        self.collapsed.discard(package['package'])
        rows = self.rows()
        header = next(r for r in rows if r[0] is package and r[2] == -1)
        self.row, self.top = self.selectable(rows).index(header), rows.index(header)

    def next_group(self, step):
        """Go to the next (STEP 1) or previous (-1) package header, wrapping."""
        items = self.selectable(self.rows())
        headers = [i for i, r in enumerate(items) if r[2] == -1]
        if not headers:
            return
        row = self.row or 0
        after = [i for i in headers if (i > row if step > 0 else i < row)]
        target = (after[0] if step > 0 else after[-1]) if after else headers[0 if step > 0 else -1]
        self.go_group(items[target][0])

    def go(self, motion, count):
        """Move by a MOTIONS name: the field cursor in the form; in the list, j k gg G by command or group
        row, the pages and H M L by screen line, to the nearest row the cursor stops on."""
        rows = self.rows()
        package, command = self.selected(rows)
        if self.focus == 'params' and command:
            n = len(command['params'])
            self.param = moved(motion, self.param, count, n, n)
            return
        lines = [i for i, r in enumerate(rows) if r[1] or r[2] in (-3, -1)]     # selectable(rows), by line
        if not lines:
            return
        if motion in ('down', 'up', 'top', 'bottom'):
            self.row = moved(motion, self.row, count, len(lines), self.height)
            return
        now, line = lines[self.row], moved(motion, lines[self.row], count, len(rows), self.height, self.top)
        self.row = min(range(len(lines)), key=lambda i: (abs(lines[i] - line), (lines[i] - line) * (now - line) < 0))

    def values_for(self, package, command):
        return self.values.setdefault((package['package'], command['name']), {})

    def draw(self):
        g, (h, w) = self.g, self.screen.getmaxyx()
        self.screen.erase()
        if h < 12 or w < 50:
            self.put(0, 0, 'Enlarge the terminal (50x12), or press q.')
            return
        rows = self.rows()
        package, command = self.selected(rows)
        # The built line is wrapped, never truncated: it is what runs. Lines that do not fit
        # scroll with PgUp/PgDn, and the separator shows which part is on screen.
        line = invocation(command, self.values_for(package, command)) if command else ''
        parts = [('  ' if i else '$ ') + line[i:i + w - 6] for i in range(0, len(line), w - 6)]
        room = h - 10
        self.cmd_top = max(0, min(self.cmd_top, len(parts) - room))
        shown_line = parts[self.cmd_top:self.cmd_top + room]
        left, bottom = min(34, w // 3), h - 4 - max(len(shown_line), 1)
        count = sum(len(p['commands']) for p in self.packages)
        frame = self.style('dim')
        groups = ', '.join(r[3] for r in rows if r[2] == -1)
        tail = (f'{g["sep"]}filter: {self.word}' if self.word else '') + f'{g["sep"]}? for keys '
        # The group names first: the count, then the keys hint, go when they do not fit.
        for title in (f' astro help{g["sep"]}{count} commands in {groups}{tail}',
                      f' astro help{g["sep"]}{groups}{tail}', f' astro help{g["sep"]}{groups} '):
            if len(title) <= w - 4:
                break
        self.put(0, 0, g['tl'] + g['h'] + g['h'] * (w - 3) + g['tr'], frame)
        self.put(0, 2, title, curses.A_BOLD)
        for y in range(1, h - 2):
            self.put(y, 0, g['v'], frame)
            self.put(y, w - 1, g['v'], frame)
            if y < bottom:
                self.put(y, left + 1, g['v'], frame)
        self.put(bottom, 0, g['lt'] + g['h'] * left + g['bt'] + g['h'] * (w - left - 3) + g['rt'], frame)
        if command:
            self.put(bottom, 2, ' runs ', curses.A_BOLD)
        if len(parts) > room:
            where = f' lines {self.cmd_top + 1}-{self.cmd_top + room} of {len(parts)}, PgUp/PgDn '
            self.put(bottom, w - len(where) - 2, where, curses.A_BOLD)
        self.put(h - 2, 0, g['bl'] + g['h'] * (w - 2) + g['br'], frame)
        self.draw_list(rows, command, left, bottom - 1)
        if self.keys:
            self.draw_keys(left + 3, w - left - 5, bottom - 1)
        elif command:
            self.draw_detail(package, command, left + 3, w - left - 5, bottom - 1)
        elif package:
            self.draw_group(package, left + 3, w - left - 5, bottom - 1)
        if command:
            for y, part in enumerate(shown_line, bottom + 1):
                self.put(y, 2, part, curses.A_BOLD, w - 4)
        self.put(h - 3, 2, self.status, curses.A_BOLD, w - 4)
        x = 1
        for group in HINTS[self.focus]:
            for key, label in group:
                key = g.get(key, key)
                self.put(h - 1, x, key, curses.A_BOLD)
                self.put(h - 1, x + len(key) + 1, label, curses.A_DIM)
                x += len(key) + len(label) + 3
            x += 2                                               # a wider gap between the groups

    def draw_group(self, package, x, width, height):
        """A package's name, summary and command names, with what Enter and Tab do here."""
        index, n = self.here[2] == -3, self.counts.get(package['package'], 0)
        enter = 'Enter goes to it' if index else f'Enter {"unfolds" if self.folded(package) else "folds"} it'
        lines = [(package['package'], curses.A_BOLD)] + [(s, 0) for s in wrap(package['summary'], width)]
        lines += [('', 0), (f'{n} command{"s" * (n != 1)}{self.g["sep"]}{enter}{self.g["sep"]}Tab next group',
                            self.style('dim')), ('', 0)]
        commands = [c for c in package['commands']
                    if (matches(package, c, self.word, prefix=True) if self.word else c['level'] in self.levels)]
        lines += [('  ' * depth + label, 0 if cmd else self.style('dim')) for cmd, depth, label in tree(commands)]
        for y, (line, attr) in enumerate(lines[:height], 1):
            self.put(y, x, line, attr, width)

    def draw_keys(self, x, width, height):
        """Every key and what it does, in the right pane (? shows it, any key closes it)."""
        self.put(1, x, 'Keys', curses.A_BOLD, width)
        key_w = max(len(k) for k, _ in KEYS)
        y = 3
        for key, about in KEYS:
            lines = wrap(about, width - key_w - 2)
            for i, part in enumerate(lines):
                if y > height:
                    return
                if not i:
                    self.put(y, x, key, curses.A_BOLD, width)
                self.put(y, x + key_w + 2, part, 0, width - key_w - 2)
                y += 1

    def draw_list(self, rows, command, width, height):
        """The group index, then each package header (bold, its command count dim, 'folded' when folded)
        and its commands indented by noun; the cursor row marked and bold, in the accent while here."""
        index = next((i for i, r in enumerate(rows) if r is self.here), 0)
        top = max(min(self.top, index, len(rows) - height), index - height + 1, 0)
        if top != self.top:
            # Repaint whole when the list scrolls: curses would scroll the full screen width (the right
            # pane too) and terminals that get those sequences wrong keep stale text.
            self.screen.clearok(True)
        self.top = top
        self.height = height
        here = curses.A_BOLD | (self.style('accent') if self.focus == 'list' else 0)
        for y, row in enumerate(rows[self.top:self.top + height], 1):
            package, cmd, depth, label = row
            chosen = row is self.here
            x = 6 + 2 * depth
            if depth == -2:
                continue
            if depth == -4:
                self.put(y, 2, label, self.style('dim'), width - 1)
                continue
            if depth in (-3, -1):
                x = 4
                attr = here if chosen else (curses.A_BOLD if depth == -1 else 0)
                more = f'  {self.counts.get(package["package"], 0)}'
                more += self.g['more'] if depth == -1 and self.folded(package) else ''   # folded
                self.put(y, x, label, attr, width - x - 1)
                if x + len(label) < width:
                    self.put(y, x + len(label), more, self.style('dim'), width - x - len(label) - 1)
            elif cmd is None:                                   # a noun with no entry of its own
                self.put(y, x, label, self.style('dim'), width - x - 1)
            else:
                self.put(y, x, label, here if chosen else 0, width - x - 1)
            if chosen:
                self.put(y, x - 2, style.mark(True, self.g is UNICODE), curses.A_BOLD)

    def fields(self, package, command, width):
        """[(line segments, field index)] of the param form: per field its name, value and a short hint in
        columns, then its description, dim and indented under it (the focused field's whole, the others'
        first two lines)."""
        g, values, params = self.g, self.values_for(package, command), ask_order(command['params'])
        name_w = min(max(len(p['name']) for p in params), width // 3)
        texts = [self.value_text(package, command, p, values) for p in params]
        hint_w = max(len(field_hint(p, True)) for p in params)
        value_w = max(min(max(len(t) for t in texts), width - name_w - hint_w - 6), 8)
        out = []
        for i, (param, text) in enumerate(zip(params, texts)):
            focused = self.focus == 'params' and i == self.param
            if len(text) > value_w:
                text = text[:value_w - 1] + g['more']
            set_ = is_set(param, values)
            if set_:
                vstyle = curses.A_BOLD
            elif is_required(param) and 'default' not in param:
                vstyle = 0
            else:
                vstyle = curses.A_DIM
            head = [(style.mark(focused, g is UNICODE), curses.A_BOLD),
                    (f'{param["name"][:name_w]:<{name_w}}  ',
                     (curses.A_BOLD | self.style('accent')) if focused else 0),
                    (f'{text:<{value_w}}  ', vstyle), (field_hint(param, focused), curses.A_DIM)]
            out.append((head, i))
            about = wrap(param.get('description', '') or '-', width - 4)
            if not focused and len(about) > 2:
                about = about[:1] + [about[1][:width - 5] + g['more']]
            out.extend(([('    ' + s, curses.A_DIM)], i) for s in about)
        return out

    def value_text(self, package, command, param, values):
        """A field's value as the form shows it (value_text)."""
        key = (package['package'], command['name'], param['name'])
        found = 'detecting…' if key in self.pending else self.detected.get(key)
        return value_text(param, values.get(param['name']), is_set(param, values), found, self.g['dash'])

    def draw_detail(self, package, command, x, width, height):
        """Name and summary, the param form (scrolled to the focus), its notes; once opened, its details."""
        header = [([(command['name'], curses.A_BOLD)], None)] + \
            [([(s, 0)], None) for s in wrap(command['summary'], width)] + [([('', 0)], None)]
        notes = [([(s, 0)], None) for s in wrap(command['notes'], width)]
        opened = self.focus == 'params' or self.opened is command
        technical = ' '.join(filter(None, (command.get('details'), command['ros'] and 'ros: ' + command['ros'])))
        if technical and opened:              # the technical part only once the entry is opened
            notes += [([('', 0)], None)] + [([(s, self.style('dim'))], None) for s in wrap(technical, width)]
        if stacks_note(command):
            notes = [([(s, self.style('dim'))], None) for s in wrap(stacks_note(command), width)] + notes
        if notes:
            notes = [([('', 0)], None)] + notes
        if self.examples or not command['params']:
            examples = command['examples'] or ['(no examples)' if self.examples else '(no parameters: r runs it)']
            body = [([(s, self.style('dim'))], None) for e in examples for s in textwrap.wrap(
                ('$ ' + e) if command['examples'] else e, max(width, 10), subsequent_indent='  ',
                break_on_hyphens=False)]
        else:
            body = self.fields(package, command, width)
        # In the form the fields come first (the notes get what is left); else the notes stay whole.
        room = max(height - len(header) - (0 if self.focus == 'params' else len(notes)), min(len(body), 4))
        start = 0
        if self.focus == 'params' and len(body) > room:
            mine = [i for i, (_, f) in enumerate(body) if f == self.param]
            start = max(0, min(mine[0] - 1, len(body) - room)) if mine[-1] - (mine[0] - 1) < room else mine[0]
        lines = header + body[start:start + room] + notes
        for y, (segments, _) in enumerate(lines[:height], 1):
            cx = x
            for segment, attr in segments:
                self.put(y, cx, segment, attr, x + width - cx)
                cx += len(segment)

    def ask(self, prompt, initial=''):
        """Read one line on the status row; None when cancelled with Esc."""
        h, w = self.screen.getmaxyx()
        text = list(initial)
        curses.curs_set(1)
        while True:
            self.status = prompt + ''.join(text)
            self.draw()
            self.screen.move(h - 3, min(2 + len(self.status), w - 2))
            key = self.screen.get_wch()
            if key in ('\n', '\r', curses.KEY_ENTER):
                break
            if key == '\x1b':
                text = None
                break
            if key in (curses.KEY_BACKSPACE, '\x7f', '\b'):
                text = text[:-1]
            elif isinstance(key, str) and key.isprintable():
                text.append(key)
        curses.curs_set(0)
        self.status = ''
        return None if text is None else ''.join(text)

    def detect(self, package, command):
        """Run each auto field's choices_from once, in the background (the form stays usable and shows
        detecting until it ends): its first line is what auto finds."""
        values = dict(self.values_for(package, command))

        def find(key, param):
            found = param_choices(command, param, values, timeout=10)
            self.detected[key] = found[0][0] if found else ''
            self.pending.discard(key)
        for param in command['params']:
            key = (package['package'], command['name'], param['name'])
            if (shown(param.get('default')) == 'auto' and param.get('choices_from')
                    and key not in self.detected and key not in self.pending):
                self.pending.add(key)
                threading.Thread(target=find, args=(key, param), daemon=True).start()

    def choose(self, package, command, param, values):
        """The picker of a choice field: the unset row (auto, default or not set) first unless the field is
        required, then each choice with its description; the current one marked. A free one also takes a
        typed value (a new name). A param whose choices_from names {other} needs that other set first."""
        free = bool(param.get('free'))
        if param.get('choices_from') and not param.get('choices'):
            by = {p['name'].lstrip('-'): p for p in command['params']}
            first = [n for n in refs(param, command['params'])
                     if not shown(values.get(by[n]['name'], by[n].get('default')), by[n])]
            if first:
                self.status = f'set {", ".join(first)} first: the {param["name"]} choices depend on it'
                return
            self.status = f'listing {param["name"]} ...'
            self.draw()
            self.screen.refresh()
            choices = param_choices(command, param, values)
            self.status = ''
            if not choices and free:
                entered = self.ask(f'{param["name"]} (nothing listed; type one) = ', shown(values.get(param['name'])))
                if entered:
                    values[param['name']] = entered
                return
            if not choices:
                self.status = f'{choices_line(command, param, values)}: no choices'
                return
        else:
            choices = [(str(c), 'default' if shown(c) == shown(param.get('default')) else '')
                       for c in param['choices']]
        rows = list(choices)
        default = shown(param.get('default'), param) if 'default' in param else None
        if not is_required(param) and default not in [v for v, _ in rows]:     # else that row is the default
            found = self.detected.get((package['package'], command['name'], param['name']))
            rows.insert(0, (placeholder(param, found), 'leave it out of the command line'))
        now = shown(values[param['name']], param) if is_set(param, values) else default
        current = next((i for i, (v, _) in enumerate(rows) if v == now), None)
        unset = rows[0][1] == 'leave it out of the command line'
        if current is None and unset and not is_set(param, values):
            current = 0
        h, w = self.screen.getmaxyx()
        x = min(34, w // 3) + 3                                  # the right pane, as drawn
        index = menu(self.screen, 1, x, min(h - 6, len(rows) + 3 + free), w - x - 1,
                     f'Choose {param["name"]} for {command["name"]}', rows, current or 0, self.style('accent'),
                     current, utf=self.g is UNICODE, rule=True, free=free)
        if index is None:
            return
        if isinstance(index, str):                              # a typed new value (free)
            values[param['name']] = index
        elif unset and index == 0:
            values.pop(param['name'], None)
        else:
            values[param['name']] = rows[index][0]

    def edit(self, package, command):
        param, values = ask_order(command['params'])[self.param], self.values_for(package, command)
        current = values.get(param['name'], param.get('default'))
        if param['form'] == 'switch' or param['type'] == 'bool':
            values[param['name']] = shown(current).lower() not in TRUE
        elif param.get('choices') or param.get('choices_from'):
            self.choose(package, command, param, values)
        else:
            entered = self.ask(f'{param["name"]} = ', shown(values.get(param['name'])))
            if entered is None:
                return
            try:
                build(command, dict(values, **{param['name']: entered}))
            except ValueError as error:
                self.status = f'{error}; not set.'  # e.g. "--only: unbalanced quote; not set."
                return
            values[param['name']] = entered

    def run(self):
        """Event loop; return the confirmed command line, or None."""
        while True:
            self.draw()
            package, command = self.selected(self.rows())
            self.screen.timeout(250 if self.pending else -1)   # redraw while detections run
            try:
                key = self.screen.get_wch()
            except curses.error:                # no key within the timeout: draw what was detected
                continue
            finally:
                self.screen.timeout(-1)
            self.status = ''
            got = None if self.keys else self.chords.feed(key)
            if got == PENDING:
                continue
            if self.keys or key == '?':       # ? shows every key; any key closes the list
                self.keys = not self.keys
                continue
            if key == '\x1b' and self.focus == 'list' and self.word:
                self.word, self.row = '', None  # Esc clears the filter first, then quits
                continue
            if key in ('q', '\x1b'):
                if self.focus == 'params':
                    self.focus = 'list'
                    continue
                return None
            if key in (curses.KEY_PPAGE, curses.KEY_NPAGE):   # PgUp/PgDn scroll the command line
                self.cmd_top += 1 if key == curses.KEY_NPAGE else -1  # draw() clamps it
                continue
            if got:
                self.go(*got)
                continue
            if command is None:                # a group row (or nothing listed)
                if key in ('\t', curses.KEY_BTAB):
                    self.next_group(1 if key == '\t' else -1)
                elif package and key in (curses.KEY_RIGHT, 'l', '\n', '\r', curses.KEY_ENTER, ' '):
                    if self.here[2] == -3:       # an index row: go to its group
                        self.go_group(package)
                    else:                        # a header: fold or unfold its group
                        self.collapsed ^= {package['package']}
                elif key == '/':
                    entered = self.ask('/', self.word)
                    if entered is not None:
                        self.word, self.row = entered, None
                continue
            params = ask_order(command['params'])     # the form asks a param after those its choices name
            if self.focus == 'list' and key in ('\t', curses.KEY_BTAB):
                self.next_group(1 if key == '\t' else -1)
            elif self.focus == 'list' and key in (curses.KEY_RIGHT, 'l', '\n', '\r', curses.KEY_ENTER):
                if params:
                    self.focus, self.param, self.examples = 'params', 0, False
                    self.detect(package, command)
                else:
                    self.opened, self.status = command, 'No parameters: r runs it.'
            elif self.focus == 'params' and key == '\t':
                self.param = (self.param + 1) % len(params)
            elif self.focus == 'params' and key == curses.KEY_BTAB:
                self.param = (self.param - 1) % len(params)
            elif self.focus == 'params' and key in (curses.KEY_LEFT, 'h'):
                self.focus = 'list'
            elif self.focus == 'params' and key in ('\n', '\r', curses.KEY_ENTER, ' '):
                self.edit(package, command)
            elif self.focus == 'params' and key in (curses.KEY_DC, curses.KEY_BACKSPACE, '\x7f', 'd'):
                self.values_for(package, command).pop(params[self.param]['name'], None)
            elif key == '/':
                entered = self.ask('/', self.word)
                if entered is not None:
                    self.word, self.row, self.focus = entered, None, 'list'
            elif key == 'x':
                self.examples, self.focus = not self.examples, 'list'
            elif key == 'r':
                values = self.values_for(package, command)
                if missing(command, values):
                    self.status = 'Fill in first: ' + ', '.join(missing(command, values))
                    continue
                self.status = 'Run this command? [y/N] '
                self.draw()
                if self.screen.get_wch() in ('y', 'Y'):
                    return invocation(command, values)
                self.status = 'Not run.'


def execute(line):
    print(f'$ {line}', flush=True)
    out = os.environ.get('ASTRO_HELP_OUT')
    if out:
        Path(out).write_text(line + '\n')
        return 0
    return subprocess.call(['bash', '-ic', line])


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] in (['-h'], ['--help']):
        print(__doc__.split('\n\n')[1])
        return 0
    packages, errors = discover()
    for error in errors:
        print(error, file=sys.stderr)
    levels = LEVELS if '--all' in argv else ('core',)
    more = any(a in ('--more', '-v') for a in argv)
    argv = [a for a in argv if a not in ('--all', '--more', '-v')]
    if '--json' in argv:              # every command (or those matching the words), for scripts and agents
        import json
        query = ' '.join(a for a in argv if not a.startswith('-'))
        stage = plan_stage_of([c for p in packages for c in p['commands']], plan_stages())
        print(json.dumps([{'package': p['package'], 'name': c['name'], 'run': c['run'], 'control': c['control'],
                           'stop': c['stop'], 'summary': c['summary'], 'short': short(c),
                           'stage': stage.get(c['name']), 'level': c['level'], 'host': c['host'],
                           'place': c['place'], 'interactive': c['interactive'],
                           'params': [{k: v for k, v in q.items() if k in ('name', 'type', 'default', 'choices',
                                                                          'required', 'description', 'more')}
                                      for q in c['params']]}
                          for p in packages for c in p['commands'] if not query or matches(p, c, query)]))
        return 0
    if argv[:1] == ['--list'] or argv or more or not (sys.stdin.isatty() and sys.stdout.isatty()):
        query = ' '.join(a for a in argv if a != '--list') or None
        sys.stdout.write(text(packages, query, color=sys.stdout.isatty() and 'NO_COLOR' not in os.environ,
                              levels=levels, more=more))
        if query and not (named(packages, ' '.join(query.split())) or found(packages, query)):
            return 1
        return 0
    locale.setlocale(locale.LC_ALL, '')
    os.environ.setdefault('ESCDELAY', '25')
    line = curses.wrapper(lambda screen: Browser(screen, packages, levels).run())
    return execute(line) if line else 0


if __name__ == '__main__':
    sys.exit(main())
