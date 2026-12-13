"""astro snapshot / astro restore: put a robot computer back exactly as it was.

A snapshot is taken on each robot host, in its own shell, and kept on that host's disk, so a restore needs
no network beyond the ssh to it and no rebuild:

- the workspace the dev container mounts (its source, .git, build and install trees; never bags or logs) as
  one tarball;
- ~/.config (the robot's state files; browser and editor caches left out);
- the locally installed systemd units (/etc/systemd/system/*.service, *.timer, *.path) and which of them
  are enabled;
- the dev container's image, tagged astro-snapshot:ID so a prune never drops it.

The manifest (per-repo commit, branch and dirty count, sizes, image) is printed and saved here under
DATA/snapshots/ID-HOST.json. A restore first snapshots the current state (so it can itself be undone),
then rsyncs the tree back in place (the container's bind mount stays valid), restores the configs, and
puts the units back with sudo -n when it can; otherwise it prints the exact commands.
"""
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path

from . import config, remote

KEEP = '~/.astro-snapshots'
ROBOT_ROLES = ('boat_computer', 'camera_host')

# Runs in the host's own shell. Prints one JSON manifest line prefixed MANIFEST.
TAKE = r'''
set -u
id=$1; keep=$(eval echo "$2"); label=$3
dir="$keep/$id"; mkdir -p "$dir/units" || exit 3
c=$(docker ps -q --filter label=com.docker.compose.service=dev | head -n1)
[ -n "$c" ] || c=$(docker ps -q | head -n1)
ws=''
if [ -n "$c" ]; then
  dest=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$c" | sed -n 's/^ROS_WS=//p' | head -n1)
  ws=$(docker inspect -f '{{range .Mounts}}{{if eq .Type "bind"}}{{.Source}}|{{.Destination}}{{"\n"}}{{end}}{{end}}' "$c" \
       | awk -F'|' -v d="$dest" '$2 == d {print $1; exit}')
  image=$(docker inspect -f '{{.Image}}' "$c"); cname=$(docker inspect -f '{{.Name}}' "$c" | tr -d /)
  docker tag "$image" "astro-snapshot:$id" 2>/dev/null
fi
[ -n "${4:-}" ] && ws=$(eval echo "$4")
[ -d "$ws" ] || for cand in ~/*/; do [ -x "$cand/tools/bin/astro" ] && { ws=${cand%/}; break; }; done
[ -d "$ws" ] || { echo "no workspace found" >&2; exit 4; }
repos=$(cd "$ws" && find . -maxdepth 3 -name .git -not -path './build/*' -not -path './install/*' | sort | while read -r g; do
  r=${g%/.git}; sha=$(git -C "$r" rev-parse HEAD 2>/dev/null); br=$(git -C "$r" rev-parse --abbrev-ref HEAD 2>/dev/null)
  dirty=$(git -C "$r" status --porcelain 2>/dev/null | wc -l)
  printf '{"path":"%s","sha":"%s","branch":"%s","dirty":%s},' "$r" "$sha" "$br" "$dirty"; done)
tar -C "$ws" --exclude=./bags --exclude=./log --exclude='./*.mcap' -czf "$dir/ws.tgz" . 2>"$dir/tar.err"; rc=$?
[ $rc -le 1 ] || { echo "workspace tar failed: $(tail -n2 "$dir/tar.err")" >&2; exit 5; }
tar -C ~ --exclude='.config/google-chrome' --exclude='.config/chromium' --exclude='.config/Code' \
    --exclude='.config/discord' --exclude='*/Cache' --exclude='*/cache' -czf "$dir/config.tgz" .config 2>/dev/null
local=$(find /etc/systemd/system -maxdepth 1 -type f \( -name '*.service' -o -name '*.timer' -o -name '*.path' \) -printf '%f\n' 2>/dev/null)
for u in $local; do cp -a "/etc/systemd/system/$u" "$dir/units/"; done
enabled=$(for u in $local; do [ "$(systemctl is-enabled "$u" 2>/dev/null)" = enabled ] && printf '"%s",' "$u"; done)
printf '%s\n' "$ws" >"$dir/ws.path"
m=$(printf '{"id":"%s","label":"%s","host":"%s","ws":"%s","container":"%s","image":"%s","image_tag":"astro-snapshot:%s","repos":[%s],"enabled_units":[%s],"ws_bytes":%s,"dir":"%s"}' \
  "$id" "$label" "$(cat /etc/hostname)" "$ws" "${cname:-}" "${image:-}" "$id" "${repos%,}" "${enabled%,}" "$(stat -c %s "$dir/ws.tgz")" "$dir")
printf '%s\n' "$m" >"$dir/manifest.json"
echo "MANIFEST $m"
'''

# Runs in the host's own shell: restore snapshot $1 (already safety-snapshotted by the caller).
PUT = r'''
set -u
id=$1; keep=$(eval echo "$2"); dry=$3
dir="$keep/$id"; [ -f "$dir/manifest.json" ] || { echo "no snapshot $id on $(cat /etc/hostname)" >&2; exit 3; }
ws=$(cat "$dir/ws.path")
tmp=$(mktemp -d "$keep/.restore-XXXX"); trap 'rm -rf "$tmp"' EXIT
tar -C "$tmp" -xzf "$dir/ws.tgz" || exit 5
echo "files that would change in $ws:"
rsync -a --delete --dry-run --itemize-changes --exclude=/bags --exclude=/log "$tmp/" "$ws/" | grep -v '^\.' | head -n 40
[ "$dry" = 1 ] && { echo "(dry run: nothing changed)"; exit 0; }
rsync -a --delete --exclude=/bags --exclude=/log "$tmp/" "$ws/" || exit 6
[ -s "$dir/config.tgz" ] && tar -C ~ -xzf "$dir/config.tgz"
now=$(for f in /etc/systemd/system/*.service /etc/systemd/system/*.timer /etc/systemd/system/*.path; do
  [ -f "$f" ] && u=${f##*/} && [ "$(systemctl is-enabled "$u" 2>/dev/null)" = enabled ] && echo "$u"; done)
want=$(python3 -c 'import json,sys; print("\n".join(json.load(open(sys.argv[1]))["enabled_units"]))' "$dir/manifest.json")
cmds=''
ls "$dir/units/"* >/dev/null 2>&1 && cmds="cp -a $dir/units/* /etc/systemd/system/ && systemctl daemon-reload"
for u in $now; do echo "$want" | grep -qx "$u" || cmds="$cmds && systemctl disable --now $u"; done
for u in $want; do cmds="$cmds && systemctl enable --now $u"; done
cmds=${cmds# && }
if [ -n "$cmds" ]; then
  if sudo -n true 2>/dev/null; then sudo sh -c "$cmds" && echo "units restored"; else
    echo "UNITS: run on $(cat /etc/hostname): sudo sh -c '$cmds'"; fi
fi
img=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["image"])' "$dir/manifest.json")
c=$(docker ps -q --filter label=com.docker.compose.service=dev | head -n1)
cur=$( [ -n "$c" ] && docker inspect -f '{{.Image}}' "$c")
[ -n "$img" ] && [ "$img" != "$cur" ] && echo "IMAGE: the container now runs a different image; the snapshot's is tagged astro-snapshot:$id"
[ -n "$c" ] && docker restart "$c" >/dev/null && echo "container restarted"
echo "restored $id into $ws"
'''

LIST = r'''keep=$(eval echo "$1"); for f in "$keep"/*/manifest.json; do [ -f "$f" ] && cat "$f"; done'''


def robot_hosts(robot, names=()):
    """[(name, spec)] of the robot computers: NAMES, else every ssh host with a robot role."""
    hosts = robot.hosts()
    if names:
        return [remote.place(robot, n) for n in names]
    return [(h, s) for h, s in hosts.items() if s.get('ssh', True) and set(s['roles']) & set(ROBOT_ROLES)]


def run(robot, host, spec, script, args, timeout=600):
    argv = remote.host_shell(robot, host, spec, script)
    # host_shell quotes the script for bash -c; positional args follow as $0 placeholder then $1..
    argv[-1] = argv[-1] + ' _ ' + ' '.join(shlex.quote(str(a)) for a in args)
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)


def take(robot, hosts, label='', out=print, ws=''):
    """Snapshot each host in parallel-safe sequence; returns (code, [manifest])."""
    sid = time.strftime('%Y%m%d-%H%M%S') + (f'-{label}' if label else '')
    data = robot.data_root() / 'snapshots'
    data.mkdir(parents=True, exist_ok=True)
    found, code = [], 0
    for host, spec in hosts:
        t0 = time.monotonic()
        try:
            done = run(robot, host, spec, TAKE, [sid, KEEP, label, ws])
        except subprocess.TimeoutExpired:
            out(f'{host:18} FAILED  timed out');  code = 1;  continue
        line = next((l for l in done.stdout.splitlines() if l.startswith('MANIFEST ')), None)
        if done.returncode or not line:
            out(f'{host:18} FAILED  {(done.stderr or done.stdout).strip().splitlines()[-1:] or ["no output"]}')
            code = 1
            continue
        m = json.loads(line[len('MANIFEST '):])
        (data / f'{sid}-{host}.json').write_text(json.dumps(m, indent=1) + '\n')
        dirty = sum(r['dirty'] for r in m['repos'])
        out(f'{host:18} saved   {sid}  {len(m["repos"])} repos ({dirty} uncommitted files)  '
            f'{m["ws_bytes"] / 1e6:.0f} MB  {time.monotonic() - t0:.0f}s  {m["ws"]}')
        found.append(m)
    if found:
        out(f'restore with: astro restore {sid}   (add --dry-run to see what would change)')
    return code, found


def listing(robot, hosts, out=print):
    for host, spec in hosts:
        done = run(robot, host, spec, LIST, [KEEP], timeout=30)
        rows = [json.loads(l) for l in done.stdout.splitlines() if l.strip().startswith('{')]
        out(f'{host}: ' + ('none' if not rows else ''))
        for m in rows:
            out(f'  {m["id"]:28} {len(m["repos"])} repos  {m["ws_bytes"] / 1e6:.0f} MB  {m["ws"]}')
    return 0


def restore(robot, hosts, sid, dry_run=False, out=print):
    code = 0
    if not dry_run:
        out('first, a snapshot of the current state (so this restore can be undone):')
        c, _ = take(robot, hosts, 'before-restore', out)
        if c:
            out('astro restore: could not snapshot the current state; nothing restored')
            return 1
    for host, spec in hosts:
        try:
            done = run(robot, host, spec, PUT, [sid, KEEP, int(dry_run)])
        except subprocess.TimeoutExpired:
            out(f'{host}: timed out');  code = 1;  continue
        out(f'== {host}')
        out((done.stdout + done.stderr).rstrip())
        code = code or done.returncode
    return code


def main(robot, args):
    hosts = robot_hosts(robot, getattr(args, 'host', None) or ())
    if not hosts:
        print('astro: this robot has no boat_computer/camera_host hosts to snapshot', file=sys.stderr)
        return 1
    if args.verb == 'snapshot':
        if args.list:
            return listing(robot, hosts)
        return take(robot, hosts, args.label or '', ws=args.ws or '')[0]
    if not args.id:
        return listing(robot, hosts)
    return restore(robot, hosts, args.id, args.dry_run)
