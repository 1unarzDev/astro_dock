"""The robot-computer guard of the operator-only roles: profile.py robot (the one check), setup's gateway and
operator clock stages refused on a boat computer, and the gateway hook as the stage installs it, which at
each link-up refuses the gateway address on a robot computer or when another computer answers for it.

On 12-20 a station take ran on a boat computer: its hook claimed the operator laptop's gateway address on
every link-up and both boat computers dropped off the LAN for an hour. Runs on the fixture fleet with fake
hostnames, MACs, addresses and commands (nmcli, ip, arping, sudo); this machine's network is never touched.
hw.sh station take and release: tests/test_field.py Station."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ROOT / 'tests/data/profiles'      # vessel a: LAN 10.0.1.0/24, gateway 10.0.1.2; a-pc a-cam a-router; op
sys.path.insert(0, str(ROOT / 'devices'))
import profile as profiles  # noqa: E402


def executable(path, text):
    path.write_text(text)
    path.chmod(0o755)
    return str(path)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.sys = self.tmp / 'sys'
        self.nic('eth0', '02:00:00:00:00:99')                  # matches nothing

    def nic(self, name, mac):
        (self.sys / name).mkdir(parents=True, exist_ok=True)
        (self.sys / name / 'address').write_text(mac + '\n')
        (self.sys / name / 'addr_assign_type').write_text('0\n')

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith(('ASTRO_', 'HW_'))}
        env.update(ASTRO_PROFILES=str(PROFILES), ASTRO_SECRETS='/nonexistent', HW_HOSTNAME='laptop',
                   HW_SYSFS_NET=str(self.sys), HW_ADDRS='10.0.1.104/24', HW_DT_MODEL=str(self.tmp / 'no-model'),
                   XDG_CONFIG_HOME=str(self.tmp / 'config'), XDG_STATE_HOME=str(self.tmp / 'state'))
        env.update(extra)
        return {k: v for k, v in env.items() if v is not None}


# Each way a robot computer knows itself: (env, reason). The hook checks the same markers.
ROBOT = (({'HW_HOSTNAME': 'a-pc'}, 'hostname a-pc has a lease'),
         ({'HW_HOSTNAME': 'a-router'}, 'hostname a-router is a registry host without the operator role'),
         ({'HW_HOSTNAME': 'a-spare'}, 'hostname a-spare names robot a'),
         ({'HW_HOSTNAME': 'B_Spare'}, 'hostname B_Spare names robot b'),
         ({'HW_ADDRS': '10.0.1.11/24'}, 'address 10.0.1.11 belongs to a-cam'),
         ({'HW_DT_MODEL': '/proc/self/status'}, 'device-tree model'),
         ({'mac': '02:aa:00:00:00:01'}, 'MAC 02:aa:00:00:00:01 is leased to a-pc'))
# Operator laptops: a registry operator host, an unlisted laptop on the boat LAN, a robot's letter inside a word.
LAPTOPS = ('op', 'laptop', 'banana')


class RobotCheck(Base):
    def robot(self, *args, mac=None, **extra):
        if mac:
            self.nic('enp1s0', mac)
        run = subprocess.run([sys.executable, '-I', str(ROOT / 'devices/profile.py'), 'robot', str(ROOT), *args],
                             capture_output=True, text=True, env=self.env(**extra), timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def test_each_marker_makes_a_robot_computer(self):
        for extra, why in ROBOT:
            with self.subTest(why=why):
                self.assertTrue(any(line.startswith(why) for line in self.robot(**extra).splitlines()), why)

    def test_operator_laptops_are_not_robots(self):
        for host in LAPTOPS:
            with self.subTest(host=host):
                self.assertEqual(self.robot(HW_HOSTNAME=host), '')
        self.assertIn('--host/ASTRO_HOST a-cam is a robot computer', self.robot(ASTRO_HOST='a-cam'))

    def test_unloadable_profiles_still_catch_a_boat_computer(self):
        """Fail safe: a profile set that does not load (broken YAML here; no PyYAML alike) still knows its
        boat computers by their reservations and robot names, without the registry."""
        broken = self.tmp / 'profiles'
        subprocess.run(['cp', '-r', str(PROFILES), str(broken)], check=True)
        (broken / 'a/devices.yaml').write_text('hosts: [unclosed\n')
        self.assertEqual(self.robot(ASTRO_PROFILES=str(broken)), '')
        for extra, why in (({'HW_HOSTNAME': 'a-pc'}, 'hostname a-pc has a lease'),
                           ({'HW_HOSTNAME': 'a-spare'}, 'hostname a-spare names robot a'),
                           ({'HW_ADDRS': '10.0.1.10/24'}, 'address 10.0.1.10 belongs to a-pc'),
                           ({'mac': '02:aa:00:00:00:02'}, 'MAC 02:aa:00:00:00:02 is leased to a-cam')):
            with self.subTest(why=why):
                self.assertIn(why, self.robot(ASTRO_PROFILES=str(broken), **extra).splitlines())
        marks = profiles.markers_unloaded(broken)
        self.assertEqual((marks['robots'], marks['hosts']), (['a', 'b'], []))

    def test_markers_for_the_hook(self):
        out = dict(line.split('=', 1) for line in self.robot('--markers').splitlines())
        self.assertEqual(out, {'ROBOT_HOSTS': "'a-pc a-cam a-router b-pc'",
                               'ROBOT_MACS': "'02:aa:00:00:00:01 02:aa:00:00:00:02 02:bb:00:00:00:01'",
                               'ROBOT_ADDRS': "'10.0.1.10 10.0.1.11 10.0.1.1 10.0.2.10'",
                               'ROBOT_NAMES': "'a b'"})

    def test_the_guard_refuses_when_the_check_cannot_run(self):
        fake = self.tmp / 'root/devices'
        fake.mkdir(parents=True)
        (fake / 'profile.py').write_text('import sys; sys.exit("broken")\n')
        run = subprocess.run(['bash', '-c', f'source {ROOT}/devices/lib.sh; HW_ROOT={fake.parent}; hw_robot_guard "the test"'],
                             capture_output=True, text=True, env=self.env())
        self.assertEqual(run.returncode, 1)
        self.assertIn('Refusing the test on laptop: this is a robot computer (cannot tell whether it is one', run.stderr)


# setup.linux.sh's stages with every system command faked: sudo runs nothing but `install`, which copies the
# file into FAKE_DIR/installed; nmcli has one device eth9; arping is iputils'.
SETUP_BIN = {
    'sudo': '''#!/usr/bin/env bash
echo "sudo $*" >> "$FAKE_DIR/calls"
if [[ $1 == install ]]; then mkdir -p "$FAKE_DIR/installed"; cp "${@: -2:1}" "$FAKE_DIR/installed/${*: -1}" 2>/dev/null \
    || cp "${@: -2:1}" "$FAKE_DIR/installed/$(basename "${*: -1}")"; fi
cat >/dev/null
''',
    'nmcli': '#!/usr/bin/env bash\ncase "$*" in "-g RUNNING general") echo running ;; "-g DEVICE device") echo eth9 ;; esac\n',
    'arping': '#!/bin/sh\necho "arping from iputils 20250605"\n',
    'chronyd': '#!/bin/sh\nexit 0\n',
    'systemctl': '#!/bin/sh\n[ "$1" = is-active ] && exit 3\nexit 0\n',
    'timedatectl': '#!/bin/sh\necho yes\n',
}


class SetupStages(Base):
    def setup(self, *components, **extra):
        """setup.linux.sh --components COMPONENTS: (run, the sudo calls)."""
        (self.tmp / 'bin').mkdir(exist_ok=True)
        for name, text in SETUP_BIN.items():
            executable(self.tmp / 'bin' / name, text)
        (self.tmp / 'calls').write_text('')
        (self.tmp / 'etc').mkdir(exist_ok=True)
        (self.tmp / 'etc/chrony.conf').touch()
        env = self.env(ASTRO_VESSEL='a', FAKE_DIR=str(self.tmp), PATH=f'{self.tmp / "bin"}:{os.environ["PATH"]}',
                       ASTRO_CHRONY_CONF=str(self.tmp / 'etc/chrony.conf'), **extra)
        run = subprocess.run([str(ROOT / 'setup.linux.sh'), '--non-interactive', '--yes', '--components',
                              ','.join(components)], capture_output=True, text=True, env=env, timeout=120,
                             stdin=subprocess.DEVNULL)
        return run, (self.tmp / 'calls').read_text()

    def test_gateway_and_operator_time_are_refused_on_a_robot_computer(self):
        for component, extra, what in (('gateway', {}, 'the gateway stage'),
                                       ('clock', {'ASTRO_NTP_ALLOW': 'operator'}, 'the operator time role')):
            for env, why in ROBOT[:1] + ROBOT[5:6]:
                with self.subTest(component=component, why=why):
                    run, calls = self.setup(component, **extra, **env)
                    self.assertEqual(run.returncode, 1, run.stdout)
                    self.assertIn(f'Refusing {what}', run.stderr)
                    self.assertIn(why, run.stderr)
                    self.assertIn('Run it on the operator laptop instead', run.stderr)
                    self.assertEqual(calls, '')

    def test_the_override_and_a_robot_s_own_time_server(self):
        run, _ = self.setup('clock', ASTRO_NTP_ALLOW='lan', HW_HOSTNAME='a-pc')       # a-pc serves the LAN its time
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        env = self.env(ASTRO_VESSEL='a', FAKE_DIR=str(self.tmp), PATH=f'{self.tmp / "bin"}:{os.environ["PATH"]}',
                       HW_HOSTNAME='a-pc')
        run = subprocess.run([str(ROOT / 'setup.linux.sh'), '--non-interactive', '--yes', '--i-am-the-station',
                              '--components', 'gateway'], capture_output=True, text=True, env=env, timeout=120,
                             stdin=subprocess.DEVNULL)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('a-pc looks like a robot computer', run.stderr)

    def test_the_stage_installs_the_hook_with_this_profile_set_s_markers(self):
        run, calls = self.setup('gateway')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        hook = (self.tmp / 'installed/90-astro-gateway').read_text()
        self.assertNotIn('@', hook)
        for line in ("ROBOT_HOSTS='a-pc a-cam a-router b-pc'", "ROBOT_NAMES='a b'", 'to 10.0.1.0/24 ',
                     '+ipv4.addresses 10.0.1.2/24 ', 'arping -D -c 2 -w 3 -I "$dev" 10.0.1.2'):
            self.assertIn(line, hook)
        self.assertIn('sudo /etc/NetworkManager/dispatcher.d/90-astro-gateway eth9 up', calls)


    def test_the_gateway_address_may_be_on_the_link_network(self):
        """The hook claims it on the link network's interface; sharing the internet stays about the boat LAN."""
        tree = self.tmp / 'profiles'
        shutil.copytree(PROFILES, tree, symlinks=True)
        env = next(tree.glob('**/a/network.env'))
        text = re.sub('(?m)^GATEWAY_IP=.*', 'GATEWAY_IP=10.0.9.2', env.read_text())
        env.write_text(text + '\nLINK_SUBNET=10.0.9.0/24\n')
        run, _ = self.setup('gateway', ASTRO_PROFILES=str(tree))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        hook = (self.tmp / 'installed/90-astro-gateway').read_text()
        self.assertIn('to 10.0.9.0/24 ', hook)
        self.assertIn('+ipv4.addresses 10.0.9.2/24 ', hook)
        unit = (self.tmp / 'installed/astro-gateway.service').read_text()
        self.assertIn('-s 10.0.1.0/24 ! -o docker0', unit)
        self.assertNotIn('10.0.9', unit)
        env.write_text(text)
        run, calls = self.setup('gateway', ASTRO_PROFILES=str(tree))
        self.assertEqual(run.returncode, 2)
        self.assertIn('GATEWAY_IP 10.0.9.2 is in neither LAN_SUBNET nor LINK_SUBNET', run.stderr)
        self.assertEqual(calls, '')


# The hook's commands: nmcli keeps connection u1's addresses in FAKE_DIR/addrs; ip answers whether the link is
# on the LAN and which addresses this machine has; arping answers as FAKE_ARPING_RC says.
HOOK_BIN = {
    'nmcli': '''#!/usr/bin/env bash
echo "nmcli $*" >> "$FAKE_DIR/calls"
a=$FAKE_DIR/addrs
case "$*" in
    "-g GENERAL.CON-UUID device show eth9") echo u1 ;;
    "-g ipv4.addresses connection show uuid u1") paste -sd, "$a" | sed 's/,/, /g' ;;
    "-g ipv4.never-default connection show uuid u1") cat "$FAKE_DIR/never-default" ;;
    "connection modify uuid u1 +ipv4.addresses "*) echo "$6" >> "$a"; echo yes > "$FAKE_DIR/never-default" ;;
    "connection modify uuid u1 -ipv4.addresses "*) grep -vx -- "$6" "$a" > "$a.new"; mv "$a.new" "$a" ;;
esac
''',
    'ip': '''#!/usr/bin/env bash
case "$*" in
    "-4 -o addr show dev eth9 to "*) echo "3: eth9    inet 10.0.1.104/24 scope global eth9" ;;
    "-4 -o addr show") for a in $FAKE_ADDRS; do echo "3: eth9    inet $a scope global eth9"; done ;;
esac
''',
    'arping': '''#!/bin/sh
[ "$1" = -V ] && { echo "arping from ${FAKE_ARPING:-iputils} 20250605"; exit 0; }
echo "arping $*" >> "$FAKE_DIR/calls"
[ "${FAKE_ARPING_RC:-0}" != 1 ] || echo "Unicast reply from 10.0.1.2 [56:E2:03:5C:60:22]  0.811ms"
[ "${FAKE_ARPING_RC:-0}" != 2 ] || echo "arping: Device eth9 not available."
exit "${FAKE_ARPING_RC:-0}"
''',
    'logger': '#!/bin/sh\necho "logger $*" >> "$FAKE_DIR/calls"\n',
}
CLAIM = 'nmcli connection modify uuid u1 +ipv4.addresses 10.0.1.2/24 ipv4.never-default yes ipv6.never-default yes'
DROP = 'nmcli connection modify uuid u1 -ipv4.addresses 10.0.1.2/24'


class Hook(Base):
    setup = SetupStages.setup

    def setUp(self):
        super().setUp()
        run, _ = self.setup('gateway')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.hook = self.tmp / 'installed/90-astro-gateway'
        (self.tmp / 'hookbin').mkdir()
        for name, text in HOOK_BIN.items():
            executable(self.tmp / 'hookbin' / name, text)

    def link_up(self, held=False, mac=None, event='up', **extra):
        """The hook on eth9 (on the LAN at 10.0.1.104): (calls, u1's addresses after)."""
        (self.tmp / 'calls').write_text('')
        (self.tmp / 'addrs').write_text('10.0.1.104/24\n' + ('10.0.1.2/24\n' if held else ''))
        (self.tmp / 'never-default').write_text('yes\n' if held else 'no\n')
        if mac:
            self.nic('enp1s0', mac)
        env = self.env(FAKE_DIR=str(self.tmp), PATH=f'{self.tmp / "hookbin"}:{os.environ["PATH"]}',
                       **{'FAKE_ADDRS': '10.0.1.104/24', **extra})
        run = subprocess.run(['sh', str(self.hook), 'eth9', event], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        return (self.tmp / 'calls').read_text() + run.stderr, (self.tmp / 'addrs').read_text().split()

    def test_an_operator_laptop_claims_a_free_address(self):
        for host in LAPTOPS:
            with self.subTest(host=host):
                calls, addrs = self.link_up(HW_HOSTNAME=host)
                self.assertIn('arping -D -c 2 -w 3 -I eth9 10.0.1.2', calls)
                self.assertIn(CLAIM, calls)
                self.assertIn('nmcli device reapply eth9', calls)
                self.assertEqual(addrs, ['10.0.1.104/24', '10.0.1.2/24'])
        calls, addrs = self.link_up(held=True, event='dhcp4-change')          # already claimed: unchanged
        self.assertNotIn('modify', calls)
        self.assertEqual(addrs, ['10.0.1.104/24', '10.0.1.2/24'])
        calls, _ = self.link_up(event='down')
        self.assertEqual(calls, '')

    def test_never_over_another_holder(self):
        for rc, why in (('1', 'another computer answers for it (56:E2:03:5C:60:22)'),
                        ('2', 'arping could not check it: arping: Device eth9 not available.')):
            for held in (False, True):
                with self.subTest(why=why, held=held):
                    calls, addrs = self.link_up(held=held, FAKE_ARPING_RC=rc)
                    self.assertNotIn(CLAIM, calls)
                    self.assertIn(why, calls)
                    self.assertIn(f'logger -t astro-gateway {"removing" if held else "not claiming"} 10.0.1.2', calls)
                    self.assertEqual(addrs, ['10.0.1.104/24'])                 # a held claim is given up
        calls, addrs = self.link_up(FAKE_ARPING='Thomas Habets')              # another arping: -D is not DAD
        self.assertIn('no iputils arping', calls)
        self.assertEqual(addrs, ['10.0.1.104/24'])

    def test_never_on_a_robot_computer(self):
        hook_why = {'MAC': "MAC 02:aa:00:00:00:01 is a robot computer's", 'address': "address 10.0.1.11 is a robot computer's",
                    'device-tree': 'a device-tree model (a board computer)', 'a-pc': 'hostname a-pc is a robot computer',
                    'a-router': 'hostname a-router is a robot computer', 'a-spare': 'hostname a-spare names robot a',
                    'B_Spare': 'hostname B_Spare names robot b'}
        for extra, why in ROBOT:
            extra = dict(extra)
            if 'HW_ADDRS' in extra:
                extra['FAKE_ADDRS'] = extra.pop('HW_ADDRS')
            key = next(k for k in hook_why if k in why)
            for held in (False, True):
                with self.subTest(why=why, held=held):
                    calls, addrs = self.link_up(held=held, **extra)
                    self.assertIn(f'this is a robot computer ({hook_why[key]})', calls)
                    self.assertNotIn('arping -D', calls)
                    self.assertNotIn(CLAIM, calls)
                    self.assertEqual(DROP in calls, held)
                    self.assertEqual(addrs, ['10.0.1.104/24'])

    def test_a_link_off_the_boat_lan_is_left_alone(self):
        (self.tmp / 'hookbin/ip').write_text('#!/bin/sh\nexit 0\n')
        calls, addrs = self.link_up()
        self.assertEqual(calls, '')


if __name__ == '__main__':
    unittest.main()
