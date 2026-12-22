import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.devcontainer'))
import run_env  # noqa: E402

WS = run_env.WS
USER_HOME = str(Path(WS).parent)               # the container user's home


def names(dev):
    """(container name, the base hostname alias, astro's config dir under the mounted ~/.config) of a rendered
    dev service; the user's whole ~/.config is the one config mount."""
    assert [v['target'] for v in dev['volumes'] if v['target'].startswith(USER_HOME + '/.config')] == \
        [USER_HOME + '/.config']
    return dev['container_name'], dev['extra_hosts'][0], dev['environment']['ASTRO_CONFIG_DIR']


class RunEnvTest(unittest.TestCase):
    def test_prebuild_projects_env_into_compose(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('.devcontainer', 'config', 'devices'):
                shutil.copytree(ROOT / name, root / name, symlinks=True, ignore=shutil.ignore_patterns('__pycache__'))
            stubs = root / 'stubs'
            stubs.mkdir()
            (stubs / 'uname').write_text('#!/bin/sh\ncase "$1" in -s) echo Linux;; -m) echo x86_64;; -n) echo testhost;; esac\n')
            (stubs / 'uname').chmod(0o755)
            (stubs / 'getent').write_text('#!/bin/sh\nexit 0\n')
            (stubs / 'getent').chmod(0o755)
            for name in ('bash', 'dirname', 'mktemp', 'cp', 'sed', 'cut', 'rm', 'mv', 'python3', 'docker', 'mkdir',
                         'head', 'tail'):
                (stubs / name).symlink_to('/usr/bin/' + name)
            selection = root / 'run.yaml'
            selection.write_text('ros: {domain_id: 73, discovery_range: LOCALHOST}\n'
                                 'data: {root: ' + WS + '/bags/experiment}\n')
            env = {'PATH': str(stubs), 'HOME': str(root), 'ASTRO_RUN_CONFIG': str(selection)}
            prebuild = str(root / '.devcontainer/prebuild.sh')
            run = subprocess.run(['bash', prebuild], env=env, capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            compose = ['docker', 'compose', '-f', str(root / '.devcontainer/docker-compose.yml'),
                       '-f', str(root / '.devcontainer/docker-compose.override.yml'), 'config', '--format', 'json']
            result = subprocess.run(compose, env={**env, 'ASTRO_ROS_DOMAIN_ID': '99'}, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            dev = json.loads(result.stdout)['services']['dev']
            values = dev['environment']
            # No profile: docker-compose.yml's generic names (prebuild names the hostname after the device).
            self.assertEqual(names(dev), ('astro_dev', 'astro=127.0.1.1', 'astro'))
            self.assertTrue((root / '.config/astro').is_dir())
            self.assertEqual(values['ROS_DOMAIN_ID'], '73')
            self.assertEqual(values['ROS_AUTOMATIC_DISCOVERY_RANGE'], 'LOCALHOST')
            self.assertEqual(values['ASTRO_RUN_PINNED'], 'ROS_DOMAIN_ID ROS_AUTOMATIC_DISCOVERY_RANGE')   # run.yaml set them
            self.assertEqual(run_env.pinned([ROOT / 'config/run.yaml'], {}), [])     # the baseline alone sets neither
            self.assertEqual(values['ASTRO_DATA'], WS + '/bags/experiment')
            self.assertEqual(values['RMW_IMPLEMENTATION'], 'rmw_fastrtps_cpp')
            override = root / '.devcontainer/docker-compose.override.yml'
            previous = override.read_bytes()
            selection.write_text('ros: {domain_id: false}\n')
            bad = subprocess.run(['bash', prebuild], env=env, capture_output=True)
            self.assertNotEqual(bad.returncode, 0)
            self.assertEqual(override.read_bytes(), previous)

    def test_dev_names_follow_compose(self):
        """lib.sh hw_dev_name resolves as Compose does: the environment, else .env, else docker-compose.yml's default."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.devcontainer').mkdir()
            compose = (ROOT / '.devcontainer/docker-compose.yml').read_text()
            (root / '.devcontainer/docker-compose.yml').write_text(
                compose.replace('${ASTRO_CONTAINER:-', '${ASTRO_CONTAINER:-other_'))

            def name(*var, **env):
                run = subprocess.run(['bash', '-c', 'source "$1"; hw_dev_name "$2" "${@:3}"', '_',
                                      str(ROOT / 'devices/lib.sh'), str(root), *var],
                                     env={'PATH': '/usr/bin:/bin', **env}, capture_output=True, text=True)
                return run.stdout
            self.assertTrue(name().startswith('other_'))
            self.assertEqual(name('ASTRO_CONFIG_DIR'), 'astro')
            (root / '.devcontainer/.env').write_text('# comment\nASTRO_CONTAINER=from_env\n')
            self.assertEqual(name(), 'from_env')
            self.assertEqual(name(ASTRO_CONTAINER='mine'), 'mine')

    def test_prebuild_pins_only_the_robot(self):
        """prebuild writes the robot this host resolves (ASTRO_ROBOT, without PyYAML too) and nothing else of it:
        the ROS domain, network env and registry stay ROS 2's default / unset for the dev shell to resolve. A
        host without a robot says why; Compose's ASTRO_ROBOT and ASTRO_ROS_DOMAIN_ID still win."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('.devcontainer', 'config', 'devices'):
                shutil.copytree(ROOT / name, root / name, symlinks=True, ignore=shutil.ignore_patterns('__pycache__'))
            shutil.copy(ROOT / 'hw.sh', root / 'hw.sh')

            def stubs(name, system, python='/usr/bin/python3'):
                path = root / name
                path.mkdir()
                (path / 'uname').write_text('#!/bin/sh\ncase "$1" in -s) echo %s;; -m) echo x86_64;; -n) echo testhost;; esac\n'
                                            % system)
                (path / 'getent').write_text('#!/bin/sh\nexit 0\n')
                (path / 'python3').write_text('#!/bin/sh\nexec %s "$@"\n' % python)
                for stub in ('uname', 'getent', 'python3'):
                    (path / stub).chmod(0o755)
                for tool in ('bash', 'dirname', 'basename', 'mktemp', 'cp', 'sed', 'cut', 'rm', 'mv', 'docker',
                             'mkdir', 'grep', 'tr', 'awk', 'head', 'tail'):
                    (path / tool).symlink_to('/usr/bin/' + tool)
                return str(path)
            # macOS: no PyYAML (an import of yaml fails).
            noyaml = root / 'python3-noyaml'
            noyaml.write_text('#!/bin/sh\n[ "$1" = -I ] && shift\nexec /usr/bin/python3 -I -c '
                              '\'import runpy, sys; sys.modules["yaml"] = None; sys.argv = sys.argv[1:]; '
                              'runpy.run_path(sys.argv[0], run_name="__main__")\' "$@"\n')
            noyaml.chmod(0o755)
            linux, mac = stubs('linux', 'Linux'), stubs('mac', 'Darwin', python=str(noyaml))
            env = {'PATH': linux, 'HOME': str(root), 'ASTRO_SECRETS': '/nonexistent', 'ASTRO_NO_PULL': '1',
                   'ASTRO_PROFILES': str(ROOT / 'tests/data/profiles'), 'HW_HOSTNAME': 'x', 'HW_SYSFS_NET': '/nonexistent'}
            prebuild = str(root / '.devcontainer/prebuild.sh')
            override = root / '.devcontainer/docker-compose.override.yml'
            compose = ['docker', 'compose', '-f', str(root / '.devcontainer/docker-compose.yml'),
                       '-f', str(override), 'config', '--format', 'json']

            def container(robot, **compose_env):
                """prebuild with ROBOT's environment, then (warnings, the dev service's environment)."""
                run = subprocess.run(['bash', prebuild], env={**env, **robot}, capture_output=True, text=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                result = subprocess.run(compose, env={**env, **compose_env}, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return run.stderr, json.loads(result.stdout)['services']['dev']['environment']

            warnings, values = container({'ASTRO_ROBOT': 'a'})
            self.assertNotIn('WARNING', warnings)
            self.assertEqual(values['ASTRO_ROBOT'], 'a')
            self.assertEqual(values['ROS_DOMAIN_ID'], '0')
            for pinned in ('ASTRO_VESSEL', 'ASTRO_NETWORK_ENV', 'ASTRO_REGISTRY', 'TETHER_MAP'):
                self.assertNotIn(pinned, values)
            self.assertEqual(container({'ASTRO_VESSEL': 'a'})[1]['ASTRO_ROBOT'], 'a')        # the old name
            _, values = container({'ASTRO_ROBOT': 'a'}, ASTRO_ROBOT='b', ASTRO_ROS_DOMAIN_ID='5')
            self.assertEqual((values['ASTRO_ROBOT'], values['ROS_DOMAIN_ID']), ('b', '5'))
            # An unregistered hostname names no host; a registry host (by hostname) is the container's ASTRO_HOST.
            _, values = container({'HW_HOSTNAME': 'a-pc'})
            self.assertEqual((values['ASTRO_HOST'], values['ASTRO_ROBOT']), ('a-pc', 'a'))
            # No robot (an operator laptop off the LAN, or --host without one): said, with how to set one.
            warnings, values = container({})
            self.assertNotIn('ASTRO_ROBOT', values)
            self.assertIn('WARNING: This host resolves no robot (see ./hw.sh whoami): [ERROR] No robot for this machine',
                          warnings)
            self.assertIn('ASTRO_ROBOT=NAME', warnings)
            # macOS without PyYAML: hw.sh says so and the container gets no robot.
            warnings, values = container({'ASTRO_ROBOT': 'a', 'PATH': mac})
            self.assertIn('PyYAML is missing', warnings)
            self.assertNotIn('ASTRO_ROBOT', values)
            # A profile hw.sh rejects falls back to the generic names, and says so with hw.sh's reason.
            warnings, _ = container({'ASTRO_ROBOT': 'a', 'HW_CONTAINER_NAME': 'a b'})
            self.assertIn("container.name 'a b' is not a plain name", warnings)
            self.assertIn('WARNING: hw.sh hosts compose failed', warnings)

    def test_the_dev_shell_takes_its_robots_environment(self):
        """dev.bashrc resolves the robot's environment (astro env) once per shell tree, again when ASTRO_ROBOT
        names another robot; an older container's pins (ASTRO_VESSEL + its paths) stay; a run.yaml-managed shell
        takes the robot's domain and discovery range unless its run.yaml set them (ASTRO_RUN_PINNED), never 0."""
        profiles = ROOT / 'tests/data/profiles'

        def shell(**env):
            base = {'PATH': '/usr/bin:/bin', 'HOME': '/nonexistent', 'ROS_WS': str(ROOT), 'ASTRO_BANNER': '0',
                    'ASTRO_SECRETS': '/nonexistent', 'ASTRO_PROFILES': str(profiles), 'HW_HOSTNAME': 'x',
                    'HW_SYSFS_NET': '/nonexistent', 'ASTRO_RUN_MANAGED': '1'}
            run = subprocess.run(['bash', '-c', '. "$ROS_WS/.devcontainer/dev.bashrc"; env'], env={**base, **env},
                                 capture_output=True, text=True)
            return dict(line.split('=', 1) for line in run.stdout.splitlines() if '=' in line)

        a = shell(ASTRO_ROBOT='a', ASTRO_RUN_MANAGED='')
        self.assertEqual((a['ROS_DOMAIN_ID'], a['ASTRO_NETWORK_ENV'], a['ASTRO_REGISTRY'], a['TETHER_MAP']),
                         ('7', str(profiles / 'a/network.env'), str(profiles / 'a/devices.yaml'),
                          f'{profiles}/fleet/pins.yaml:{profiles}/a/pins.yaml'))
        old = shell(ASTRO_VESSEL='a', ROS_DOMAIN_ID='7', ASTRO_NETWORK_ENV='/pinned/network.env')
        self.assertEqual((old['ASTRO_ROBOT'], old['ASTRO_NETWORK_ENV']), ('a', '/pinned/network.env'))
        switched = shell(ASTRO_ROBOT='b', ASTRO_VESSEL='a', ASTRO_NETWORK_ENV='/pinned/network.env')
        self.assertEqual(switched['ASTRO_NETWORK_ENV'], str(profiles / 'b/network.env'))
        managed = shell(ASTRO_ROBOT='a', ROS_DOMAIN_ID='0', ASTRO_RUN_PINNED='')
        self.assertEqual((managed['ROS_DOMAIN_ID'], managed['ASTRO_REGISTRY']), ('7', str(profiles / 'a/devices.yaml')))
        pinned = shell(ASTRO_ROBOT='a', ROS_DOMAIN_ID='3', ROS_AUTOMATIC_DISCOVERY_RANGE='LOCALHOST',
                       ASTRO_RUN_PINNED='ROS_DOMAIN_ID ROS_AUTOMATIC_DISCOVERY_RANGE')
        self.assertEqual((pinned['ROS_DOMAIN_ID'], pinned['ROS_AUTOMATIC_DISCOVERY_RANGE']), ('3', 'LOCALHOST'))


    def resolve(self, text, env=None):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'run.yaml'
            path.write_text(text)
            return run_env.resolve([ROOT / 'config/run.yaml', path], env or {})

    def test_the_default_dds_profile_has_no_shared_memory(self):
        # Fast DDS sleeps 0.33 s or more in a publishing thread when a new peer's shared-memory port isn't ready, so any
        # starting ROS program could freeze a running driver. A package that needs it opts in from its launch files.
        text = re.sub('<!--.*?-->', '', (ROOT / 'config/fastdds.xml').read_text(), flags=re.S)
        self.assertEqual(re.findall('<type>(.*?)</type>', text), ['UDPv4'])
        self.assertIn('<useBuiltinTransports>false</useBuiltinTransports>', text)

    def test_strict_refusals(self):
        for text in ('ros: {domain_id: 1, domain_id: 2}', 'ros: &a {domain_id: 1}', 'ros: {<<: {domain_id: 1}}',
                     'ros: {domain_id: 1.5}', 'ros: {nope: 1}', 'data: {root: ' + WS + '/$HOME}',
                     'data: {root: ' + WS + '/../x}'):
            with self.subTest(text), self.assertRaises(ValueError):
                self.resolve(text)

    def test_overrides_and_baseline(self):
        self.assertEqual(self.resolve('{}')['data.root'], WS + '/bags')          # relative: under ROS_WS
        self.assertEqual(self.resolve('data: {root: runs/x}')['data.root'], WS + '/runs/x')
        self.assertEqual(self.resolve('{}', {'ASTRO_DATA': WS + '/y'})['data.root'], WS + '/y')
        with self.assertRaises(ValueError):
            self.resolve('data: {root: ../x}')
        self.assertEqual(self.resolve('{}', {'ROS_DOMAIN_ID': '81'})['ros.domain_id'], 81)
        for env in ({'ROS_DOMAIN_ID': '1', 'ASTRO_ROS_DOMAIN_ID': '2'}, {'ASTRO_DATA': ''},
                    {'RMW_IMPLEMENTATION': 'x'}, {'ROS_DOMAIN_ID': '999'}):
            with self.subTest(env), self.assertRaises(ValueError):
                self.resolve('{}', env)
        # A session override cannot hide a bad baseline.
        with self.assertRaises(ValueError):
            self.resolve('ros: {domain_id: 999}', {'ROS_DOMAIN_ID': '5'})
