"""hw.sh hot and station take (devices/field.sh, field.py) against the fixture fleet: pure logic,
a dummy station in user network and UTS namespaces (random hostname and interface names; this machine's
network is never touched), and hot end to end with ssh standing in for scratch "hosts" on this disk."""
import os
from pathlib import Path
import random
import shutil
import string
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ROOT / 'tests/data/profiles'                 # vessel a: LAN 10.0.1.0/24, boat hosts a-pc a-cam
sys.path.insert(0, str(ROOT / 'devices'))
import field  # noqa: E402

GIT_ENV = {'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_AUTHOR_NAME': 't',
           'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}
ADDR = ('2: wlx0    inet 172.20.0.5/16 brd 172.20.255.255 scope global wlx0\\ valid_lft forever\n'
        '3: enx9    inet 10.0.1.104/24 brd 10.0.1.255 scope global enx9\\ valid_lft forever\n'
        '3: enx9    inet 10.0.1.2/24 scope global secondary enx9\\ valid_lft forever')
ROUTE = 'default via 172.20.0.1 dev wlx0 proto dhcp metric 600'

# Runs each ssh call on a scratch "host": HOME is FAKE_ROOT/<target>; docker exec is only logged.
EXEC_SSH = r'''#!/usr/bin/env bash
while [[ $1 == -* ]]; do shift 2; done
target=$1; shift
echo "== $target $*" >> "$FAKE_SSH_LOG"
export HOME=$FAKE_ROOT/$target; mkdir -p "$HOME"; cd "$HOME" || exit 1
unset XDG_STATE_HOME XDG_CONFIG_HOME
if [[ $1 == docker ]]; then { echo "-- $*"; cat; } >> "$FAKE_SSH_LOG"; exit 0; fi
exec bash -c "$*"
'''
# hot's ssh: as EXEC_SSH, and a FAKE_FAR destination answers only through a jump (ProxyCommand's last word).
HOT_SSH = r'''#!/usr/bin/env bash
jump=-
while [[ $1 == -* ]]; do [[ $2 != ProxyCommand=* ]] || jump=${2##* }; shift 2; done
target=$1; shift
echo "== $target via $jump $*" >> "$FAKE_SSH_LOG"
for far in $FAKE_FAR; do [[ ($jump == - && $target == "$far") || $jump == "$far" ]] && exit 255; done
export HOME=$FAKE_ROOT/$target; mkdir -p "$HOME"; cd "$HOME" || exit 1
unset XDG_STATE_HOME XDG_CONFIG_HOME
if [[ $1 == docker ]]; then { echo "-- $*"; cat; } >> "$FAKE_SSH_LOG"; exit 0; fi
exec bash -c "$*"
'''
FAKE_DOCKER = '''#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_SSH_LOG"
case $1 in ps) [[ $* != *"name=^$ASTRO_CONTAINER\$"* ]] || echo c0ffee ;; exec) cat >/dev/null ;; esac
'''
FAKE_SYSTEMCTL = '''#!/usr/bin/env bash
echo "systemctl $*" >> "$FAKE_SSH_LOG"
[[ $2 != is-active ]] || echo active
'''
FAKE_SETUP = '''#!/usr/bin/env bash
echo "setup $* ASTRO_NTP_ALLOW=$ASTRO_NTP_ALLOW" >> "$FAKE_SSH_LOG"
'''
# The gateway stage as a take before this guard left it (the hook as setup.linux.sh wrote it then, vessel a's
# address): what station release must undo, on a laptop and on a boat computer that took the station by mistake.
OLD_HOOK = '''#!/bin/sh
# Claim the boat gateway address on whichever wired link joins the boat LAN.
case "$2" in up|dhcp4-change) ;; *) exit 0 ;; esac
ip -4 -o addr show dev "$1" to 10.0.1.0/24 | grep -q . || exit 0
uuid=$(nmcli -g GENERAL.CON-UUID device show "$1") && [ -n "$uuid" ] || exit 0
nmcli -g ipv4.addresses connection show uuid "$uuid" | grep -q "10.0.1.2/" &&
    [ "$(nmcli -g ipv4.never-default connection show uuid "$uuid")" = yes ] && exit 0
nmcli connection modify uuid "$uuid" +ipv4.addresses 10.0.1.2/24 ipv4.never-default yes ipv6.never-default yes
nmcli device reapply "$1"
'''
# Release's (and status's) commands, logged: two connections, u1 on enx9 holding the gateway address and u2 a near miss
# (10.0.1.20); every gateway rule present; ip passes anything but its rules through.
RELEASE_BIN = {
    'sudo': '#!/usr/bin/env bash\nexec "$@"\n',
    'nmcli': '''#!/usr/bin/env bash
echo "nmcli $*" >> "$FAKE_SSH_LOG"
case "$*" in
    "-g UUID connection show") [[ -z $FAKE_NM ]] || printf 'u1\\nu2\\n' ;;
    "-g ipv4.addresses connection show uuid u1") echo '10.0.1.104/24, 10.0.1.2/24' ;;
    "-g ipv4.addresses connection show uuid u2") echo '10.0.1.20/24' ;;
    "-g GENERAL.DEVICES connection show uuid u1") echo enx9 ;;
esac
''',
    'iptables': '#!/usr/bin/env bash\necho "iptables $*" >> "$FAKE_SSH_LOG"\n',
    'ping': '#!/bin/sh\nexit ${FAKE_PING:-1}\n',
    'arping': '''#!/bin/sh
[ "$1" = -V ] && { echo "arping from iputils 20250605"; exit 0; }
echo "arping $*" >> "$FAKE_SSH_LOG"
[ -z "$FAKE_REPLY" ] || echo "Unicast reply from 10.0.1.2 [$FAKE_REPLY]  0.8ms"
[ -z "$FAKE_REPLY" ]
''',
    'ip': '''#!/usr/bin/env bash
[[ -z $FAKE_IP_ADDR || "$*" != "-4 -o addr show" ]] || { echo "$FAKE_IP_ADDR"; exit 0; }
[[ $1 != neigh ]] || { echo "$FAKE_NEIGH"; exit 0; }
[[ $1 == rule ]] || exec %s "$@"
echo "ip $*" >> "$FAKE_SSH_LOG"
[[ $* != "rule show priority 9000" ]] || echo '9000:	from all to 10.0.1.0/24 lookup main'
''' % (shutil.which('ip') or '/usr/bin/ip'),
}


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV}).stdout.strip()


def executable(path, text):
    path.write_text(text)
    path.chmod(0o755)
    return str(path)


def namespaces_work():
    try:
        return subprocess.run(['unshare', '-rnu', 'ip', 'link', 'add', 'probe0', 'type', 'dummy'],
                              capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class Logic(unittest.TestCase):
    def test_boat_link_is_the_interface_on_the_vessel_subnet(self):
        found = field.boat_link(ADDR.splitlines(), [ROUTE], '10.0.1.0/24')
        self.assertEqual(found, {'BOAT_IFACE': 'enx9', 'BOAT_ADDR': '10.0.1.104', 'BOAT_NET': '10.0.1.0/24',
                                 'UPLINK_IFACE': 'wlx0'})
        alone = field.boat_link(ADDR.splitlines(), ['default via 10.0.1.1 dev enx9'], '10.0.1.0/24')
        self.assertEqual(alone['UPLINK_IFACE'], '')

    def test_boat_link_is_the_link_network_s_interface_when_none_is_on_the_lan(self):
        shore = '3: enx9    inet 10.0.9.2/24 scope global enx9'
        found = field.boat_link(shore.splitlines(), [ROUTE], '10.0.1.0/24', '10.0.9.0/24')
        self.assertEqual(found, {'BOAT_IFACE': 'enx9', 'BOAT_ADDR': '10.0.9.2', 'BOAT_NET': '10.0.9.0/24',
                                 'UPLINK_IFACE': 'wlx0'})
        both = ADDR + '\n4: eth1    inet 10.0.9.2/24 scope global eth1'
        self.assertEqual(field.boat_link(both.splitlines(), [ROUTE], '10.0.1.0/24', '10.0.9.0/24')['BOAT_IFACE'], 'enx9')
        with self.assertRaisesRegex(field.Error, 'no interface has an address in 10.8.0.0/24 or 10.9.0.0/24'):
            field.boat_link(ADDR.splitlines(), [ROUTE], '10.8.0.0/24', '10.9.0.0/24')

    def test_boat_link_refuses_none_or_several(self):
        with self.assertRaisesRegex(field.Error, 'no interface has an address in 10.9.0.0/16'):
            field.boat_link(ADDR.splitlines(), [ROUTE], '10.9.0.0/16')
        two = ADDR + '\n4: eth1    inet 10.0.1.77/24 scope global eth1'
        with self.assertRaisesRegex(field.Error, 'several interfaces are on 10.0.1.0/24 .enx9 eth1.'):
            field.boat_link(two.splitlines(), [ROUTE], '10.0.1.0/24')

    def test_plan_builds_only_what_symlink_install_cannot_carry(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp, 'pkg_dir')
            (pkg / 'launch').mkdir(parents=True)
            (pkg / 'package.xml').write_text('<package><name>pkg_a</name></package>')
            live = ['M\tpkg_dir/pkg_a/node.py', 'M\tpkg_dir/config/x.yaml', 'M\tpkg_dir/launch/a.launch.xml',
                    'M\tREADME.md', 'A\tnotes.txt', 'A\tpkg_dir/README.md', 'M\tpkg_dir/doc/x.rst',
                    'A\tpkg_dir/test/test_new.py', 'D\tpkg_dir/tests/old.cpp']
            self.assertEqual(field.plan(live, tmp), ([], []))
            for change in ('A\tpkg_dir/pkg_a/new.py', 'D\tpkg_dir/config/x.yaml', 'M\tpkg_dir/setup.py',
                           'M\tpkg_dir/CMakeLists.txt', 'M\tpkg_dir/src/drive.cpp', 'M\tpkg_dir/package.xml'):
                packages, why = field.plan([change], tmp)
                self.assertEqual(packages, ['pkg_a'], change)
                self.assertIn(change.replace('\t', ' '), why[0])


class Station(unittest.TestCase):
    def take(self, *args, prefix=(), after=(), verb='take', files=None, **env):
        """station VERB (take) ARGS, then each argv of ``after`` (stdout appended to run.stdout) in its state.
        FILES: a callable given the scratch directory before the run (HW_* paths for release)."""
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp, 'calls.log')
            log.touch()
            Path(tmp, 'modules', 'k1').mkdir(parents=True)
            env = {**os.environ, 'XDG_STATE_HOME': tmp, 'XDG_CONFIG_HOME': tmp, 'ASTRO_PROFILES': str(PROFILES),
                   'ASTRO_SECRETS': '/nonexistent', 'HW_KERNEL_RELEASE': 'k1', 'ASTRO_CONTAINER': 'fixture_dev',
                   'HW_MODULES_ROOT': str(Path(tmp, 'modules')), 'FAKE_SSH_LOG': str(log),
                   'HW_SSH': executable(Path(tmp, 'ssh'), '#!/usr/bin/env bash\n{ echo "== $*"; cat; } >> "$FAKE_SSH_LOG"\n'),
                   'HW_SSH_COPY_ID': 'true', 'HW_DOCKER': executable(Path(tmp, 'docker'), FAKE_DOCKER),
                   'HW_SETUP': executable(Path(tmp, 'setup'), FAKE_SETUP),
                   'HW_SYSTEMCTL': executable(Path(tmp, 'systemctl'), FAKE_SYSTEMCTL),
                   'HW_DT_MODEL': str(Path(tmp, 'no-model')), 'HW_NM_DISPATCHER': str(Path(tmp, 'dispatcher')),
                   'HW_SYSTEMD_SYSTEM': str(Path(tmp, 'system')), 'HW_SYSCTL_D': str(Path(tmp, 'sysctl')),
                   'PATH': f'{Path(tmp, "bin")}:{os.environ["PATH"]}', **env}
            Path(tmp, 'bin').mkdir()
            for name, text in RELEASE_BIN.items():
                executable(Path(tmp, 'bin', name), text)
            if files:
                env.update(files(Path(tmp)) or {})
            run = subprocess.run([*prefix, str(ROOT / 'hw.sh'), 'station', verb, *args],
                                 capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL)
            for argv in after:
                run.stdout += subprocess.run(argv, capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL).stdout
            station = Path(tmp, 'fixture/station.yaml')
            return run, log.read_text(), station.read_text() if station.exists() else ''

    def test_reboot_needed_comes_first(self):
        run, calls, _ = self.take(HW_KERNEL_RELEASE='k2', ASTRO_PROFILES='/nonexistent')
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('Reboot needed: the running kernel k2 has no modules', run.stderr)
        self.assertIn('installed: k1', run.stderr)
        self.assertEqual(calls, '')

    def test_take_applies_roles_keys_and_writes_the_station_file_everywhere(self):
        run, calls, station = self.take(ASTRO_VESSEL='a', HW_IP_ADDR=ADDR, HW_IP_ROUTE=ROUTE)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        me = os.uname().nodename.split('.')[0]
        self.assertIn('boat link enx9 (10.0.1.104 in 10.0.1.0/24), internet wlx0', run.stdout)
        self.assertIn('setup --components clock,gateway --yes ASTRO_NTP_ALLOW=operator', calls)
        self.assertIn(f'operator: {me}\n', station)
        self.assertRegex(station, r'since: \d{4}-\d\d-\d\dT')
        for target in ('crew@10.0.1.10', 'crew@10.0.1.11'):          # a-pc, a-cam by their leases
            self.assertRegex(calls, rf'== .*{target} .*station\.yaml')
        self.assertNotIn('10.0.1.2 ', calls)                          # the operator host op is not a boat host
        self.assertIn('docker exec -i c0ffee sh -c', calls)           # the key into the dev container

    def test_take_runs_the_heartbeat_as_a_station_service_and_release_stops_it(self):
        unit = 'astro-operator-heartbeat.service'
        hw = str(ROOT / 'hw.sh')
        run, calls, _ = self.take(ASTRO_VESSEL='a', HW_IP_ADDR=ADDR, HW_IP_ROUTE=ROUTE, after=(
            ['sh', '-c', f'cat "$XDG_CONFIG_HOME/systemd/user/{unit}"'], [hw, 'whoami'],
            [hw, 'station', 'release'],
            ['env', 'ASTRO_HOST=st1', 'ROS_DOMAIN_ID=7', 'ASTRO_HEARTBEAT=ros2 run gamma beacon',
             str(ROOT / 'devices/heartbeat.sh'), 'run']))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('Environment="ASTRO_HEARTBEAT=ros2 run gamma beacon"\n', run.stdout)   # hosts.yaml's
        self.assertRegex(run.stdout, r'Environment=ASTRO_HOST=\S+ ROS_DOMAIN_ID=7\n')
        self.assertIn(f'ExecStart={ROOT}/devices/heartbeat.sh run\nExecStop={ROOT}/devices/heartbeat.sh stop', run.stdout)
        self.assertIn(f'systemctl --user enable {unit}\nsystemctl --user restart {unit}', calls)
        self.assertIn(f'heartbeat active ({unit}', run.stdout)                       # whoami
        self.assertIn(f'systemctl --user disable --now {unit}', calls)              # release
        # The unit's command: the heartbeat in the dev container as this station, on the vessel's domain.
        self.assertIn('docker exec -e ASTRO_HOST=st1 -e ASTRO_HOSTNAME=st1 -e ROS_DOMAIN_ID=7 c0ffee bash -c '
                      'set -m; ros2 run gamma beacon &', calls)

    def test_take_is_refused_on_a_robot_computer(self):
        """Each way a boat computer knows itself blocks the take before anything runs; the boat LAN is up,
        so a take without the guard would go ahead (the 12-20 take on a boat computer)."""
        def sysfs(tmp):
            (tmp / 'sys/enp1s0').mkdir(parents=True)
            (tmp / 'sys/enp1s0/address').write_text('02:aa:00:00:00:01\n')
            (tmp / 'sys/enp1s0/addr_assign_type').write_text('0\n')
            return {'HW_SYSFS_NET': str(tmp / 'sys')}
        cases = (({'HW_HOSTNAME': 'a-pc'}, 'a-pc', 'hostname a-pc has a lease'),
                 ({'HW_HOSTNAME': 'a-router'}, 'a-router', 'hostname a-router is a registry host without the operator role'),
                 ({'HW_HOSTNAME': 'a-spare'}, 'a-spare', 'hostname a-spare names robot a'),
                 ({'HW_HOSTNAME': 'laptop', 'HW_ADDRS': '10.0.1.11/24'}, 'laptop', 'address 10.0.1.11 belongs to a-cam'),
                 ({'HW_HOSTNAME': 'laptop', 'HW_DT_MODEL': '/proc/self/status'}, 'laptop', 'device-tree model'),
                 ({'HW_HOSTNAME': 'laptop', 'files': sysfs}, 'laptop', 'MAC 02:aa:00:00:00:01 is leased to a-pc'))
        for extra, host, why in cases:
            for args in ((), ('--dry-run',)):
                with self.subTest(why=why, args=args):
                    run, calls, station = self.take(*args, ASTRO_VESSEL='a', HW_IP_ADDR=ADDR, HW_IP_ROUTE=ROUTE, **extra)
                    self.assertNotEqual(run.returncode, 0)
                    self.assertIn(f'Refusing station take on {host}: this is a robot computer (', run.stderr)
                    self.assertIn(why, run.stderr)
                    self.assertIn('Run it on the operator laptop instead', run.stderr)
                    self.assertIn('--i-am-the-station', run.stderr)
                    self.assertNotIn('boat link', run.stdout)
                    self.assertEqual((calls, station), ('', ''))

    def test_an_operator_laptop_takes_and_the_override_is_explicit(self):
        for host in ('op', 'laptop', 'banana'):                       # banana: "a" and "b" only inside a word
            with self.subTest(host=host):
                run, calls, _ = self.take(ASTRO_VESSEL='a', HW_IP_ADDR=ADDR, HW_IP_ROUTE=ROUTE, HW_HOSTNAME=host,
                                          HW_ADDRS='10.0.1.104/24')
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn('setup --components clock,gateway --yes ASTRO_NTP_ALLOW=operator', calls)
        run, calls, _ = self.take('--i-am-the-station', ASTRO_VESSEL='a', HW_IP_ADDR=ADDR, HW_IP_ROUTE=ROUTE,
                                  HW_HOSTNAME='a-pc')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('a-pc looks like a robot computer (hostname a-pc has a lease', run.stderr)
        self.assertIn('setup --components clock,gateway --yes --i-am-the-station ASTRO_NTP_ALLOW=operator', calls)

    def test_a_refused_robot_with_an_earlier_take_is_told_how_to_undo_it(self):
        def hook(tmp):
            (tmp / 'dispatcher').mkdir()
            (tmp / 'dispatcher/90-astro-gateway').write_text(OLD_HOOK)
        run, _, _ = self.take(ASTRO_VESSEL='a', HW_HOSTNAME='a-pc', files=hook)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('a-pc already has the gateway hook from an earlier take: hw.sh station release undoes it', run.stderr)

    def installed(self, tmp, station='a-pc'):
        """A take's gateway stage on this scratch machine, as the old setup left it; the station file names STATION."""
        for d, name, text in (('dispatcher', '90-astro-gateway', OLD_HOOK), ('system', 'astro-gateway.service', '[Unit]\n'),
                              ('sysctl', '90-astro-gateway.conf', 'net.ipv4.ip_forward=1\n'),
                              ('fixture', 'station.yaml', f'operator: {station}\n')):
            (tmp / d).mkdir(exist_ok=True)
            (tmp / d / name).write_text(text)
        return {'FAKE_NM': '1'}

    def release(self, *args, host, station=None, files=None, **env):
        files = files or (lambda tmp: self.installed(tmp, station or host))
        gone = 'for f in dispatcher/90-astro-gateway system/astro-gateway.service sysctl/90-astro-gateway.conf ' \
               'fixture/station.yaml; do [ -e "$XDG_STATE_HOME/$f" ] || echo "gone $f"; done'
        return self.take(*args, verb='release', files=files, ASTRO_VESSEL='a', HW_HOSTNAME=host,
                         after=(['sh', '-c', gone],), **env)

    def test_release_undoes_a_mistaken_take_on_a_robot_computer(self):
        run, calls, _ = self.release(host='a-pc')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        for f in ('dispatcher/90-astro-gateway', 'system/astro-gateway.service', 'sysctl/90-astro-gateway.conf',
                  'fixture/station.yaml'):
            self.assertIn(f'gone {f}', run.stdout)
        # Only the connection holding 10.0.1.2 (not 10.0.1.20) loses it; a boat link gets its default route back.
        self.assertIn('nmcli connection modify uuid u1 -ipv4.addresses 10.0.1.2/24 ipv4.never-default no '
                      'ipv6.never-default no\nnmcli -g GENERAL.DEVICES connection show uuid u1\nnmcli device reapply enx9', calls)
        self.assertNotIn('modify uuid u2', calls)
        self.assertIn('systemctl disable --now astro-gateway.service', calls)
        for rule in ('-t filter -D FORWARD -s 10.0.1.0/24 ! -o docker0 -j ACCEPT',
                     '-t filter -D DOCKER-USER -s 10.0.1.0/24 ! -o docker0 -j ACCEPT',
                     '-t filter -D FORWARD -d 10.0.1.0/24 -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT',
                     '-t nat -D POSTROUTING -s 10.0.1.0/24 ! -d 10.0.1.0/24 ! -o docker0 -j MASQUERADE'):
            self.assertIn(f'iptables {rule}\n', calls)
        self.assertIn('ip rule del priority 9000 to 10.0.1.0/24 lookup main', calls)
        self.assertIn('this is a robot computer (hostname a-pc has a lease', run.stdout)
        self.assertIn(f'ASTRO_NTP_ALLOW=lan {ROOT}/setup.linux.sh --components clock', run.stdout)   # a-pc: time_server

    def test_release_of_a_station_on_the_link_network(self):
        """The hook claims the address on the link; the service's rules are for the boat LAN."""
        def files(tmp):
            env = self.installed(tmp, 'op')
            hook = tmp / 'dispatcher/90-astro-gateway'
            hook.write_text(OLD_HOOK.replace('10.0.1.0/24', '10.0.9.0/24'))
            (tmp / 'system/astro-gateway.service').write_text(
                "[Unit]\nDescription=Share this host's internet with the boat LAN (10.0.1.0/24)\n")
            return env
        run, calls, _ = self.release(host='op', files=files)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('iptables -t filter -D FORWARD -s 10.0.1.0/24 ! -o docker0 -j ACCEPT\n', calls)
        self.assertNotIn('10.0.9.0/24', calls)
        self.assertIn('ip rule del priority 9000 to 10.0.1.0/24 lookup main', calls)

    def test_release_on_the_laptop_keeps_its_route_guard_and_other_stations_files(self):
        run, calls, _ = self.release(host='op', station='other')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('nmcli connection modify uuid u1 -ipv4.addresses 10.0.1.2/24\n', calls)
        self.assertNotIn('gone fixture/station.yaml', run.stdout)           # it names another station
        self.assertIn('gone dispatcher/90-astro-gateway', run.stdout)
        self.assertNotIn('robot computer', run.stdout)

    def test_release_dry_run_and_nothing_installed(self):
        run, calls, _ = self.release('--dry-run', host='a-pc')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertNotIn('gone', run.stdout)
        self.assertIn('would remove 10.0.1.2 from connection u1: sudo nmcli connection modify uuid u1', run.stdout)
        for change in ('modify', ' -D ', 'rule del', 'disable'):
            self.assertNotIn(change, calls)
        run, calls, _ = self.release(host='a-pc', files=lambda tmp: None)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('gateway role: not on this computer', run.stdout)

    def test_status_names_a_robot_computer_holding_the_gateway_address(self):
        here = '3: enx9    inet 10.0.1.2/24 scope global secondary enx9'
        laptop = '3: enx9    inet 10.0.1.104/24 scope global enx9'
        for host, addr, neigh, rc, line in (
                ('a-pc', here, '', 1, 'a-pc holds the gateway address 10.0.1.2 but is a robot computer (hostname a-pc'),
                ('op', here, '', 0, 'gateway 10.0.1.2: this computer (op; hook no)'),
                ('laptop', laptop, '10.0.1.2 dev enx9 lladdr 02:AA:00:00:00:01 REACHABLE', 1,
                 'gateway 10.0.1.2 is answered by 02:aa:00:00:00:01 (a-pc, a robot computer): it clashes'),
                ('laptop', laptop, '10.0.1.2 dev enx9 lladdr 02:cc:00:00:00:09 STALE', 0,
                 'gateway 10.0.1.2: answered by 02:cc:00:00:00:09'),
                ('laptop', laptop, '10.0.1.2 dev enx9 FAILED', 0, 'gateway 10.0.1.2: no computer answers for it')):
            with self.subTest(host=host, line=line):
                run, _, _ = self.take(verb='status', ASTRO_VESSEL='a', HW_HOSTNAME=host, FAKE_IP_ADDR=addr,
                                      FAKE_NEIGH=neigh, HW_ADDRS=addr.split()[3])
                self.assertEqual(run.returncode, rc, run.stdout + run.stderr)
                self.assertIn(line, run.stdout + run.stderr)
        # Behind a router the gateway answers ping without a neighbour entry here.
        run, _, _ = self.take(verb='status', ASTRO_VESSEL='a', HW_HOSTNAME='laptop', FAKE_IP_ADDR=laptop,
                              FAKE_NEIGH='', FAKE_PING='0', HW_ADDRS='10.0.1.104/24')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('gateway 10.0.1.2: answers through the router', run.stdout)
        # The 12-20 clash: the laptop holds the address and a boat computer answers for it too.
        run, calls, _ = self.take(verb='status', ASTRO_VESSEL='a', HW_HOSTNAME='op', FAKE_IP_ADDR=here,
                                  FAKE_REPLY='02:AA:00:00:00:01', HW_ADDRS='10.0.1.2/24')
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn('arping -D -c 2 -w 3 -I enx9 10.0.1.2', calls)
        self.assertIn('another computer also answers for 10.0.1.2: 02:aa:00:00:00:01 (a-pc, a robot computer)', run.stderr)
        run, _, _ = self.take(verb='status', ASTRO_VESSEL='a', HW_HOSTNAME='a-pc', FAKE_IP_ADDR=laptop,
                              FAKE_NEIGH='', files=lambda tmp: self.installed(tmp))
        self.assertEqual(run.returncode, 1)
        self.assertIn('a-pc is a robot computer with the gateway hook: run hw.sh station release here', run.stderr)

    def test_dry_run_changes_nothing(self):
        run, calls, station = self.take('--dry-run', ASTRO_VESSEL='a', HW_IP_ADDR=ADDR, HW_IP_ROUTE=ROUTE)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('dry run: nothing changed', run.stdout)
        self.assertEqual((calls, station), ('', ''))

    def test_network_env_is_read_as_profile_py_reads_it(self):
        """A trailing comment is no part of LAN_SUBNET (hw.sh env's reader, not a shell or quote strip)."""
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp, 'network.env')
            env.write_text((PROFILES / 'a/network.env').read_text().replace(
                'LAN_SUBNET=10.0.1.0/24', 'LAN_SUBNET=10.0.1.0/24   # boat LAN'))
            run, _, _ = self.take('--dry-run', ASTRO_VESSEL='a', ASTRO_NETWORK_ENV=str(env),
                                  HW_IP_ADDR=ADDR, HW_IP_ROUTE=ROUTE)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('boat link enx9 (10.0.1.104 in 10.0.1.0/24)', run.stdout)

    @unittest.skipUnless(namespaces_work(), 'no unprivileged user/network namespaces')
    def test_dummy_station_in_namespaces(self):
        """A random hostname and random interface names: one with internet, one on vessel a's LAN. The
        machine resolves as a generic control station of a by that address alone."""
        word = lambda n: ''.join(random.choices(string.ascii_lowercase, k=n))   # noqa: E731
        host, up, boat, octet = f'st-{word(6)}', f'u{word(5)}', f'b{word(5)}', random.randint(100, 149)
        script = (f'python3 -c "import socket; socket.sethostname(\'{host}\')" && '
                  f'ip link add {up} type dummy && ip link add {boat} type dummy && '
                  f'ip link set {up} up && ip link set {boat} up && ip addr add 198.51.100.7/24 dev {up} && '
                  f'ip addr add 10.0.1.{octet}/24 dev {boat} && ip route add default via 198.51.100.1 dev {up} && '
                  f'exec "$@"')
        run, calls, _ = self.take('--dry-run', prefix=('unshare', '-rnu', 'sh', '-c', script, 'sh'),
                                  HW_HOSTNAME=host)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn(f'station {host} for a: boat link {boat} (10.0.1.{octet} in 10.0.1.0/24), internet {up}',
                      run.stdout)
        self.assertIn(f'operator: {host}', run.stdout)
        self.assertIn('-> a-pc a-cam and the dev container', run.stdout)


class Hot(unittest.TestCase):
    """hot from a station "here" (not in the registry) to the fixture vessel: a-pc runs alpha, a-cam runs
    alpha and beta (none here); op is the operator station at 10.0.1.2."""
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ['rm', '-rf', str(self.tmp)])
        self.src = self.tmp / 'src'
        repo = self.repo = self.src / 'alpha'                          # repos.all of the fixture fleet
        (repo / 'pkg_dir/pkg_a').mkdir(parents=True)
        (repo / 'pkg_dir/package.xml').write_text('<package><name>pkg_a</name></package>\n')
        (repo / 'pkg_dir/pkg_a/node.py').write_text('SPEED = 1\n')
        self.commit(repo)
        self.dock = self.tmp / 'dock'                                  # astro_dock, the workspace
        (self.dock / 'tools').mkdir(parents=True)
        (self.dock / 'tools/tool.py').write_text('X = 1\n')
        self.commit(self.dock)
        self.profiles = self.tmp / 'profiles'                          # the profile set, a checkout of its own
        subprocess.run(['cp', '-r', str(PROFILES), str(self.profiles)], check=True)
        self.commit(self.profiles)
        self.hosts = self.tmp / 'hosts'
        self.pc = self.hosts / 'crew@10.0.1.10/astro_dock/src/alpha'      # a-pc has it; a-cam does not
        git(self.tmp, 'clone', '-q', str(repo), str(self.pc))

    @staticmethod
    def commit(repo):
        git(repo, 'init', '-q', '-b', 'main')
        git(repo, 'add', '-A')
        git(repo, 'commit', '-q', '-m', 'one')

    def hot(self, *args, far='', inside='0', **env):
        """hw.sh hot ARGS; FAR: ssh destinations that answer only through a jump (a jump to one fails too)."""
        log = self.tmp / 'calls.log'
        log.write_text('')
        run = subprocess.run(
            [str(ROOT / 'hw.sh'), 'hot', *args], capture_output=True, text=True, stdin=subprocess.DEVNULL,
            env={**os.environ, **GIT_ENV, 'XDG_STATE_HOME': str(self.tmp), 'XDG_CONFIG_HOME': str(self.tmp),
                 'ASTRO_PROFILES': str(self.profiles), 'ASTRO_VESSEL': 'a', 'ASTRO_SECRETS': '/nonexistent',
                 'ASTRO_HOST': 'here', 'HW_SRC': str(self.src), 'HW_DOCK': str(self.dock),
                 'HW_IN_CONTAINER': inside, 'FAKE_SSH_LOG': str(log), 'FAKE_FAR': far,
                 'FAKE_ROOT': str(self.hosts), 'HW_SSH': executable(self.tmp / 'ssh', HOT_SSH), **env})
        return run, log.read_text()

    def test_working_tree_reaches_every_host_on_the_field_branch(self):
        (self.repo / 'pkg_dir/pkg_a/node.py').write_text('SPEED = 2\n')     # uncommitted
        head = git(self.repo, 'rev-parse', 'HEAD')
        run, calls = self.hot('alpha')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        branch = git(self.pc, 'rev-parse', '--abbrev-ref', 'HEAD')
        self.assertRegex(branch, r'^field/\d{8}$')
        self.assertEqual((self.pc / 'pkg_dir/pkg_a/node.py').read_text(), 'SPEED = 2\n')
        self.assertIn('a-pc    M\tpkg_dir/pkg_a/node.py', run.stdout)
        sha = git(self.pc, 'rev-parse', '--short=7', 'HEAD')
        self.assertIn(f'\na-pc  alpha {sha}  build none\n', run.stdout)       # one result line per host
        self.assertIn(f'\na-cam  alpha {sha}  build ok\n', run.stdout)
        cam = self.hosts / 'crew@10.0.1.11/astro_dock/src/alpha'          # not there before: created
        self.assertEqual((cam / 'pkg_dir/pkg_a/node.py').read_text(), 'SPEED = 2\n')
        # a-cam only, through hosts apply's one build body (devices/build.sh), image stamp included
        self.assertEqual(calls.count("-- docker exec -i -e ASTRO_BUILD_IMAGE=$(docker inspect --format '{{.Image}}' dev)"
                                     " dev bash -s -- --packages-select pkg_a"), 1)
        self.assertIn('pruned $(find build install -xtype l', calls)
        # The station's checkout is as it was: same HEAD, the edit still uncommitted, no hot ref left.
        self.assertEqual(git(self.repo, 'rev-parse', 'HEAD'), head)
        self.assertEqual(git(self.repo, 'diff', '--name-only'), 'pkg_dir/pkg_a/node.py')
        self.assertEqual(git(self.repo, 'diff', '--cached', '--name-only'), '')
        self.assertEqual(git(self.repo, 'for-each-ref', 'refs/hot'), '')
        run, calls = self.hot('alpha')                                     # again: both have it, nothing sent
        self.assertIn(f'\na-pc  alpha {sha}  build none\n', run.stdout)
        self.assertNotIn('bundle', calls)

    def test_new_file_builds_and_host_dirty_state_is_backed_up(self):
        (self.pc / 'pkg_dir/pkg_a/node.py').write_text('SPEED = 9\n')       # a field edit on the host
        (self.repo / 'pkg_dir/pkg_a/extra.py').write_text('X = 1\n')
        run, calls = self.hot('alpha', '--untracked', '--host', 'a-pc')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('a-pc: BACKUP alpha', run.stdout)
        self.assertIn('pkg_a: A pkg_dir/pkg_a/extra.py', run.stdout)
        self.assertIn('--packages-select pkg_a', calls)
        self.assertNotIn('10.0.1.11', calls)                               # --host: a-pc only
        self.assertEqual((self.pc / 'pkg_dir/pkg_a/node.py').read_text(), 'SPEED = 1\n')
        backups = list(self.tmp.glob('hosts/crew@10.0.1.10/.local/state/astro_dock/hosts/hot-*/alpha.diff'))
        self.assertTrue(backups and 'SPEED = 9' in backups[0].read_text())

    def test_route_is_direct_else_through_the_operator_station(self):
        run, calls = self.hot('alpha', '--dry-run')
        self.assertIn('route  here → a-pc (container dev, ~/astro_dock)', run.stdout)
        self.assertNotIn(' via crew@', calls)
        # a-pc only through a jump; op's LAN address is out of reach too, its name answers (a mesh, ssh config)
        run, calls = self.hot('alpha', '--dry-run', far='crew@10.0.1.10 crew@10.0.1.2')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('route  here → op → a-pc (container dev, ~/astro_dock)', run.stdout)
        self.assertIn('route  here → a-cam (container dev, ~/astro_dock)', run.stdout)
        self.assertIn('== crew@10.0.1.10 via crew@op ', calls)
        run, _ = self.hot('alpha', far='crew@10.0.1.10 crew@10.0.1.2 crew@op')
        self.assertEqual(run.returncode, 1)
        self.assertIn('route  here → a-pc: unreachable (tried direct, via op)', run.stdout)
        self.assertIn('\na-pc  unreachable\n', run.stdout)
        self.assertRegex(run.stdout, r'\na-cam  alpha [0-9a-f]{7}  build ok\n')

    def test_send_through_the_station(self):
        (self.repo / 'pkg_dir/pkg_a/node.py').write_text('SPEED = 2\n')
        run, calls = self.hot('alpha', '--host', 'a-pc', far='crew@10.0.1.10')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('route  here → op → a-pc', run.stdout)
        self.assertEqual(calls.count('== crew@10.0.1.10 via - '), 1)          # the direct try only
        self.assertGreaterEqual(calls.count('== crew@10.0.1.10 via crew@10.0.1.2 '), 3)   # probe, bundle, checkout
        self.assertEqual((self.pc / 'pkg_dir/pkg_a/node.py').read_text(), 'SPEED = 2\n')

    def test_container_is_found_on_the_host_when_the_registry_names_none(self):
        devices = self.profiles / 'a/devices.yaml'
        devices.write_text(devices.read_text().replace('container: dev, ', ''))
        hosts = self.profiles / 'fleet/hosts.yaml'
        hosts.write_text(hosts.read_text() + 'compose_project: proj\n')
        bin_ = self.tmp / 'bin'
        bin_.mkdir()
        # The host's docker: the project's dev service when FAKE_PROJECT_DEV, else any compose dev service.
        executable(bin_ / 'docker', '#!/usr/bin/env bash\n'
                   '[[ $* == *project=proj* ]] && echo "$FAKE_PROJECT_DEV" || echo "$FAKE_ANY_DEV"\n')
        path = f'{bin_}:{os.environ["PATH"]}'
        (self.repo / 'pkg_dir/pkg_a/extra.py').write_text('X = 1\n')
        run, _ = self.hot('alpha', '--untracked', '--dry-run', PATH=path, FAKE_PROJECT_DEV='mine_dev', FAKE_ANY_DEV='other_dev')
        self.assertIn('route  here → a-pc (container mine_dev, ~/astro_dock)', run.stdout)
        self.assertIn('a-pc  would build pkg_a in mine_dev', run.stdout)
        run, _ = self.hot('alpha', '--untracked', '--dry-run', PATH=path, FAKE_PROJECT_DEV='', FAKE_ANY_DEV='other_dev')
        self.assertIn('route  here → a-pc (container other_dev, ~/astro_dock)', run.stdout)
        run, calls = self.hot('alpha', '--untracked', '--host', 'a-pc', PATH=path, FAKE_PROJECT_DEV='', FAKE_ANY_DEV='')
        self.assertIn('route  here → a-pc (container fixture_dev, ~/astro_dock)', run.stdout)   # none runs: the name
        self.assertIn('fixture_dev bash -s -- --packages-select pkg_a', calls)

    def test_dry_run_shows_route_commits_files_and_build_and_sends_nothing(self):
        (self.repo / 'pkg_dir/pkg_a/extra.py').write_text('X = 1\n')
        (self.repo / 'pkg_dir/README.md').write_text('docs\n')
        before = git(self.pc, 'rev-parse', 'HEAD')
        run, calls = self.hot('alpha', '--untracked', '--dry-run')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertNotIn('bundle', calls)
        self.assertNotIn('checkout', calls)
        self.assertRegex(run.stdout, rf'a-pc  alpha [0-9a-f]{{7}} \(was {before[:7]}\)')
        self.assertIn('a-pc    A\tpkg_dir/pkg_a/extra.py', run.stdout)
        self.assertIn('a-pc  would build pkg_a in dev', run.stdout)
        self.assertIn('a-pc    builds for pkg_a: A pkg_dir/pkg_a/extra.py', run.stdout)
        self.assertNotIn('builds for pkg_a: A pkg_dir/README.md', run.stdout)
        self.assertRegex(run.stdout, r'a-cam  alpha [0-9a-f]{7} \(new\)')
        self.assertTrue(run.stdout.rstrip().endswith('dry run: nothing sent'))
        self.assertEqual(git(self.pc, 'rev-parse', 'HEAD'), before)
        self.assertEqual(git(self.repo, 'for-each-ref', 'refs/hot'), '')

    def test_untracked_files_stay_home_without_the_flag(self):
        (self.repo / 'notes.md').write_text('private\n')
        before = git(self.pc, 'rev-parse', 'HEAD')
        run, _ = self.hot('alpha', '--dry-run')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertNotIn('notes.md', run.stdout)
        self.assertEqual(git(self.pc, 'rev-parse', 'HEAD'), before)

    def test_repos_are_src_astro_dock_and_profiles(self):
        run, _ = self.hot('astro_dock', 'profiles', 'alpha', '--dry-run')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        for host in ('a-pc', 'a-cam'):
            self.assertIn(f'{host}    A\ttools/tool.py', run.stdout)                   # the workspace
            self.assertIn(f'{host}    A\ta/devices.yaml', run.stdout)                  # the profile set
        run, _ = self.hot('profiles', 'astro_dock', '--host', 'a-pc')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        ws = self.hosts / 'crew@10.0.1.10/astro_dock'
        sha = git(self.profiles, 'rev-parse', 'HEAD')
        self.assertEqual(git(ws / 'profiles', 'rev-parse', 'HEAD'), sha)
        self.assertEqual((ws / 'tools/tool.py').read_text(), 'X = 1\n')
        self.assertIn(f'ASTRO_PROFILES_REF={sha}',
                      (self.hosts / 'crew@10.0.1.10/.config/astro/profiles.env').read_text())
        self.assertIn(f'a-pc  profiles {sha[:7]}  astro_dock {git(self.dock, "rev-parse", "--short=7", "HEAD")}  build none',
                      run.stdout)

    def test_no_repo_lists_the_changed_ones(self):
        git(self.tmp, 'clone', '-q', str(self.repo), str(self.hosts / 'crew@10.0.1.11/astro_dock/src/alpha'))
        run, _ = self.hot('--choices')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertNotIn('alpha', run.stdout)                              # both hosts have it, nothing local
        self.assertIn('astro_dock\tnot on a-pc a-cam', run.stdout)
        (self.repo / 'pkg_dir/pkg_a/node.py').write_text('SPEED = 2\n')
        run, _ = self.hot('--choices')
        self.assertIn('alpha\t1 local changes; not on a-pc a-cam', run.stdout)
        self.hot('alpha')
        run, _ = self.hot('--choices')                                     # sent: the hosts have those files
        self.assertNotIn('alpha', run.stdout)
        run, _ = self.hot()                                                # no terminal: the list, exit 2
        self.assertEqual(run.returncode, 2)
        self.assertIn('Name the repos to send (or --all)', run.stderr)
        run, _ = self.hot('--all', '--dry-run')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('a-cam  profiles', run.stdout)

    def test_refusals(self):
        run, _ = self.hot('alpha', '--host', 'op')                         # the operator host: no boat host
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("Not one of the robot's computers: op", run.stderr)
        run, _ = self.hot('nope')
        self.assertIn('No repo nope here', run.stderr)
        run, calls = self.hot('alpha', inside='1')
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("Run astro hot from this machine's terminal, outside the container", run.stderr)
        self.assertEqual(calls, '')


if __name__ == '__main__':
    unittest.main()
