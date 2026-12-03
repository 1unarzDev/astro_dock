import json
from pathlib import Path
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

    def test_prebuild_takes_the_vessel_domain(self):
        """The vessel's network env names the domain (fixture a: 7), injected without PyYAML with the
        vessel itself; every other host keeps ROS 2's default 0 (a stale adapter, no vessel, no
        profiles, macOS without PyYAML); ASTRO_ROS_DOMAIN_ID and ASTRO_VESSEL still win when Compose starts."""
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
            env = {'PATH': linux, 'HOME': str(root), 'ASTRO_SECRETS': '/nonexistent',
                   'ASTRO_PROFILES': str(ROOT / 'tests/data/profiles'), 'HW_HOSTNAME': 'x', 'HW_SYSFS_NET': '/nonexistent'}
            prebuild = str(root / '.devcontainer/prebuild.sh')
            override = root / '.devcontainer/docker-compose.override.yml'
            compose = ['docker', 'compose', '-f', str(root / '.devcontainer/docker-compose.yml'),
                       '-f', str(override), 'config', '--format', 'json']

            warnings = []

            def config(key='ROS_DOMAIN_ID', **extra):
                result = subprocess.run(compose, env={**env, **extra}, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                dev = json.loads(result.stdout)['services']['dev']
                return names(dev) if key == 'names' else dev['environment'].get(key)

            def domain(vessel, **extra):
                run = subprocess.run(['bash', prebuild], env={**env, **vessel}, capture_output=True, text=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                warnings.append(run.stderr)
                return config(**extra)
            # A stale adapter (pulled, prebuild not rerun) has no domain: ROS 2's default.
            shutil.copy(root / '.devcontainer/docker-compose.override.linux.yml', override)
            self.assertEqual(config(), '0')
            self.assertEqual(domain({'ASTRO_VESSEL': 'a'}), '7')
            self.assertNotIn('WARNING', warnings[-1])
            # The profile's container names (hosts.yaml container:) through .devcontainer/.env; the environment wins.
            self.assertEqual(config('names'), ('fixture_dev', 'fixture=127.0.1.1', 'fixture'))
            self.assertTrue((root / '.config/fixture').is_dir())
            self.assertEqual(config('names', ASTRO_CONTAINER='mine')[0], 'mine')
            # ASTRO_ALIAS names the alias; ASTRO_HOSTNAME (this machine's name) leaves it alone.
            self.assertEqual(config('names', ASTRO_ALIAS='team')[1], 'team=127.0.1.1')
            self.assertEqual(config('names', ASTRO_HOSTNAME='laptop')[1], 'fixture=127.0.1.1')
            # A profile hw.sh rejects falls back to the generic names, and says so with hw.sh's reason.
            domain({'ASTRO_VESSEL': 'a', 'HW_CONTAINER_NAME': 'a b'})
            self.assertIn("container.name 'a b' is not a plain name", warnings[-1])
            self.assertIn('WARNING: hw.sh hosts compose failed', warnings[-1])
            self.assertEqual(config('names')[0], 'astro_dev')
            self.assertEqual(domain({'ASTRO_VESSEL': 'a'}, ASTRO_ROS_DOMAIN_ID='99'), '99')
            # The container keeps the vessel this host resolved (also off its LAN); Compose's ASTRO_VESSEL wins.
            self.assertEqual(config('ASTRO_VESSEL'), 'a')
            # The fixture lies outside this checkout, so the container cannot see it: no paths to it.
            self.assertIsNone(config('ASTRO_REGISTRY'))
            self.assertIsNone(config('ASTRO_NETWORK_ENV'))
            self.assertEqual(config('ASTRO_VESSEL', ASTRO_VESSEL='b'), 'b')
            # An unregistered hostname names no host; a registry host (by hostname) is the container's ASTRO_HOST.
            self.assertIsNone(config('ASTRO_HOST'))
            self.assertEqual(domain({'HW_HOSTNAME': 'a-pc'}), '7')
            self.assertEqual(config('ASTRO_HOST'), 'a-pc')
            self.assertEqual(config('ASTRO_HOST', ASTRO_HOST='op'), 'op')
            self.assertEqual(domain({'ASTRO_VESSEL': 'b'}), '0')    # a vessel env without ROS_DOMAIN_ID: no warning
            self.assertNotIn('WARNING', warnings[-1])
            # No vessel (an operator laptop off the LAN, or --host without a vessel): 0, said, and the override wins.
            self.assertEqual(domain({}), '0')
            self.assertIsNone(config('ASTRO_VESSEL'))
            self.assertIn('WARNING: This host resolves no vessel (see ./hw.sh whoami): [ERROR] No vessel for this machine', warnings[-1])
            self.assertIn('ASTRO_ROS_DOMAIN_ID', warnings[-1])
            self.assertIn('ASTRO_VESSEL', warnings[-1])
            self.assertEqual(domain({}, ASTRO_ROS_DOMAIN_ID='5'), '5')
            # macOS: the mac adapter (its own environment block) takes the vessel's domain without PyYAML ...
            self.assertEqual(domain({'ASTRO_VESSEL': 'a', 'PATH': stubs('mac-yaml', 'Darwin')}), '7')
            # ... and without PyYAML hw.sh says so, and the fleet default stays.
            self.assertEqual(domain({'ASTRO_VESSEL': 'a', 'PATH': mac}), '0')
            self.assertIn('PyYAML is missing', warnings[-1])
            # No profiles at all (a generic checkout): astro_dock's default, said once, no warning.
            self.assertEqual(domain({'ASTRO_PROFILES': '', 'ASTRO_PROFILES_CONFIG': '/nonexistent'}), '0')
            self.assertNotIn('WARNING', warnings[-1])
            self.assertEqual(config('names')[0], 'astro_dev')     # and the generic names again

    def test_every_process_gets_the_vessel_registry(self):
        """The vessel's registry and network env reach a run.yaml-managed shell (whose ros_net returns early)
        and, as container paths in Compose's environment, a process no shell starts (docker exec without bash,
        a container without BASH_ENV): the registry lists every host of the vessel either way."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name in ('.devcontainer', 'config', 'devices'):
                shutil.copytree(ROOT / name, root / name, symlinks=True, ignore=shutil.ignore_patterns('__pycache__'))
            shutil.copy(ROOT / 'hw.sh', root / 'hw.sh')
            shutil.copytree(ROOT / 'tests/data/profiles', root / 'profiles')     # this checkout's profile set
            stubs = root / 'stubs'
            stubs.mkdir()
            (stubs / 'uname').write_text('#!/bin/sh\ncase "$1" in -s) echo Linux;; -m) echo x86_64;; -n) echo testhost;; esac\n')
            (stubs / 'getent').write_text('#!/bin/sh\nexit 0\n')
            for stub in ('uname', 'getent'):
                (stubs / stub).chmod(0o755)
            for tool in ('bash', 'dirname', 'basename', 'mktemp', 'cp', 'sed', 'cut', 'rm', 'mv', 'docker', 'mkdir',
                         'grep', 'tr', 'awk', 'python3', 'git', 'head', 'tail'):
                (stubs / tool).symlink_to('/usr/bin/' + tool)
            env = {'PATH': str(stubs), 'HOME': str(root), 'ASTRO_SECRETS': '/nonexistent',
                   'ASTRO_PROFILES_CONFIG': '/nonexistent', 'HW_HOSTNAME': 'x', 'HW_SYSFS_NET': '/nonexistent',
                   'ASTRO_VESSEL': 'a'}
            override = root / '.devcontainer/docker-compose.override.yml'
            hosts = {'a-pc', 'a-cam', 'op', 'a-router'}

            def container(**extra):
                run = subprocess.run(['bash', str(root / '.devcontainer/prebuild.sh')], env=env, capture_output=True,
                                     text=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                compose = ['docker', 'compose', '-f', str(root / '.devcontainer/docker-compose.yml'), '-f',
                           str(override), 'config', '--format', 'json']
                result = subprocess.run(compose, env={**env, **extra}, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)['services']['dev']['environment']

            def registry_hosts(values):
                """A process started with only Compose's environment (paths mapped from the workspace mount)."""
                mapped = {k: v.replace(WS, str(root)) for k, v in values.items()
                          if k in ('ROS_WS', 'ASTRO_REGISTRY', 'ASTRO_NETWORK_ENV')}
                read = ('import os, yaml; print(" ".join(sorted(yaml.safe_load(open(os.environ["ASTRO_REGISTRY"]))'
                        '["hosts"])), open(os.environ["ASTRO_NETWORK_ENV"]).read().count("ROS_DOMAIN_ID=7"))')
                run = subprocess.run(['env', '-i', 'PATH=/usr/bin:/bin', *(f'{k}={v}' for k, v in mapped.items()),
                                      'python3', '-c', read], capture_output=True, text=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                return run.stdout.split()

            for managed in (False, True):
                with self.subTest(managed=managed):
                    if managed:    # the operator's run.yaml, in the config directory prebuild made
                        (next((root / '.config').iterdir()) / 'run.yaml').write_text('{}\n')
                    # The host's own values are host paths: Compose's environment never replaces the container's.
                    values = container(ASTRO_REGISTRY='/host/devices.yaml', ASTRO_NETWORK_ENV='/host/network.env')
                    self.assertEqual(values.get('ASTRO_RUN_MANAGED'), '1' if managed else None)
                    self.assertEqual(values['ASTRO_REGISTRY'], WS + '/profiles/a/devices.yaml')
                    self.assertEqual(values['ASTRO_NETWORK_ENV'], WS + '/profiles/a/network.env')
                    self.assertEqual(values['TETHER_MAP'], f'{WS}/profiles/fleet/pins.yaml:{WS}/profiles/a/pins.yaml')
                    self.assertEqual(registry_hosts(values), sorted(hosts) + ['1'])
            # A managed shell (ASTRO_RUN_MANAGED: ros_net returns at once) exports them too.
            shell = subprocess.run(
                ['env', '-i', 'PATH=/usr/bin:/bin', f'HOME={root}', f'ROS_WS={root}', 'ASTRO_RUN_MANAGED=1',
                 'ASTRO_BANNER=0', *(f'{k}={env[k]}' for k in ('ASTRO_SECRETS', 'ASTRO_PROFILES_CONFIG',
                                                              'HW_HOSTNAME', 'HW_SYSFS_NET', 'ASTRO_VESSEL')),
                 'bash', '-c', '. "$ROS_WS/.devcontainer/dev.bashrc"; env | grep "^\\(ASTRO_REGISTRY\\|ASTRO_NETWORK_ENV\\|TETHER_MAP\\)=" | sort'],
                capture_output=True, text=True)
            self.assertEqual(shell.stdout.split(), [f'ASTRO_NETWORK_ENV={root}/profiles/a/network.env',
                                                    f'ASTRO_REGISTRY={root}/profiles/a/devices.yaml',
                                                    f'TETHER_MAP={root}/profiles/fleet/pins.yaml:{root}/profiles/a/pins.yaml'],
                             shell.stderr)

    def resolve(self, text, env=None):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'run.yaml'
            path.write_text(text)
            return run_env.resolve([ROOT / 'config/run.yaml', path], env or {})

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
