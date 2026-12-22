"""JetPack 7 (L4T R39) on a board: prebuild.sh's adapter and image build, and setup.linux.sh's gpu and compose stages.

Runs the real scripts from a scratch checkout with the board's paths (/etc/nv_tegra_release, the device tree,
extlinux.conf, systemd's directory) moved into it. PATH holds only stand-ins and harmless tools, and sudo runs only
file commands, so nothing here reaches this machine's docker, services or boot files.
"""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
R39 = '# R39 (release), REVISION: 2.1, GCID: 46758480, BOARD: generic, EABI: aarch64\n'
R36 = '# R36 (release), REVISION: 4.7, GCID: 42132812, BOARD: generic, EABI: aarch64\n'
OLD, NEW = 'firmware_class.path=/etc/firmware', 'firmware_class.path=/usr/lib/firmware'
APPEND = '      APPEND ${cbootargs} root=PARTUUID=659b rw rootwait console=ttyTCU0,115200 %s fbcon=map:0 efi=runtime \n'
# JetPack 7.2's own file, shortened.
CONF = ('TIMEOUT 30\nDEFAULT primary\n\nMENU TITLE L4T boot options\n\nLABEL primary\n      MENU LABEL primary kernel\n'
        '      LINUX /boot/Image\n      INITRD /boot/initrd\n' + APPEND +
        '\n# LABEL backup\n#    LINUX /boot/Image.backup\n#    APPEND ${cbootargs}\n')
# The daemon answers only with DAEMON=ok or under sg (JOINED): this login lacks the docker group. BUILD=ok builds.
DOCKER = '''#!/usr/bin/env bash
echo "docker $*" >> "$T/log"
case "$*" in
    "compose version") exit 0 ;;
    "buildx version") [[ -z $NO_BUILDX ]]; exit ;;
    *"config --images dev") echo "$IMAGE"; exit 0 ;;
esac
[[ $DAEMON == ok || $JOINED == 1 ]] || { echo "permission denied while trying to connect to the docker API" >&2; exit 1; }
case "$*" in
    "compose "*" build "*) [[ $BUILD == ok ]] || { echo "failed to resolve source metadata" >&2; exit 17; }; touch "$T/image" ;;
    "image inspect astro-jetson-jp7:local") [[ -e $T/image ]]; exit ;;
    *inspect*) exit 1 ;;
esac
exit 0
'''
STUBS = {
    'docker': DOCKER,
    # Only file commands run. CUT: the write of the new boot file ends early, as on a full disk; FAIL: this command fails.
    'sudo': '''#!/usr/bin/env bash
echo "sudo $*" >> "$T/log"
[[ -z $FAIL || $1 != "$FAIL" ]] || { echo "$1: failed" >&2; exit 1; }
case "$1" in cp|mv|rm|mkdir|tee) "$@" || exit ;; esac
[[ -z $CUT || $1 != cp || ${@: -1} != *.new ]] || truncate -s 90 "${@: -1}"
''',
    'sg': '#!/usr/bin/env bash\necho "sg $*" >> "$T/log"\n[[ $1 == docker && $2 == -c ]] || exit 9\nJOINED=1 exec sh -c "$3"\n',
    # The login's groups, and with a user name the ones the account has now.
    'id': '#!/bin/sh\ncase "$*" in -nG) echo "$GROUPS_NOW" ;; "-nG "*) echo "$GROUPS_DB" ;; *) echo 1000 ;; esac\n',
    'uname': '#!/bin/sh\ncase "$1" in -s) echo Linux ;; -n) echo board ;; *) echo "${MACHINE:-aarch64}" ;; esac\n',
    'nvidia-ctk': '#!/bin/sh\nexit 0\n',
    'nvidia-smi': '#!/bin/sh\nexit 0\n',
}
KEEP_OUT = {*STUBS, 'crane', 'snap', 'rpm-ostree', 'bootc', 'systemctl', 'loginctl', 'nmcli', 'pacman', 'apt-get', 'dnf',
            'podman', 'sync', 'reboot', 'shutdown'}


def executable(path, text):
    path.write_text(text)
    path.chmod(0o755)


class Board(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tools = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tools.cleanup)
        cls.tools = Path(tools.name)
        for tool in Path('/usr/bin').iterdir():
            if tool.name not in KEEP_OUT:
                (cls.tools / tool.name).symlink_to(tool)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name)
        self.ws, self.bin = self.t / 'ws', self.t / 'bin'
        for name in ('.devcontainer', 'config', 'devices'):
            shutil.copytree(ROOT / name, self.ws / name, symlinks=True, ignore=shutil.ignore_patterns(
                '__pycache__', '.env', 'docker-compose.override.yml'))
        shutil.copy(ROOT / 'hw.sh', self.ws)
        self.release, self.conf = self.t / 'nv_tegra_release', self.t / 'extlinux/extlinux.conf'
        self.units, self.firmware = self.t / 'systemd', self.t / 'firmware'
        (self.t / 'model').write_text('NVIDIA Jetson Orin Nano Developer Kit\0')
        self.conf.parent.mkdir()
        self.conf.write_text(CONF % OLD)
        self.firmware.mkdir()
        self.release.write_text(R39)
        self.bin.mkdir()
        for name, text in STUBS.items():
            executable(self.bin / name, text)
        self.move('setup.linux.sh', ('/etc/nv_tegra_release', self.release), ('/boot/extlinux/extlinux.conf', self.conf),
                  ('/etc/systemd/system', self.units), ('/usr/lib/firmware/nvidia/ga10b', self.firmware),
                  ('/etc/docker/daemon.json', self.t / 'daemon.json'), ('/proc/device-tree', self.t / 'none'))
        self.move('.devcontainer/prebuild.sh', ('/etc/nv_tegra_release', self.release),
                  ('/proc/device-tree/model', self.t / 'model'), ('/etc/rpi-issue', self.t / 'none'))

    def move(self, script, *paths):
        text = (ROOT / script).read_text()
        for old, new in paths:
            self.assertIn(old, text)
            text = text.replace(old, str(new))
        executable(self.ws / script, text)

    def run_script(self, script, *args, **env):
        """(run, the docker, sudo and sg calls). By default docker answers and builds."""
        (self.t / 'log').write_text('')
        run = subprocess.run([str(self.ws / script), *args], capture_output=True, text=True, timeout=60,
                             stdin=subprocess.DEVNULL, env={
                                 'PATH': f'{self.bin}:{self.tools}', 'HOME': str(self.t), 'USER': 'pilot', 'T': str(self.t),
                                 'GROUPS_NOW': 'pilot docker', 'GROUPS_DB': 'pilot docker', 'DAEMON': 'ok', 'BUILD': 'ok',
                                 'IMAGE': 'astro-jetson-jp7:local', 'FAIL': '', 'CUT': '', 'NO_BUILDX': '', 'JOINED': '',
                                 'ASTRO_SECRETS': '/nonexistent', 'HW_SYSFS_NET': '/nonexistent', 'HW_HOSTNAME': 'x', **env})
        return run, (self.t / 'log').read_text().splitlines()

    def setup_stages(self, components, *args, **env):
        return self.run_script('setup.linux.sh', '--non-interactive', '--yes', '--components', components, *args, **env)


class Prebuild(Board):
    def prebuild(self, **env):
        run, calls = self.run_script('.devcontainer/prebuild.sh', **env)
        return run, [c for c in calls if ' build ' in c]

    def test_the_l4t_release_picks_the_adapter_and_only_jetpack_7_builds(self):
        override = self.ws / '.devcontainer/docker-compose.override.yml'
        run, builds = self.prebuild()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('Selected jetson-jp7 adapter', run.stdout)
        self.assertIn('Dockerfile.jetson-jp7', override.read_text())
        self.assertEqual(len(builds), 1)
        self.assertTrue(builds[0].endswith(' build --pull dev'), builds)
        self.assertTrue(self.prebuild(ASTRO_NO_PULL='1')[1][0].endswith(' build dev'))      # the local core
        self.assertEqual(self.prebuild(ASTRO_IMAGE='mine:1')[1], [])                         # someone else's image
        self.release.write_text(R36)
        run, builds = self.prebuild(IMAGE='lunarzdev/astro:jetson-jp6-jazzy')
        self.assertEqual((run.returncode, builds), (0, []), run.stderr)
        self.assertIn('Selected jetson adapter', run.stdout)
        self.assertIn('jetson-jp6-jazzy', override.read_text())
        self.release.write_text(R39)
        run, builds = self.prebuild(MACHINE='x86_64', IMAGE='lunarzdev/astro:core')          # a laptop
        self.assertEqual((run.returncode, builds), (0, []), run.stderr)
        self.assertIn('Selected nvidia adapter', run.stdout)

    def test_another_release_is_refused_and_keeps_the_adapter(self):
        override = self.ws / '.devcontainer/docker-compose.override.yml'
        override.write_text('# mine\n')
        for release in ('# R35 (release), REVISION: 4.1\n', '# R390 (release)\n', None):
            with self.subTest(release=release):
                self.release.unlink() if release is None else self.release.write_text(release)
                run, builds = self.prebuild()
                self.assertEqual((run.returncode, builds), (1, []))
                self.assertIn('Unsupported JetPack', run.stderr)
                self.assertEqual(override.read_text(), '# mine\n')

    def test_a_failed_build_keeps_the_local_image_or_fails_without_one(self):
        run, _ = self.prebuild(BUILD='offline')
        self.assertEqual(run.returncode, 1)
        self.assertIn('Could not build the JetPack 7 image', run.stderr)
        (self.t / 'image').touch()
        run, _ = self.prebuild(BUILD='offline')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('WARNING: could not rebuild the JetPack 7 image; keeping the local one', run.stderr)


class ComposeStage(Board):
    # A fresh board: the docker stage added the user to the group, the login has not got it yet.
    FRESH = {'GROUPS_NOW': 'pilot', 'DAEMON': 'denied'}

    def test_one_run_on_a_fresh_board_builds_the_image(self):
        run, calls = self.setup_stages('docker,gpu,compose,crane', **self.FRESH)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(len([c for c in calls if c.startswith('sg docker -c bash ')]), 1)
        self.assertTrue((self.t / 'image').exists())
        self.assertIn('Completed: docker gpu compose', run.stdout)
        self.assertIn('== crane simulator ==', run.stdout)

    def test_no_sg_once_the_login_has_the_group_or_without_membership(self):
        for groups in ({}, {'GROUPS_NOW': 'pilot', 'GROUPS_DB': 'pilot'}):      # sg asks a non-member for a password
            with self.subTest(groups=groups):
                run, calls = self.setup_stages('compose', **groups)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertFalse([c for c in calls if c.startswith('sg ')])

    def test_a_failure_names_its_cause_after_the_later_stages(self):
        cases = {
            'the first build needs internet': {'BUILD': 'offline'},
            'docker buildx is missing': {'BUILD': 'offline', 'NO_BUILDX': '1'},
            'docker does not answer: permission denied': {'DAEMON': 'denied', 'GROUPS_NOW': 'pilot', 'GROUPS_DB': 'pilot'},
        }
        for cause, env in cases.items():
            with self.subTest(cause=cause):
                run, _ = self.setup_stages('compose,crane', **env)
                self.assertEqual(run.returncode, 1)                             # the board has no image: not a success
                self.assertIn('== crane simulator ==', run.stdout)
                self.assertIn('Skipped:   compose crane', run.stdout)
                self.assertIn(f'The dev image was not built: ', run.stderr.splitlines()[-1])
                self.assertIn(cause, run.stderr.splitlines()[-1])
        (self.bin / 'sg').unlink()
        run, _ = self.setup_stages('compose,crane', **self.FRESH)
        self.assertIn('log out and back in', run.stderr.splitlines()[-1])
        self.assertIn('== crane simulator ==', run.stdout)

    def test_ctrl_c_during_the_build_ends_the_setup(self):
        # docker catches the signal and only fails, so the build script carries on.
        (self.ws / '.devcontainer/prebuild.sh').write_text('kill -INT $PPID; exit 1\n')
        run, _ = self.setup_stages('compose,crane')
        self.assertEqual(run.returncode, 130, run.stderr)
        self.assertNotIn('== crane simulator ==', run.stdout)

    def test_offline_with_an_image_is_no_failure(self):
        (self.t / 'image').touch()
        run, _ = self.setup_stages('compose', BUILD='offline')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('Completed: compose', run.stdout)

    def test_a_dry_run_builds_nothing(self):
        run, calls = self.setup_stages('gpu,compose', '--dry-run', **self.FRESH)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual([c for c in calls if not c.startswith('docker compose version')], [])
        self.assertEqual(self.conf.read_text(), CONF % OLD)
        self.assertEqual(sorted(p.name for p in self.conf.parent.iterdir()), ['extlinux.conf'])
        self.assertIn('would change: ', run.stdout)
        self.assertNotIn('Reboot', run.stdout)

    def test_elsewhere_the_stage_is_plain_prebuild_and_its_failure_ends_the_setup(self):
        (self.ws / '.devcontainer/prebuild.sh').write_text('echo plain; exit ${PREBUILD:-0}\n')
        for release in (R36, None):
            with self.subTest(release=release):
                self.release.unlink() if release is None else self.release.write_text(release)
                run, calls = self.setup_stages('compose,crane', **self.FRESH)
                self.assertEqual((run.returncode, calls), (0, []), run.stderr)
                self.assertIn('pulls the dev container', run.stdout)
                run, _ = self.setup_stages('compose,crane', PREBUILD='3', **self.FRESH)
                self.assertEqual(run.returncode, 3)
                self.assertNotIn('crane simulator', run.stdout)


class GpuBoot(Board):
    def boot_files(self):
        return sorted(p.name for p in self.conf.parent.iterdir())

    def test_the_prompt_names_the_boot_changes_on_jetpack_7_only(self):
        run, _ = self.setup_stages('gpu', '--dry-run')
        explained = run.stdout.split('  $ ')[0]                                  # before the first command
        self.assertIn('extlinux.conf', explained)
        self.assertIn('docker.service', explained)
        self.release.write_text(R36)
        run, calls = self.setup_stages('gpu')
        self.assertEqual(run.returncode, 0, run.stderr)
        for word in ('extlinux', 'nvpmodel', 'boot', 'Reboot'):
            self.assertNotIn(word, run.stdout.split('== NVIDIA container runtime ==')[1])
        self.assertEqual(calls, ['sudo nvidia-ctk runtime configure --runtime=docker'])
        self.assertEqual((self.conf.read_text(), self.units.exists()), (CONF % OLD, False))

    def test_every_append_line_is_changed_once_and_a_reboot_asked_for(self):
        custom = 'firmware_class.path=/etc/firmware/custom'
        before = CONF % OLD + '\nLABEL second\n' + APPEND % OLD + 'LABEL third\n      APPEND quiet ' + OLD + '\n' \
            + APPEND % custom
        self.conf.write_text(before)
        self.conf.chmod(0o640)
        run, _ = self.setup_stages('gpu')
        self.assertEqual(run.returncode, 0, run.stderr)
        after = before.replace(OLD + ' ', NEW + ' ').replace(OLD + '\n', NEW + '\n')
        self.assertEqual(self.conf.read_text(), after)
        self.assertEqual((after.count(NEW), after.count(custom)), (3, 1))         # another directory is the user's choice
        self.assertEqual(self.conf.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.boot_files(), ['extlinux.conf', 'extlinux.conf.before-gpufix'])
        self.assertEqual((self.conf.parent / 'extlinux.conf.before-gpufix').read_text(), before)
        for unit in ('docker', 'nvidia-cdi-refresh'):
            self.assertEqual((self.units / f'{unit}.service.d/10-after-nvpmodel.conf').read_text(),
                             '[Unit]\nAfter=nvpmodel.service\n')
        self.assertIn('Reboot for the GPU boot changes to take effect.', run.stdout.split('== Summary ==')[1])
        # Again: nothing is left to change, and nothing is touched or claimed.
        run, calls = self.setup_stages('gpu')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(calls, ['sudo nvidia-ctk runtime configure --runtime=docker'])
        self.assertIn('nothing to change', run.stdout)
        self.assertIn('already starts after nvpmodel.service', run.stdout)
        self.assertNotIn('Reboot', run.stdout)

    def test_a_boot_file_it_cannot_fix_is_left_alone_and_said(self):
        def missing():
            self.conf.unlink()

        cases = (('missing or not readable', missing),
                 (f'sets {NEW}.', lambda: self.conf.write_text(CONF % NEW)),
                 ('sets no firmware_class.path.', lambda: self.conf.write_text(CONF % 'quiet')),
                 ('the firmware is not in', lambda: (self.conf.write_text(CONF % OLD), self.firmware.rmdir())))
        for said, prepare in cases:
            with self.subTest(said=said):
                shutil.rmtree(self.units, ignore_errors=True)
                self.conf.write_text(CONF % OLD)
                prepare()
                before = self.conf.read_text() if self.conf.exists() else None
                run, _ = self.setup_stages('gpu')
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn(said, run.stdout)
                self.assertNotIn('->', run.stdout)
                self.assertEqual(self.conf.read_text() if self.conf.exists() else None, before)
                self.assertEqual(self.boot_files(), ['extlinux.conf'] if before else [])
                self.assertTrue((self.units / 'docker.service.d/10-after-nvpmodel.conf').exists())   # the order still is

    def test_a_failed_write_leaves_the_boot_file_and_says_so(self):
        for env in ({'CUT': '1'}, {'FAIL': 'mv'}, {'FAIL': 'cp'}):
            with self.subTest(env=env):
                run, _ = self.setup_stages('gpu,crane', **env)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(self.conf.read_text(), CONF % OLD)
                self.assertNotIn('extlinux.conf.new', self.boot_files())
                self.assertIn(f'{self.conf} is as it was', run.stderr)
                self.assertEqual(run.stderr.count(f'{self.conf} is as it was'), 2)         # again in the summary
                self.assertNotIn('->', run.stdout)
                self.assertIn('== crane simulator ==', run.stdout)


if __name__ == '__main__':
    unittest.main()
