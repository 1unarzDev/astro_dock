#!/usr/bin/env python3
"""Layered device profiles for devices/lib.sh. A profile root (the user's profile set: ASTRO_PROFILES, else
the profiles/ checkout of ASTRO_PROFILES_URL; see hw_profiles_config) holds one directory per profile: NAME/profile.yaml (extends: PARENT, kind: vessel|station, network_env:
PATH, registry: PATH; paths relative to that directory) and one KIND.yaml per device kind. A profile.yaml may
also carry a KIND: mapping, layered over its own directory's KIND.yaml: a vessel keeps its few device facts
(a lidar's MAC, model, rpm) in that one file instead of a one-key KIND.yaml per device. The fleet is
the one profile without `extends` (and without `kind`); every other profile is a member, a vessel or a
station. The fleet's optional topology.yaml (nodes, links) and secrets.keys are not device kinds.

Layers, parent first: mappings merge key by key, lists and scalars replace. A child sets only keys its
parents define, except under a mapping the parent leaves empty ({}) or a key it leaves null (the child
fills those). A child may add a kind. YAML is strict (no duplicate keys, anchors, aliases or merge keys);
errors name FILE:LINE.

The network env holds addresses; who does what is the registry's roles. Each role also reads as a key,
<ROLE>_IP: the addresses of its hosts (registry address, else the STATIC_LEASES reservation of the host's
name), space-separated, so `$TIME_SERVER_IP` follows whichever host has the time_server role. A network
env key of the same name wins.

  profile.py resolve ROOT         load and check every profile, then pick this machine's host and vessel
                                  (shell assignments; see resolve() for the inputs)
  profile.py meta DIR             HW_PROFILE_CHAIN, HW_PROFILE_KINDS, and ASTRO_NETWORK_ENV /
                                  ASTRO_REGISTRY / TETHER_MAP unless already set (shell assignments)
  profile.py kind DIR KIND ENV [REGISTRY]
                                  KIND as HW_* assignments; a set HW_* wins; $KEY reads the
                                  environment, then ENV and the role keys of REGISTRY (default: the
                                  chain's) (an unknown $KEY fails)
  profile.py show DIR [ENV]       the merged profile as YAML; $KEY reads ENV and its role keys only
                                  (default: the profile's own network env; else stays as written), so no
                                  secret shows
  profile.py value ENV REGISTRY KEY  one value of ENV or a role key (fails when neither has KEY)
  profile.py robot WS [--markers]  why this machine is a robot computer, one reason per line (none: not one as
                                  far as the profiles of the checkout WS tell; see robot_host()); --markers:
                                  the words the gateway hook checks (ROBOT_HOSTS, ROBOT_MACS, ROBOT_ADDRS,
                                  ROBOT_NAMES shell assignments)
  profile.py follow DIR [REF] [fresh]
                                  how the profile set checkout DIR follows ASTRO_PROFILES_REF (see
                                  follow(); shell assignments)
  profile.py leases ENV           ENV's STATIC_LEASES (see leases()): MAC HOST ADDRESS per line, MAC lower case
  profile.py roles REGISTRY [HOST]  the registry roles of HOST, else every role it names (its roles: and
                                  the hosts'), one per line
  profile.py hosts REGISTRY ENV [ROLE]
                                  the registry hosts (those with ROLE), one tab-separated line each:
                                  name user address ssh(yes|no) container workspace via roles; '-' for
                                  none, roles space-separated (see hosts())

Kind keys join with '_' under HW_ (upper case, other characters become '_'): devices.rocket.address is
HW_DEVICES_ROCKET_ADDRESS. Lists join with spaces; each mapping also gets HW_<PATH>__KEYS.
"""
import ipaddress
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys

try:
    import yaml
except ImportError:
    # python3 -I (how hw.sh runs this) skips the user's site-packages, which is where an immutable host has
    # PyYAML (pip install --user). Look there too: the user's own files, still not the cwd or the environment.
    import site
    sys.path.append(site.getusersitepackages())
    try:
        import yaml
    except ImportError:
        yaml = None          # `source` needs none; every other command says so (main)
NO_YAML = ('profile.py: PyYAML is missing, so the device profiles cannot load '
           '(install it: python3 -m pip install --user pyyaml).')

KEY = re.compile(r'\$([A-Z][A-Z0-9_]*)')
NAME = re.compile(r'[a-z0-9][a-z0-9_-]*')
META = ('extends', 'kind', 'network_env', 'registry')
ROBOT_KINDS = ('robot', 'vessel')                       # vessel: the old name of robot
KINDS = (*ROBOT_KINDS, 'station')
NOT_KINDS = ('profile', 'topology')
IGNORED_HOSTNAMES = ('local', 'localhost')    # placeholders; prebuild names a dev container after its host
VIRTUAL = re.compile(r'(lo|docker.*|veth.*|br-.*)$')
DT_MODEL = '/proc/device-tree/model'                     # Jetson and other boards: a board computer, never a station


class Error(Exception):
    pass


class Map(dict):
    """A mapping that remembers each key's line."""
    lines = {}
    sections = {}


# libyaml's parser where PyYAML has it: the same documents, several times faster (a loaded robot computer
# took seconds per astro command in the pure-Python one).
SAFE = getattr(yaml, 'CSafeLoader', yaml.SafeLoader) if yaml else object


class Loader(SAFE):
    def map(self, node):
        lines = {}
        for key, _ in node.value:
            if key.tag == 'tag:yaml.org,2002:merge':
                raise Error(f'{self.name}:{key.start_mark.line + 1}: merge keys are not allowed')
            name = self.construct_object(key, deep=True)
            if name in lines:
                raise Error(f'{self.name}:{key.start_mark.line + 1}: duplicate key {name!r}')
            lines[name] = key.start_mark.line + 1
        out = Map(self.construct_mapping(node, deep=True))
        out.lines = lines
        return out


if yaml:
    Loader.add_constructor('tag:yaml.org,2002:map', Loader.map)


def load(path):
    text = path.read_text()
    for event in yaml.parse(text, Loader=SAFE):
        if isinstance(event, yaml.AliasEvent) or getattr(event, 'anchor', None):
            raise Error(f'{path}:{event.start_mark.line + 1}: anchors and aliases are not allowed')
    loader = Loader(text)
    loader.name = str(path)
    try:
        data = loader.get_single_data()
    except yaml.YAMLError as error:
        raise Error(f'{path}: {error}') from None
    finally:
        loader.dispose()
    if data is None:
        return Map()
    if not isinstance(data, Map):
        raise Error(f'{path}:1: expected a mapping')
    return data


def layer(here):
    """One profile's own profile.yaml, checked; paths made absolute (relative to its directory). Its KIND:
    mappings are kept apart, in .sections."""
    file = here / 'profile.yaml'
    data = load(file) if file.exists() else Map()
    sections = {}
    for key in list(data):
        if key not in META:
            if not isinstance(data[key], dict) or not NAME.fullmatch(str(key)) or key in NOT_KINDS:
                raise Error(f'{file}:{data.lines[key]}: unknown key {key!r} (allowed: {", ".join(META)}, '
                            'or a device kind as a mapping)')
            sections[key] = data.pop(key)
        elif not isinstance(data[key], str) or not data[key]:
            raise Error(f'{file}:{data.lines[key]}: {key} must be a non-empty string')
    if 'kind' in data and data['kind'] not in KINDS:
        raise Error(f'{file}:{data.lines["kind"]}: kind must be one of {", ".join(KINDS)}, not {data["kind"]!r}')
    if 'extends' in data and not NAME.fullmatch(data['extends']):
        raise Error(f'{file}:{data.lines["extends"]}: extends must name a profile, not {data["extends"]!r}')
    out = Map(data)
    out.lines, out.sections = data.lines, sections
    for key in ('network_env', 'registry'):
        if key in out:
            out[key] = os.path.normpath(here / out[key])
    return out


def chain(directory):
    """The profile directories, root first, and the merged profile.yaml (the nearest layer naming a path wins)."""
    dirs, meta, seen = [], {'network_env': None, 'registry': None}, []
    here = Path(directory)
    while True:
        here = here.resolve()
        if here in seen:
            raise Error('profile cycle: ' + ' -> '.join(p.name for p in [*seen, here]))
        seen.append(here)
        if not here.is_dir():
            raise Error(f'no profile at {here}')
        data = layer(here)
        dirs.insert(0, here)
        for key in ('network_env', 'registry'):
            if meta[key] is None:
                meta[key] = data.get(key)
        if 'extends' not in data:
            return dirs, meta
        parent = data['extends']
        file = here / 'profile.yaml'
        here = here.parent / parent
        if not here.is_dir():
            raise Error(f'{file}:{data.lines["extends"]}: no profile {parent!r}')


def merge(base, over, file, where=''):
    """over (a child's layer) on base (its parents'), refusing keys the parents do not define."""
    out = Map(base)
    out.lines = {}
    open_map = not base
    for key, value in over.items():
        at = f'{file}:{over.lines[key]}'
        name = where + str(key)
        if key not in base:
            if not open_map:
                raise Error(f'{at}: unknown key {name!r} (not in a parent profile)')
            out[key] = value
        elif base[key] is None or value is None:
            out[key] = value
        elif isinstance(base[key], dict) != isinstance(value, dict):
            raise Error(f'{at}: {name} must be {"a mapping" if isinstance(base[key], dict) else "a value or list"}')
        elif isinstance(value, dict):
            out[key] = merge(base[key], value, file, name + '.')
        else:
            out[key] = value
    return out


def kinds(dirs):
    """Device kinds: every YAML of the chain but profile.yaml, topology.yaml and a layer's own registry,
    and every profile.yaml section."""
    layers = [layer(d) for d in dirs]
    registries = {Path(p).resolve() for p in (data.get('registry') for data in layers) if p}
    return sorted({p.stem for d in dirs for p in d.glob('*.yaml')
                   if p.stem not in NOT_KINDS and p.resolve() not in registries}
                  | {kind for data in layers for kind in data.sections})


def resolve_kind(dirs, kind):
    """KIND merged down the chain: per directory its KIND.yaml, then its profile.yaml section."""
    data, found = Map(), False
    for d in dirs:
        file = d / (kind + '.yaml')
        own = layer(d).sections.get(kind)
        for part, where in ((load(file) if file.exists() else None, file), (own, d / 'profile.yaml')):
            if part is not None:
                data = merge(data, part, where) if found else part
                found = True
    if not found:
        raise Error(f'profile {dirs[-1].name} has no {kind}.yaml')
    return data


def network(path):
    env = {}
    if not path:
        return env
    for line in open(path):
        key, sep, value = line.strip().partition('=')
        if sep and re.fullmatch(r'[A-Z][A-Z0-9_]*', key):
            env[key] = ' '.join(shlex.split(value, comments=True))
    return env


def leases(env):
    """STATIC_LEASES of a network env (MAC=HOST=ADDRESS words): [(mac, host, address)], MACs lower case."""
    return [(mac.lower(), host, address) for mac, host, address in
            (e.split('=') for e in env.get('STATIC_LEASES', '').split() if e.count('=') == 2)]


def hosts(registry, env, local=True):
    """The registry's hosts, defaults: under each: {name: {user, address, ssh, container, workspace, via,
    roles}}. The address: the host's (a literal or a $KEY of env), else its STATIC_LEASES reservation,
    else NAME.local (empty with local=False)."""
    if not registry:
        raise Error('No registry (ASTRO_REGISTRY)')
    data = load(Path(registry))
    defaults, entries = data.get('defaults') or {}, data.get('hosts') or {}
    if not isinstance(defaults, dict) or not isinstance(entries, dict):
        raise Error(f'{registry}: defaults and hosts must be mappings')
    leased = {host: address for _, host, address in leases(env)}
    out = {}
    for name, spec in entries.items():
        if not isinstance(spec or {}, dict):
            raise Error(f'{registry}:{getattr(entries, "lines", {}).get(name, 1)}: hosts.{name} must be a mapping')
        spec = {**defaults, **(spec or {})}
        address = str(spec.get('address') or '')
        address = env.get(address[1:], '') if address.startswith('$') else address
        out[name] = {'user': str(spec.get('user') or ''),
                     'address': address or leased.get(name) or (f'{name}.local' if local else ''),
                     'ssh': bool(spec.get('ssh', True)),
                     'container': str(spec.get('container') or ''), 'workspace': str(spec.get('workspace') or ''),
                     'via': str(spec.get('via') or ''), 'roles': [str(r) for r in spec.get('roles') or []]}
    return out


def role_keys(registry, env):
    """{<ROLE>_IP: its hosts' addresses} from a registry over a network env (see the module doc)."""
    out = {}
    for spec in (hosts(registry, env, local=False) if registry else {}).values():
        address = spec['address']
        if not address:
            continue
        for role in spec['roles']:
            key = re.sub(r'[^A-Z0-9]', '_', str(role).upper()) + '_IP'
            if address not in out.setdefault(key, []):
                out[key].append(address)
    return {key: ' '.join(addresses) for key, addresses in out.items()}


def network_view(path, registry):
    """A network env with its role keys (the env's own keys win); a missing registry has none."""
    env = network(path)
    return {**role_keys(registry if registry and Path(registry).is_file() else '', env), **env}


def expander(env, source, strict=True):
    def expand(text, where):
        def one(match):
            if match.group(1) not in env:
                if not strict:
                    return match.group(0)
                raise Error(f'{where}: ${match.group(1)} is not set in {source or "the environment (no network env)"}')
            return env[match.group(1)]
        return KEY.sub(one, text)
    return expand


def assignments(data, expand, kind):
    out = []

    def emit(name, value):
        out.append('[[ -v %s ]] || %s=%s' % (name, name, shlex.quote(value)))

    def walk(name, value, where):
        if isinstance(value, dict):
            emit(name + '__KEYS', ' '.join(str(k) for k in value))
            for key, item in value.items():
                walk(name + '_' + re.sub(r'[^A-Z0-9]', '_', str(key).upper()), item, '%s.%s' % (where, key))
        elif isinstance(value, list):
            emit(name, ' '.join(expand(str(v), where) for v in value))
        elif value is None:
            emit(name, '')
        else:
            emit(name, expand(str(value).lower() if isinstance(value, bool) else str(value), where))

    walk('HW', data, kind + '.yaml')
    return out


def expanded(value, expand, where):
    if isinstance(value, dict):
        return {k: expanded(v, expand, f'{where}.{k}') for k, v in value.items()}
    if isinstance(value, list):
        return [expanded(v, expand, where) for v in value]
    return expand(value, where) if isinstance(value, str) else value


class Root:
    """Every profile under a root, loaded and checked: one broken file fails every command."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.profiles = {}
        for d in sorted(self.root.iterdir()):
            if d.is_dir() and (d / 'profile.yaml').exists():
                if not NAME.fullmatch(d.name):
                    raise Error(f'{d}: a profile name is lower case letters, digits, _ and -')
                self.profiles[d.name] = layer(d)
        fleets = [n for n, data in self.profiles.items() if 'extends' not in data]
        if len(fleets) != 1:
            raise Error(f'{self.root}: expected one fleet profile (the one without extends), found '
                        + (' '.join(fleets) or 'none'))
        self.fleet = fleets[0]
        if 'kind' in self.profiles[self.fleet]:
            data = self.profiles[self.fleet]
            raise Error(f'{self.root / self.fleet}/profile.yaml:{data.lines["kind"]}: the fleet has no kind')
        self.members, self.chains, self.hosts, self.envs = {}, {}, {}, {}
        for name, data in self.profiles.items():
            dirs, meta = chain(self.root / name)
            if name != self.fleet:
                if 'kind' not in data:
                    raise Error(f'{self.root / name}/profile.yaml:1: a member needs kind: {" or ".join(KINDS)}')
                self.members[name] = data['kind']
            for kind in kinds(dirs):
                resolve_kind(dirs, kind)
            for key in ('network_env', 'registry'):
                if meta[key] and not Path(meta[key]).is_file():
                    raise Error(f'{self.root / name}/profile.yaml: {key} {meta[key]} does not exist')
            self.chains[name] = (dirs, meta)
            self.envs[name] = network(meta['network_env']) if meta['network_env'] else {}
            if data.get('registry'):                 # hosts belong to the member whose own file names the registry
                self.hosts[name] = hosts(data['registry'], self.envs[name], local=False)
        self.topology()

    def topology(self):
        file = self.root / self.fleet / 'topology.yaml'
        self.links = []
        if not file.exists():
            return
        data = load(file)
        nodes = data.get('nodes') or Map()
        if not isinstance(nodes, dict) or dict(nodes) != self.members:
            raise Error(f'{file}:{data.lines.get("nodes", 1)}: nodes must list every member and its kind: '
                        + ', '.join(f'{n}: {k}' for n, k in self.members.items()))
        for i, link in enumerate(data.get('links') or []):
            where = f'{file}:{data.lines.get("links", 1)}: links[{i}]'
            ends = link.get('between') if isinstance(link, dict) else None
            if not isinstance(ends, list) or len(ends) != 2 or any(e not in self.members for e in ends):
                raise Error(f'{where}: between must name two members')
            via = link.get('via')
            if via is not None:
                member, _, kind = str(via).partition('.')
                if member not in self.members or kind not in kinds(self.chains[member][0]):
                    raise Error(f'{where}: via {via!r} must be MEMBER.KIND of an existing member and kind')

        self.links = [link['between'] for link in data.get('links') or []]

    def leases(self, member):
        """STATIC_LEASES of a member's network env: {hostname: mac}."""
        return {host: mac for mac, host, _ in leases(self.envs[member])}

    def roles(self, host):
        """A host's registry roles, over every registry that lists it."""
        out = []
        for listed in self.hosts.values():
            for role in listed[host]['roles'] if host in listed else []:
                out += [] if role in out else [role]
        return out

    def boat_addresses(self, member):
        """Addresses a boat computer holds on a member's LAN: {address: host}, from its STATIC_LEASES
        reservations and the registry addresses ($KEY or literal) of its hosts without the operator role."""
        out = {address: host for _, host, address in leases(self.envs[member])}
        for name, spec in (self.hosts.get(member) or {}).items():
            if 'operator' not in spec['roles'] and spec['address']:
                out.setdefault(spec['address'], name)
        return out

    def station(self, vessel):
        """The fleet's station member a control station resolves to: the only one, else the only one
        linked to the vessel in topology.yaml. None when the fleet has none."""
        stations = [n for n, k in self.members.items() if k == 'station']
        if len(stations) > 1:
            linked = [s for s in stations if any(s in ends and vessel in ends for ends in self.links)]
            if len(linked) != 1:
                raise Error(f'this machine is a control station, but the fleet has several station members '
                            f'({" ".join(stations)}) and no single one is linked to '
                            f'{vessel or "a robot (none resolved; pass --robot)"} in {self.fleet}/topology.yaml')
            stations = linked
        return stations[0] if stations else ''


def local_macs(sysfs):
    """Permanent (addr_assign_type 0) MACs of physical-looking interfaces: {mac: interface}."""
    out = {}
    base = Path(sysfs)
    for nic in sorted(base.iterdir()) if base.is_dir() else []:
        try:
            if VIRTUAL.match(nic.name) or (nic / 'addr_assign_type').read_text().strip() != '0':
                continue
            mac = (nic / 'address').read_text().strip().lower()
        except OSError:
            continue
        if mac and mac != '00:00:00:00:00:00':
            out[mac] = nic.name
    return out


def local_addrs():
    """This machine's IPv4 interface addresses: HW_ADDRS (tests: "ADDR/PREFIX ..."), else `ip -o -4 addr`."""
    if 'HW_ADDRS' in os.environ:
        words = os.environ['HW_ADDRS'].split()
    else:
        try:
            run = subprocess.run(['ip', '-o', '-4', 'addr', 'show'], capture_output=True, text=True, timeout=5)
            words = [line.split()[3] for line in run.stdout.splitlines() if len(line.split()) > 3]
        except (OSError, subprocess.SubprocessError):
            words = []
    out = []
    for word in words:
        try:
            address = ipaddress.ip_interface(word).ip
        except ValueError:
            continue
        if address.version == 4 and not address.is_loopback and address not in out:
            out.append(address)
    return out


def boat_lan(root, vessels, addrs):
    """[(vessel, address, subnet)] for each local address inside a vessel's LAN_SUBNET."""
    out = []
    for vessel in vessels:
        try:
            subnet = ipaddress.ip_network(root.envs[vessel].get('LAN_SUBNET', ''), strict=False)
        except ValueError:
            continue
        out += [(vessel, a, subnet) for a in addrs if a in subnet]
    return out


SOURCE_KEYS = ('ASTRO_PROFILES', 'ASTRO_PROFILES_URL', 'ASTRO_PROFILES_REF')


def markers(root):
    """How a robot computer knows itself, from a loaded Root: {'leases': {mac: name}, 'leased': names with a
    reservation, 'hosts': registry hosts, 'addresses': {address: host}, 'robots': robot member names}; hosts
    with the operator role left out (those are stations)."""
    def operator(name):
        return 'operator' in root.roles(name)
    out = {'leases': {}, 'leased': [], 'hosts': [], 'addresses': {},
           'robots': [n for n, k in root.members.items() if k in ROBOT_KINDS]}
    for member in root.envs:
        for name, mac in root.leases(member).items():
            if not operator(name):
                out['leases'].setdefault(mac, name)
                out['leased'] += [] if name in out['leased'] else [name]
        for address, name in root.boat_addresses(member).items():
            out['addresses'].setdefault(address, name)
    for listed in root.hosts.values():
        out['hosts'] += [h for h in listed if not operator(h) and h not in out['hosts']]
    return out


def markers_unloaded(root):
    """markers() of a profile set that does not load (no PyYAML, a broken file): what can be read without YAML,
    so the robot check still recognises a boat computer by its reservation or its robot's name. No registry
    hosts: those need YAML."""
    out = {'leases': {}, 'leased': [], 'hosts': [], 'addresses': {}, 'robots': []}
    for profile in sorted(Path(root).glob('*/profile.yaml')) if root else []:
        try:
            text = profile.read_text()
        except OSError:
            continue
        if re.search(r'^kind:\s*(%s)\b' % '|'.join(ROBOT_KINDS), text, re.M):
            out['robots'].append(profile.parent.name)
        found = re.search(r'^network_env:\s*([^\s#]+)', text, re.M)
        try:
            env = network(str(profile.parent / found.group(1))) if found else {}
        except (OSError, ValueError):
            continue
        for mac, name, address in leases(env):
            out['leases'].setdefault(mac, name)
            out['leased'] += [] if name in out['leased'] else [name]
            out['addresses'].setdefault(address, name)
    return out


def boat_reasons(marks, hostname, macs, addrs, model=None):
    """Why this machine (HOSTNAME, local MACS and ADDRS) is a boat computer by MARKS (markers()), plus a
    device-tree model (HW_DT_MODEL, tests): the board computers have one, laptops do not. [] when none."""
    out = []
    model = Path(model or os.environ.get('HW_DT_MODEL', DT_MODEL))
    if model.exists():
        out.append(f'device-tree model {model}')
    for mac, name in marks['leases'].items():
        if mac in macs:
            out.append(f'MAC {mac} is leased to {name}')
    if hostname in marks['leased']:
        out.append(f'hostname {hostname} has a lease')
    if hostname in marks['hosts']:
        out.append(f'hostname {hostname} is a registry host without the operator role')
    for address, name in marks['addresses'].items():
        if any(str(a) == address for a in addrs):
            out.append(f'address {address} belongs to {name}')
    return list(dict.fromkeys(out))


def robot_host(ws, env=None):
    """(reasons, marks): why this machine is a robot computer ([] when nothing says so), the one check before
    anything only the operator station may do (station take, setup's gateway and operator time stages). The
    boat-computer markers of resolve(), plus --host/ASTRO_HOST naming such a host and a hostname with a robot's
    name as one of its words (a-spare for robot a). Fail safe: a profile set that does not load still counts
    by what is readable without YAML (markers_unloaded); generic mode has the device-tree model only."""
    env = os.environ if env is None else env
    try:
        root = profiles_root(ws, env)
    except Error:
        root = None
    marks = markers_unloaded(None)
    if root:
        try:
            if yaml is None:
                raise Error(NO_YAML)
            marks = markers(Root(root))
        except Exception:                                         # unsure: read what needs no YAML
            marks = markers_unloaded(root)
    hostname = env.get('HW_HOSTNAME') or socket.gethostname().split('.')[0]
    out = boat_reasons(marks, hostname, local_macs(env.get('HW_SYSFS_NET', '/sys/class/net')), local_addrs(),
                       env.get('HW_DT_MODEL'))
    named = env.get('ASTRO_HOST', '')
    if named and named != hostname and named in marks['hosts'] + marks['leased']:
        out.append(f'--host/ASTRO_HOST {named} is a robot computer')
    words = re.split(r'[-_.]', hostname.lower())
    out += [f'hostname {hostname} names robot {r}' for r in marks['robots'] if r.lower() in words]
    return list(dict.fromkeys(out)), marks


def source(env=None):
    """The profile set's source, the one reading of it (hw.sh and astro): {HW_PROFILES_CONFIG: the file,
    KEY: value} for the SOURCE_KEYS the file sets (ASTRO_PROFILES_CONFIG, default ~/.config/astro/profiles.env;
    KEY=value lines, quotes and CRLF stripped). A variable already set in ENV, even empty, wins."""
    env = os.environ if env is None else env
    conf = env.get('ASTRO_PROFILES_CONFIG') or str(
        Path(env.get('XDG_CONFIG_HOME') or Path(env.get('HOME') or Path.home()) / '.config') / 'astro/profiles.env')
    out = {'HW_PROFILES_CONFIG': conf}
    try:
        lines = Path(conf).read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        key, sep, value = line.rstrip('\r').partition('=')
        if sep and key in SOURCE_KEYS and key not in env:
            match = re.fullmatch(r'"(.*)"|\'(.*)\'', value)
            out[key] = next(g for g in match.groups() if g is not None) if match else value
    return out


def follow(path, ref='', fresh=False):
    """How the profile set checkout at PATH follows ASTRO_PROFILES_REF REF, the one rule (hw.sh and astro
    update): {'branch': the origin branch it follows, 'pin': the commit it stays at (one of the two is
    empty), 'target': the commit it belongs at as last fetched ('' when unknown), 'stale': a stale pin's note}.
    No REF: the remote's default branch (origin/HEAD). A REF naming an origin branch follows it; any other
    (a commit or tag) pins. A pin is stale once the checkout has left it for a local branch tracking an origin
    branch (someone checked out and pulled it): that branch is followed instead, with a note, until profile
    sync records it. FRESH (a clone, or a REF just given): the pin holds as given."""
    def git(*args):
        run = subprocess.run(['git', '-C', str(path), *args], capture_output=True, text=True)
        return run.stdout.strip() if run.returncode == 0 else ''
    out = {'branch': '', 'pin': '', 'target': '', 'stale': ''}
    if not ref:
        out['branch'] = git('symbolic-ref', '-q', '--short', 'refs/remotes/origin/HEAD').partition('/')[2]
    elif git('rev-parse', '-q', '--verify', f'refs/remotes/origin/{ref}^{{commit}}'):
        out['branch'] = ref
    else:
        out['pin'] = git('rev-parse', '-q', '--verify', f'{ref}^{{commit}}')
        upstream = git('rev-parse', '-q', '--abbrev-ref', '--symbolic-full-name', '@{upstream}')
        local = git('symbolic-ref', '-q', '--short', 'HEAD')
        if not fresh and local and upstream.startswith('origin/') and out['pin'] != git('rev-parse', 'HEAD'):
            out.update(branch=upstream.partition('/')[2], pin='',
                       stale=f'ASTRO_PROFILES_REF={ref[:7]} is stale: the checkout is on {local}, so it follows '
                             f'origin/{upstream.partition("/")[2]} (profile sync records that)')
    if out['branch']:
        out['target'] = git('rev-parse', '-q', '--verify', f'refs/remotes/origin/{out["branch"]}^{{commit}}')
    else:
        out['target'] = out['pin']
    return out


def profiles_root(ws, env=None):
    """The profile set: ASTRO_PROFILES (a directory), else WS/profiles once it holds a profile, else None
    (generic mode)."""
    env = os.environ if env is None else env
    found = source(env)
    root = env.get('ASTRO_PROFILES', found.get('ASTRO_PROFILES', ''))
    if root:
        if not Path(root).expanduser().is_dir():
            raise Error(f'ASTRO_PROFILES={root} is not a directory')
        return Path(root).expanduser()
    local = Path(ws) / 'profiles'
    return local if any(local.glob('*/profile.yaml')) else None


def selected(env=None):
    """(robot name, how it was chosen) from the environment: ASTRO_ROBOT, else ASTRO_VESSEL (its old name);
    ('', '') when neither names one."""
    env = os.environ if env is None else env
    for var, how in (('ASTRO_ROBOT', '--robot/ASTRO_ROBOT'), ('ASTRO_VESSEL', '--vessel/ASTRO_VESSEL')):
        if env.get(var):
            return env[var], how
    return '', ''


def resolve(root_path):
    """Inputs (environment): ASTRO_HOST, ASTRO_ROBOT (ASTRO_VESSEL, its old name) (overrides); HW_HOSTNAME, HW_SYSFS_NET, HW_ADDRS and
    HW_DT_MODEL (tests: the hostname, /sys/class/net, the IPv4 addresses, /proc/device-tree/model).

    Host: --host, else the registry host named like the hostname or whose STATIC_LEASES MAC is a local
    permanent MAC. A host with the operator role is a control station (HW_SELF_MEMBER: the fleet's station
    member). Any other machine joins as a generic control station (roles: operator) by --host NAME, or by
    an address inside exactly one vessel's LAN_SUBNET (that vessel). A boat computer (a device-tree
    model, a leased MAC or hostname of a non-operator host, a reserved or registry boat address) never
    joins as a station."""
    root = Root(root_path)
    out = {'HW_PROFILES_ROOT': str(root.root), 'HW_FLEET': root.fleet,
           'HW_MEMBERS': ' '.join(f'{n}:{k}' for n, k in root.members.items())}
    hostname = os.environ.get('HW_HOSTNAME') or socket.gethostname().split('.')[0]
    macs = local_macs(os.environ.get('HW_SYSFS_NET', '/sys/class/net'))
    addrs = local_addrs()
    vessels = [n for n, k in root.members.items() if k in ROBOT_KINDS]
    owners = {}                                                  # host -> members listing it
    for member, listed in root.hosts.items():
        for host in listed:
            owners.setdefault(host, []).append(member)

    boat = boat_reasons(markers(root), hostname, macs, addrs)    # why this machine is a boat computer
    vessel, chosen = selected()
    if vessel and root.members.get(vessel) not in ROBOT_KINDS:
        raise Error(f'{chosen} {vessel}: not a robot (robots: {" ".join(vessels)})')
    lan = [] if boat else boat_lan(root, [vessel] if vessel else vessels, addrs)
    lan_vessels = sorted({v for v, _, _ in lan})

    host, how, generic = os.environ.get('ASTRO_HOST', ''), '', False
    if host:
        how = '--host/ASTRO_HOST'
        if host not in owners:
            if boat:
                raise Error(f'ASTRO_HOST/--host {host}: no registry lists it, and this machine is a boat computer '
                            f'({"; ".join(boat)}), so it cannot join as a control station '
                            f'(hosts: {" ".join(sorted(owners))})')
            generic, how = True, '--host/ASTRO_HOST; no registry lists it: a generic control station'
    else:
        found = {}
        if hostname not in IGNORED_HOSTNAMES and hostname in owners:
            found[hostname] = f'hostname {hostname}'
        for member in root.hosts:
            for name, mac in root.leases(member).items():
                if mac in macs and name in owners:
                    found.setdefault(name, f'MAC {mac} ({macs[mac]})')
        if len(found) > 1:
            raise Error('this machine matches more than one host: '
                        + ', '.join(f'{h} by {w}' for h, w in sorted(found.items())) + '; pass --host')
        if found:
            host, how = next(iter(found.items()))
        elif len(lan_vessels) == 1:                             # an unlisted laptop on one boat LAN
            _, address, subnet = lan[0]
            host, how, generic = hostname, f'boat LAN {address} in {subnet}: a generic control station', True
    checked = (f'hostname {hostname}; MACs checked: {" ".join(sorted(macs)) or "none"}; '
               f'addresses: {" ".join(map(str, addrs)) or "none"}')
    if not how:
        how = f'no match: {checked}'
        if boat:
            how += f'; a boat computer ({"; ".join(boat)}), never a control station'
        elif len(lan_vessels) > 1:
            how += f'; on the LAN of several robots ({" ".join(lan_vessels)}): pass --robot'
    roles = ['operator'] if generic else root.roles(host)
    out.update(ASTRO_HOST=host, HW_SELF_HOW=how, HW_SELF_ROLES=' '.join(roles))

    scope_how, scope_error = '', ''
    if vessel:
        scope_how = chosen
    elif host:
        listed = [m for m in owners.get(host, []) if root.members.get(m) in ROBOT_KINDS]
        on_lan = [v for v in listed if v in lan_vessels] if len(listed) > 1 else []
        if len(on_lan) == 1:                                    # a host of several vessels, on one's LAN
            vessel, scope_how = on_lan[0], f'registry of {on_lan[0]} lists {host}; on its boat LAN'
        elif len(listed) > 1:
            raise Error(f'{host} is on robots {" ".join(listed)}; pass --robot')
        elif listed:
            vessel, scope_how = listed[0], f'registry of {listed[0]} lists {host}'
        elif generic and len(lan_vessels) == 1:
            _, address, subnet = lan[0]
            vessel, scope_how = lan_vessels[0], f'boat LAN {address} in {subnet}'
    if not vessel:
        scope_error = f'No robot for this machine ({checked}; members: {out["HW_MEMBERS"]}); pass --robot'
    out['HW_SELF_MEMBER'] = root.station(vessel) if 'operator' in roles and not boat else ''
    dirs, meta = root.chains[vessel or root.fleet]
    out.update(ASTRO_ROBOT=vessel, ASTRO_VESSEL=vessel, HW_SCOPE_HOW=scope_how, HW_SCOPE_ERROR=scope_error,
               HW_PROFILE=str(dirs[-1]), HW_PROFILE_CHAIN=' '.join(d.name for d in dirs),
               HW_PROFILE_KINDS=' '.join(kinds(dirs)))
    lines = ['%s=%s' % (k, shlex.quote(v)) for k, v in out.items()]
    for key, var in (('network_env', 'ASTRO_NETWORK_ENV'), ('registry', 'ASTRO_REGISTRY')):
        value = (meta[key] or '') if vessel else ''
        lines.append('[[ -n ${%s:-} ]] || %s=%s' % (var, var, shlex.quote(value)))
    lines.append('[[ -n ${TETHER_MAP:-} ]] || TETHER_MAP=%s' % shlex.quote(pin_map(dirs) if vessel else ''))
    return lines


def pin_map(dirs):
    """TETHER_MAP: every chain directory's pins.yaml, root first, ':'-separated. A missing file is an empty
    layer whose boards/ still counts, so a fleet's board files need no fleet pins.yaml."""
    return ':'.join(str(d / 'pins.yaml') for d in dirs)


def main(command, *args):
    if command == 'source':                  # hw_profiles_config: assignments; a variable set in bash wins
        for key, value in source().items():
            guard = '' if key == 'HW_PROFILES_CONFIG' else f'[[ -v {key} ]] || '
            print(f'{guard}{key}={shlex.quote(value)}')
        return
    if command == 'root':
        print(profiles_root(args[0]) or '')
        return
    if command == 'robot':                   # hw_robot_guard, setup's gateway hook: works without PyYAML
        reasons, marks = robot_host(args[0])
        if args[1:] == ('--markers',):        # shell words the gateway hook checks with no Python or profiles
            print('ROBOT_HOSTS=%s' % shlex.quote(' '.join(marks['hosts'] + [n for n in marks['leased']
                                                                          if n not in marks['hosts']])))
            print('ROBOT_MACS=%s' % shlex.quote(' '.join(marks['leases'])))
            print('ROBOT_ADDRS=%s' % shlex.quote(' '.join(marks['addresses'])))
            print('ROBOT_NAMES=%s' % shlex.quote(' '.join(r.lower() for r in marks['robots'])))
        elif reasons:
            print('\n'.join(reasons))
        return
    if command == 'follow':                  # hw_profiles_follow
        path, ref, fresh = (list(args) + ['', ''])[:3]
        for key, value in follow(path, ref, fresh == 'fresh').items():
            print(f'HW_PROFILES_{key.upper()}={shlex.quote(value)}')
        return
    if yaml is None:
        sys.exit(NO_YAML)
    if command == 'resolve':
        print('\n'.join(resolve(args[0])))
    elif command == 'meta':
        dirs, meta = chain(args[0])
        print('HW_PROFILE_CHAIN=%s' % shlex.quote(' '.join(d.name for d in dirs)))
        print('HW_PROFILE_KINDS=%s' % shlex.quote(' '.join(kinds(dirs))))
        for key, var in (('network_env', 'ASTRO_NETWORK_ENV'), ('registry', 'ASTRO_REGISTRY')):
            print('[[ -n ${%s:-} ]] || %s=%s' % (var, var, shlex.quote(meta[key] or '')))
        print('[[ -n ${TETHER_MAP:-} ]] || TETHER_MAP=%s' % shlex.quote(pin_map(dirs)))
    elif command == 'kind':
        directory, kind, env_path, *registry = args
        dirs, meta = chain(directory)
        registry = (registry or [''])[0] or meta['registry']
        expand = expander({**network_view(env_path, registry), **os.environ}, env_path)
        print('\n'.join(assignments(resolve_kind(dirs, kind), expand, kind)))
    elif command == 'value':
        env_path, registry, key = args
        view = network_view(env_path, registry)
        if key not in view:
            raise Error(f'{key} is not a key of {env_path} or a registry role (<ROLE>_IP)')
        print(view[key])
    elif command == 'show':
        dirs, meta = chain(args[0])
        env_path = args[1] if len(args) > 1 else (meta['network_env'] or '')
        expand = expander(network_view(env_path, meta['registry']), env_path, strict=False)
        shown = {'profile': ' -> '.join(d.name for d in dirs), 'network_env': meta['network_env'],
                 'registry': meta['registry']}
        for kind in kinds(dirs):
            shown[kind] = expanded(dict(resolve_kind(dirs, kind)), expand, kind)
        print(yaml.safe_dump(shown, sort_keys=False, default_flow_style=False, width=110).rstrip())
    elif command == 'leases':
        print('\n'.join(' '.join(lease) for lease in leases(network(args[0]))))
    elif command == 'roles':
        registry, *host = args
        listed = hosts(registry, {})
        if host:
            print('\n'.join(listed.get(host[0], {}).get('roles', [])))
        else:
            out = [str(r) for r in load(Path(registry)).get('roles') or {}]
            print('\n'.join(dict.fromkeys(out + [r for spec in listed.values() for r in spec['roles']])))
    elif command == 'hosts':
        registry, env_path, *role = args
        for name, spec in hosts(registry, network(env_path)).items():
            if not role or role[0] in spec['roles']:
                fields = [name, spec['user'], spec['address'], 'yes' if spec['ssh'] else 'no', spec['container'],
                          spec['workspace'], spec['via'], ' '.join(spec['roles'])]
                print('\t'.join(f or '-' for f in fields))
    else:
        raise Error('usage: profile.py follow|resolve|meta|kind|value|show|leases|roles|hosts ...')


if __name__ == '__main__':
    try:
        main(*sys.argv[1:])
    except (Error, OSError, TypeError, ValueError) as error:
        sys.exit(str(error))
