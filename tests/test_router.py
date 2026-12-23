"""hw.sh router against a fake DD-WRT (one file per NVRAM key) behind a fake ssh; no router is contacted."""
import base64
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ROOT / 'tests/data/profiles'                 # the fixture fleet, vessel a
ENV = dict(line.split('=', 1) for line in (PROFILES / 'a/network.env').read_text().splitlines()
           if line[:1].isalpha())

# Drops ssh options, logs the command and runs it with the fake nvram first on PATH; the router files the
# driver reads (dnsmasq.conf, the bridge's ports) come from $FAKE, never from this computer.
FAKE_SSH = r'''#!/usr/bin/env bash
while [[ $1 == -* ]]; do [[ $1 == -[poi] ]] && shift; shift; done
shift
printf '%s\n' "$*" >>"$FAKE/ssh.log"
cmd=${*//\/tmp\/dnsmasq/$FAKE/dnsmasq}
PATH="$FAKE/router:$PATH" exec sh -c "${cmd//\/sys\/class\/net/$FAKE/net}"
'''
FAKE_NVRAM = r'''#!/bin/sh
case $1 in
    get) [ -f "$FAKE/nv/$2" ] && cat "$FAKE/nv/$2"; exit 0 ;;
    set|unset|commit) echo "WRITE $*" >>"$FAKE/writes" ;;
    show) for f in "$FAKE"/nv/*; do printf '%s=%s\n' "${f##*/}" "$(cat "$f")"; done ;;
esac
'''


class FakeRouter(unittest.TestCase):
    profiles = PROFILES

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for path, text in (('bin/ssh', FAKE_SSH), ('router/nvram', FAKE_NVRAM),
                           ('router/setuserpasswd', '#!/bin/sh\necho "WRITE setuserpasswd" >>"$FAKE/writes"\n'),
                           ('router/reboot', '#!/bin/sh\necho "WRITE reboot" >>"$FAKE/writes"\n')):
            (self.tmp / path).parent.mkdir(exist_ok=True)
            (self.tmp / path).write_text(text)
            (self.tmp / path).chmod(0o755)
        (self.tmp / 'nv').mkdir()
        for key, value in (('os_version', 'r59468'), ('wl0_ssid', 'old'), ('lan_ipaddr', ENV['ROUTER_IP'])):
            (self.tmp / 'nv' / key).write_text(value)
        state = self.tmp / 'state'
        state.mkdir(mode=0o700)
        key = self.tmp / 'hostkey'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)], check=True)
        (state / 'known_hosts').write_text('%s %s' % (ENV['ROUTER_IP'], (self.tmp / 'hostkey.pub').read_text()))

    def hw(self, verb, *args, stdin=''):
        env = {**os.environ, 'PATH': '%s:%s' % (self.tmp / 'bin', os.environ['PATH']), 'FAKE': str(self.tmp),
               'ASTRO_PROFILES': str(self.profiles), 'ASTRO_VESSEL': 'a', 'ASTRO_SECRETS': '/nonexistent', 'ROUTER_ADMIN_PASSWORD': 'adminpass',
               'BOAT_WIFI_PASSWORD': 'wifipass1', 'ROUTER_PASSWORD': ''}
        return subprocess.run(['bash', str(ROOT / 'hw.sh'), 'router', verb, '--state-dir', str(self.tmp / 'state'), *args],
                              input=stdin, env=env, capture_output=True, text=True, timeout=60)

    def writes(self):
        path = self.tmp / 'writes'
        return path.read_text() if path.exists() else ''

    def use_profile(self, *lines):
        """The fixture fleet with its router.yaml's lan: line (and any extra top-level lines) replaced."""
        self.profiles = self.tmp / 'profiles'
        shutil.copytree(PROFILES, self.profiles, dirs_exist_ok=True)
        file = self.profiles / 'fleet/router.yaml'
        kept = [line for line in (PROFILES / 'fleet/router.yaml').read_text().splitlines()
                if not line.startswith('lan:')]
        file.write_text('\n'.join([*kept, *lines]) + '\n')


class Router(FakeRouter):
    def test_status_plan_and_verify_change_nothing(self):
        run = self.hw('status')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('Detected DD-WRT r59468 with radio(s): wl0', run.stdout)
        self.assertIn('lan_ipaddr=' + ENV['ROUTER_IP'], run.stdout)
        run = self.hw('plan')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('Router name / SSID  : example / example', run.stdout)
        self.assertIn('Auto-revert         : 300s after boot', run.stdout)
        self.assertIn('Time zone           : UTC', run.stdout)
        run = self.hw('verify')
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('verification failed', run.stderr)
        self.assertEqual(self.writes(), '')

    def test_apply_needs_the_typed_confirmation(self):
        run = self.hw('apply', stdin='yes\n')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('Cancelled without router changes', run.stdout)
        self.assertEqual(self.writes(), '')

    def test_no_verb_prints_usage_and_never_applies(self):
        env = {**os.environ, 'PATH': '%s:%s' % (self.tmp / 'bin', os.environ['PATH']), 'FAKE': str(self.tmp),
               'ASTRO_PROFILES': str(PROFILES), 'ASTRO_VESSEL': 'a', 'ASTRO_SECRETS': '/nonexistent', 'ROUTER_ADMIN_PASSWORD': 'adminpass',
               'BOAT_WIFI_PASSWORD': 'wifipass1', 'ROUTER_PASSWORD': ''}
        (self.tmp / 'ssh.log').unlink(missing_ok=True)
        run = subprocess.run(['bash', str(ROOT / 'hw.sh'), 'router'], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('Usage:', run.stdout)
        self.assertFalse((self.tmp / 'ssh.log').exists())     # no verb: usage, never apply

    def test_rollback_refuses_more_than_200_differing_keys(self):
        backups = self.tmp / 'state' / ENV['ROUTER_IP']
        backups.mkdir(mode=0o700, exist_ok=True)
        values = {'lan_ipaddr': ENV['ROUTER_IP'],
                  **{'extra_%d' % i: 'old' for i in range(201)}}
        (backups / 'nvram-20260101-000000.hex').write_text(''.join(
            '%s\t%s\n' % (key, (value.encode() + b'\n').hex())
            for key, value in values.items()))
        run = self.hw('rollback', stdin='1\nRESTORE\n')
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('more than 200 differing keys', run.stderr)
        self.assertIn('rc_startup could overflow NVRAM', run.stderr)
        self.assertNotIn('Type RESTORE', run.stderr)
        self.assertNotIn('restored and confirmed', run.stdout)
        self.assertEqual(self.writes(), '')

    def test_rollback_refuses_a_bad_backup_before_contacting_the_router(self):
        b64 = lambda value: base64.b64encode(value.encode() + b'\n').decode()
        cases = {'empty': ('', 'is empty'),
                 'empty-value': ('lan_ipaddr\t%s\nwl0_ssid\t\n' % b64(ENV['ROUTER_IP']), 'not KEY<TAB>VALUE'),
                 'no-tab': ('lan_ipaddr\t%s\nwl0_ssid\n' % b64(ENV['ROUTER_IP']), 'not KEY<TAB>VALUE'),
                 'bad-ip': ('lan_ipaddr\t%s\nwl0_ssid\t%s\n' % (b64('192.168.1.300'), b64('old')), 'no valid lan_ipaddr'),
                 'no-ip': ('wl0_ssid\t%s\n' % b64('old'), 'no valid lan_ipaddr')}
        backups = self.tmp / 'state' / ENV['ROUTER_IP']
        backups.mkdir(mode=0o700, exist_ok=True)
        for name, (text, message) in cases.items():
            with self.subTest(backup=name):
                for old in backups.glob('nvram-*'):
                    old.unlink()
                (backups / 'nvram-20260101-000000.b64').write_text(text)
                run = self.hw('rollback', stdin='1\nRESTORE\n')
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(message, run.stderr)
                self.assertNotIn('restored', run.stdout + run.stderr)
                self.assertFalse((self.tmp / 'ssh.log').exists())
                self.assertEqual(self.writes(), '')

    def test_a_gateway_that_is_the_router_itself_needs_wan_dhcp(self):
        self.use_profile('lan: {address: $ROUTER_IP, netmask: $NETMASK, gateway: $ROUTER_IP}')
        run = self.hw('plan')
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('Router and gateway addresses must differ', run.stderr)


class GatewayRouter(FakeRouter):
    """A fake router whose own WAN port is the LAN's way out (wan.proto dhcp)."""
    LAN = 'lan: {address: $ROUTER_IP, netmask: $NETMASK, gateway: $ROUTER_IP}'
    WAN = 'wan: {proto: dhcp, firewall: false, ssh: true}'

    def setUp(self):
        super().setUp()
        self.use_profile(self.LAN, self.WAN)
        self.good()

    def good(self):
        """A router that took this mode."""
        for key, value in {'lan_gateway': '0.0.0.0', 'wan_proto': 'dhcp', 'wk_mode': 'gateway', 'filter': 'off',
                           'remote_mgt_ssh': '1', 'wan_ifname': 'vlan2', 'lan_proto': 'dhcp', 'dhcpd_enable': '1',
                           'dnsmasq_enable': '1'}.items():
            (self.tmp / 'nv' / key).write_text(value + '\n')
        (self.tmp / 'nv/lan_ipaddr').write_text(ENV['ROUTER_IP'] + '\n')
        shutil.rmtree(self.tmp / 'net', ignore_errors=True)
        for port in ('vlan1', 'wlan0'):
            (self.tmp / 'net/br0/brif' / port).mkdir(parents=True)
        for name, text in (('pidof', 'exit 0'), ('ip', 'echo default via 172.16.9.1 dev vlan2')):
            (self.tmp / 'router' / name).write_text('#!/bin/sh\n%s\n' % text)
            (self.tmp / 'router' / name).chmod(0o755)
        leases = [lease.split('=') for lease in ENV['STATIC_LEASES'].strip('"').split()]
        (self.tmp / 'dnsmasq.conf').write_text(''.join(
            ['dhcp-range=br0,10.0.1.100,10.0.1.149,255.255.255.0,1440m\n',
             'dhcp-option=br0,3,%s\n' % ENV['ROUTER_IP'],
             *('dhcp-host=%s,%s,%s,1440m\n' % tuple(lease) for lease in leases)]))


class RouterIsTheGateway(GatewayRouter):
    def test_plan_and_verify_change_nothing(self):
        run = self.hw('plan', '--after', '172.16.9.7')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('Client gateway      : %s (this router)' % ENV['ROUTER_IP'], run.stdout)
        self.assertIn('WAN port is a DHCP client, NAT on; firewall off, ssh from the WAN side on', run.stdout)
        self.assertIn('After the reboot    : checked at 172.16.9.7', run.stdout)
        run = self.hw('verify')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn('WARN', run.stderr)
        self.assertEqual(self.writes(), '')

    def test_verify_finds_the_dnsmasq_config_where_newer_builds_keep_it(self):
        (self.tmp / 'dnsmasq').mkdir()
        (self.tmp / 'dnsmasq.conf').rename(self.tmp / 'dnsmasq/dnsmasq.conf')
        run = self.hw('verify')
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_verify_refuses_every_setting_that_would_break_this_mode(self):
        cases = {'wan_proto': ('disabled', 'not a DHCP client'), 'wk_mode': ('router', 'no NAT'),
                 'filter': ('on', 'Firewall'), 'remote_mgt_ssh': ('0', 'WAN-side ssh'),
                 'lan_gateway': (ENV['GATEWAY_IP'], 'gateway'), 'wan_ifname': ('', 'no WAN interface')}
        for key, (value, message) in cases.items():
            with self.subTest(key=key):
                self.good()
                (self.tmp / 'nv' / key).write_text(value + '\n')
                run = self.hw('verify')
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(message, run.stderr)

    def test_verify_refuses_a_wan_port_still_bridged_into_the_lan(self):
        (self.tmp / 'net/br0/brif/vlan2').mkdir()
        run = self.hw('verify')
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('vlan2) is still bridged into the LAN', run.stderr)

    def test_verify_passes_with_a_warning_when_nothing_is_plugged_into_the_wan_port(self):
        (self.tmp / 'router/ip').write_text('#!/bin/sh\n')
        run = self.hw('verify')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('No default route on the WAN port (vlan2)', run.stderr)

    def test_the_two_modes_never_verify_each_other(self):
        self.profiles = PROFILES
        run = self.hw('verify')
        self.assertNotEqual(run.returncode, 0)

    def test_a_forwarding_host_or_an_unknown_mode_is_refused(self):
        host = 'lan: {address: $ROUTER_IP, netmask: $NETMASK, gateway: $GATEWAY_IP}'
        for lines, message in (((host, self.WAN), 'lan.gateway must be lan.address'),
                               ((self.LAN, 'wan: {proto: pppoe}'), 'must be disabled or dhcp'),
                               ((self.LAN, 'wan: {proto: dhcp, firewall: maybe}'), 'true or false')):
            with self.subTest(message=message):
                self.use_profile(*lines)
                run = self.hw('plan')
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(message, run.stderr)


class RouterWithALink(GatewayRouter):
    """link: one switch port is the network between the boats, as it runs now and as it starts."""
    LINK = "link: {port: 5, address: 10.9.0.10, netmask: 255.255.255.0, routes: '10.0.2.0/24=10.9.0.20', fallback: 10.9.0.2}"

    def setUp(self):
        super().setUp()
        self.use_profile(self.LAN, self.WAN, self.LINK)

    def good(self):
        super().good()
        link = (ROOT / 'devices/router/ddwrt.link').read_text()
        for name, value in (('PORT', '5'), ('ADDRESS', '10.9.0.10'), ('NETMASK', '255.255.255.0'),
                            ('ROUTES', '10.0.2.0/24=10.9.0.20'), ('FALLBACK', '10.9.0.2')):
            link = link.replace('@%s@' % name, value)
        link = ''.join(line for line in link.splitlines(True) if not line.startswith('#'))
        (self.tmp / 'nv/boat_link').write_text(link)
        (self.tmp / 'nv/rc_startup').write_text('eval "$(nvram get boat_link)"\n')
        self.switch('0t 2 3 4', '0t 5')
        self.addresses('10.9.0.10/24', '10.0.2.0/24 via 10.9.0.20 dev vlan3')

    def tool(self, name, text):
        (self.tmp / 'router' / name).write_text('#!/bin/sh\n%s\n' % text)
        (self.tmp / 'router' / name).chmod(0o755)

    def switch(self, lan, link):
        self.tool('swconfig', 'case "$*" in *"vlan 1 get"*) echo "%s ";; *"vlan 3 get"*) echo "%s ";; esac' % (lan, link))

    def addresses(self, address, route):
        self.tool('ip', 'case "$*" in *vlan3) echo "    inet %s brd 10.9.0.255 scope global vlan3";; '
                        '*) echo "default via 172.16.9.1 dev vlan2 "; echo "%s ";; esac' % (address, route))

    def test_verify_refuses_a_link_that_is_not_the_profiles(self):
        nv = self.tmp / 'nv'
        cases = {'port still in the LAN: the boats merge': (lambda: self.switch('0t 2 3 4 5', '0t 5'), 'still in the LAN'),
                 'another port': (lambda: self.switch('0t 2 3 5', '0t 4'), "ports '0t 4', not on 5"),
                 'not running': (lambda: self.switch('0t 2 3 4 5', ''), "ports '', not on 5"),
                 'no address': (lambda: self.addresses('10.9.0.11/24', '10.0.2.0/24 via 10.9.0.20 dev vlan3'), 'does not hold'),
                 'no route': (lambda: self.addresses('10.9.0.10/24', '10.0.2.0/24 via 10.9.0.20 dev vlan2'), 'no route to 10.0.2.0/24'),
                 'gone after a restart': (lambda: (nv / 'rc_startup').write_text('\n'), 'gone after a restart'),
                 'another script': (lambda: (nv / 'boat_link').write_text('p=5 true\n'), "not this profile's")}
        for name, (spoil, message) in cases.items():
            with self.subTest(name):
                self.good()
                spoil()
                run = self.hw('verify')
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(message, run.stderr)

    def test_the_link_does_not_need_the_wan(self):
        ip = self.tmp / 'router/ip'
        ip.write_text(ip.read_text().replace('172.16.9.1 dev vlan2', '10.9.0.2 dev vlan3 metric 500'))
        run = self.hw('verify')
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_an_unnamed_port_is_the_one_the_router_uses(self):
        self.use_profile(self.LAN, self.WAN, self.LINK.replace('port: 5, ', ''))
        run = self.hw('plan')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('switch port 5, 10.9.0.10', run.stdout)
        run = self.hw('verify')
        self.assertEqual(run.returncode, 0, run.stderr)


if __name__ == '__main__':
    unittest.main()
