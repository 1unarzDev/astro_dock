"""squirtle/boat-sensors against stand-ins for docker and lsusb: which program it starts, stops and refuses."""
import os
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'squirtle/boat-sensors'
# docker exec CONTAINER bash -c "SETUP; exec ros2 launch X": logs the container and stays as "python3 ros2 launch X".
DOCKER = r'''#!/usr/bin/env bash
[[ $1 == exec ]] || exit 0
echo "$2 ${5##*exec }" >> "$HOME/started"
exec -a "python3 $MARK ${5##*exec }" python3 -c 'import signal, sys
signal.signal(signal.SIGINT, lambda *_: sys.exit())
while True: signal.pause()'
'''


@pytest.fixture
def boat(tmp_path):
    """run(*words, zed=True) -> (exit code, output); boat.started(n): the containers used."""
    mark = f'boat-sensors-test-{os.getpid()}'
    # The script finds its programs by command line: the copy looks for this test's own only.
    text = SCRIPT.read_text().replace('ros2 launch ', f'{mark} ros2 launch ')
    script = tmp_path / 'boat-sensors'
    script.write_text(text)
    (tmp_path / 'docker').write_text(DOCKER.replace('$MARK ', ''))
    (tmp_path / 'lsusb').write_text('#!/bin/sh\n[ -e "$HOME/zed" ]\n')
    for name in ('boat-sensors', 'docker', 'lsusb'):
        (tmp_path / name).chmod(0o755)

    def run(*words, zed=True):
        (tmp_path / 'zed').touch() if zed else (tmp_path / 'zed').unlink(missing_ok=True)
        done = subprocess.run([script, *words], text=True, capture_output=True, timeout=60, env={
            **os.environ, 'HOME': str(tmp_path), 'PATH': f'{tmp_path}:{os.environ["PATH"]}'})
        return done.returncode, done.stdout

    def started(count):
        """The containers started since the last call; waits for `count` of them, and 0.3 s for one too many."""
        log = tmp_path / 'started'
        end = time.monotonic() + 10
        while count and time.monotonic() < end and (
                not log.exists() or len(log.read_text().splitlines()) < count):
            time.sleep(0.05)
        time.sleep(0.3)
        found = [line.split()[0] for line in log.read_text().splitlines()] if log.exists() else []
        log.unlink(missing_ok=True)
        return sorted(found)
    run.started = started
    yield run
    subprocess.run(['pkill', '-KILL', '-f', mark])


def test_start_runs_the_new_camera_with_its_viewers_and_the_lidar(boat):
    assert boat('start')[0] == 0
    assert boat('stop')[0] == 0
    assert boat.started(3) == ['astro_dev', 'astro_dev', 'astro_zed5']
    assert 'camera: not running' in boat('status')[1]


def test_old_swaps_a_running_camera_and_stays_chosen(boat):
    boat('start', 'camera')
    assert boat.started(2) == ['astro_dev', 'astro_zed5']
    assert boat('old')[0] == 0
    assert boat.started(1) == ['roboboat_jp5']
    boat('stop', 'camera')
    boat('start', 'camera')
    boat('stop', 'camera')
    assert boat.started(1) == ['roboboat_jp5']
    assert 'camera software: new' in boat('new')[1]
    assert boat.started(0) == []          # nothing ran, so nothing starts


def test_a_second_start_adds_nothing(boat):
    boat('start', 'camera')
    boat.started(2)
    assert 'already running' in boat('start', 'camera')[1]
    assert boat.started(0) == []


def test_the_camera_held_by_the_other_software_is_not_opened_twice(boat, tmp_path):
    boat('start', 'camera')
    boat.started(2)
    (tmp_path / '.config/boat-sensors-camera').parent.mkdir(exist_ok=True)
    (tmp_path / '.config/boat-sensors-camera').write_text('old\n')
    assert boat('start', 'camera')[0] == 1 and boat.started(0) == []


def test_without_the_zeds_video_only_the_lidar_starts(boat):
    code, said = boat('start', zed=False)
    assert code == 1 and 'no ZED video' in said and boat.started(1) == ['astro_dev']


@pytest.mark.parametrize('words', [(), ('start', 'camra'), ('restart',)])
def test_unknown_words_start_nothing(boat, words):
    assert boat(*words)[0] == 2 and boat.started(0) == []
