"""What runs on a stack's computer outside astro. Standalone (no astro imports): stacks.py's look_script sends this
file to `python3 - OWN JSON` there. OWN: the process groups astro started, left out. JSON: {"lines": [run lines],
"launches": {STACK: [PKG/FILE of the launch files that start it]}}. Prints, one per process:

    astro-proc PID ARGS                   a `ros2 launch`, or a process whose arguments hold one of the lines
    astro-prog PID LAUNCH STACKS ARGS     an installed ROS program (PREFIX/lib/PKG/EXE) that is a stack's or lost its
                                          launch. LAUNCH: the live `ros2 launch` above it, `lost` or `-`; STACKS: those
                                          whose launch files name it (`-`: none)
    astro-looked                          the end: without it nothing is known

A program is a stack's when its package and its name both stand as strings in the stack's launch files, the launch
files those include, or the package's modules they import, as installed on this computer. A program under
no launch whose parent is another session's looks lost: `ros2 launch` was killed, which leaves its programs to init.
Programs of other containers (they show with `pid: host`) are left out."""
import ast
import glob
import json
import os
import re
import sys

LAUNCH = re.compile(r'([^ ]+ +)?([^ ]*/)?ros2 +(-[^ ]+ +)*launch ')
LAUNCH_FILE = re.compile(r'[\w.-]*launch[\w.-]*\.(py|xml|ya?ml)')


def read(path):
    try:
        with open(path, 'rb') as handle:
            return handle.read().decode(errors='replace')
    except OSError:                       # ended meanwhile, or another user's
        return ''


def container(proc, pid):
    """The id of the container PID runs in, '' when its cgroup shows none (this one's own may not, nor a host's)."""
    return (re.findall(r'[0-9a-f]{64}', read(f'{proc}/{pid}/cgroup')) or [''])[-1]


def table(proc='/proc'):
    """{pid: (parent, process group, session, argv)} of every process with a command line."""
    out = {}
    for pid in filter(str.isdigit, os.listdir(proc)):
        stat = read(f'{proc}/{pid}/stat').rpartition(')')[2].split()
        argv = read(f'{proc}/{pid}/cmdline').rstrip('\0').split('\0')
        if len(stat) > 3 and argv != ['']:
            out[int(pid)] = (*map(int, stat[1:4]), argv)
    return out


def program(argv):
    """(prefix, package, name) when ARGV runs an installed ROS program, itself or through its interpreter."""
    if re.fullmatch(r'(python|bash|sh)[\d.]*', os.path.basename(argv[0])):
        argv = [a for a in argv[1:] if not a.startswith('-')] or ['']
    found = re.fullmatch(r'(.*)/lib/([^/]+)/([^/]+)', argv[0])
    return found and found.groups()


def installed(roots, package, *inside):
    """Files of PACKAGE under each prefix of ROOTS, merged (PREFIX/...) or not (PREFIX/PKG/...)."""
    out = []
    for root in roots if re.fullmatch(r'\w+', package) else ():
        for base in (root, f'{root}/{package}'):
            out += glob.glob(os.path.join(glob.escape(base), *inside), recursive=True)
    return out


def strings(path):
    """(strings of a launch file or module, [modules it imports])."""
    text = read(path)
    if not path.endswith('.py'):
        return set(re.findall(r'[\w.-]+', text)), []
    try:
        nodes = list(ast.walk(ast.parse(text)))
    except (SyntaxError, ValueError):
        return set(), []
    modules = [a.name for n in nodes if isinstance(n, ast.Import) for a in n.names]
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module and not node.level:
            modules += [node.module] + [f'{node.module}.{a.name}' for a in node.names]
    return {n.value for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)}, modules


def named(launches, roots):
    """Every string of LAUNCHES (PKG/FILE), of the launch files they include and of their package's modules they import."""
    out, seen, todo = set(), set(), [tuple(launch.rsplit('/', 1)) for launch in launches if '/' in launch]
    while todo:
        package, file = todo.pop()
        if (package, file) in seen:
            continue
        seen.add((package, file))
        for path in installed(roots, package, 'share', package, '**', glob.escape(file)):
            found, modules = strings(path)
            for module in modules:
                if module.split('.')[0] == package:
                    for source in installed(roots, package, 'lib', 'python3*', '*-packages', *module.split('.')[:-1],
                                            module.split('.')[-1] + '.py'):
                        found |= strings(source)[0]
            out |= found | {package}
            files = {os.path.basename(s) for s in found if LAUNCH_FILE.fullmatch(os.path.basename(s))}
            todo += [(p, f) for f in files for p in found | {package} if re.fullmatch(r'\w+', p)]
    return out


def prefixes(proc, programs):
    """Where packages are installed: the workspace's install, $AMENT_PREFIX_PATH here and of each program (this shell
    may have no ROS set up), and the prefix each program runs from (beside it, where every package has its own)."""
    out = [os.path.join(os.environ.get('ROS_WS') or os.getcwd(), 'install')]
    out += os.environ.get('AMENT_PREFIX_PATH', '').split(':')
    for pid, (prefix, package, _) in programs.items():
        out += [os.path.dirname(prefix) if os.path.basename(prefix) == package else prefix]
        out += next((v[18:].split(':') for v in read(f'{proc}/{pid}/environ').split('\0')
                     if v.startswith('AMENT_PREFIX_PATH=')), [])
    return [p for p in dict.fromkeys(out) if p and os.path.isdir(p)]


def look(own, lines, launches, proc='/proc'):
    """The lines to print."""
    processes, out, starts = table(proc), [], set()
    outside = {pid: row for pid, row in sorted(processes.items()) if row[1] not in own and pid != os.getpid()}

    def text(argv):
        return ' '.join(' '.join(argv).split('\n'))
    for pid, (*_, argv) in outside.items():
        args = text(argv)
        if LAUNCH.match(args):
            starts.add(pid)
        if pid in starts or 'astro-' not in args and any(line and line in args for line in lines):
            out.append(f'astro-proc {pid} {args}')
    here = container(proc, 'self')
    programs = {pid: found for pid, (*_, argv) in outside.items() for found in [program(argv)]
                if found and container(proc, pid) in ('', here)}
    roots = prefixes(proc, programs) if programs else []
    words = {stack: named(files, roots) for stack, files in launches.items()} if programs else {}
    for pid, (_, package, name) in programs.items():
        parent, _, session, argv = processes[pid]
        whose = [s for s, known in words.items() if package in known and name in known]
        node = next((a[8:] for a in argv if a.startswith('__node:=')), None)
        whose = [s for s in whose if node in words[s]] or whose      # two stacks start this program: by its node's name
        above, launch = parent, '-'
        while above in processes and launch == '-':
            launch, above = (above if above in starts else '-'), processes[above][0]
        if launch == '-' and '--ros-args' in argv and (parent not in processes or parent == 1
                                                       or processes[parent][2] != session):
            launch = 'lost'
        if whose or launch == 'lost':
            out.append(f'astro-prog {pid} {launch} {",".join(whose) or "-"} {text(argv)}')
    return out + ['astro-looked']


if __name__ == '__main__':
    asked = json.loads(sys.argv[2])
    print('\n'.join(look({int(p) for p in sys.argv[1].split()}, asked['lines'], asked['launches'])), flush=True)
