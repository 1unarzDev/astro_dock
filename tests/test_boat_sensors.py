"""squirtle/boat-sensors against stand-ins for docker, astro and lsusb: what it starts, stops and refuses."""
import importlib.util
import os
import subprocess
import time
from pathlib import Path

import pytest

SQUIRTLE = Path(__file__).resolve().parents[1] / 'squirtle'
# `astro up|down` starts and stops the sensors layer as astro does; the old camera runs in the docker exec itself.
# Everything stays as "python3 MARK COMMAND", for the script finds programs by command line.
DOCKER = r'''#!/usr/bin/env bash
SENSORS="ros2 launch mhseals_nav bringup.launch.py layers:=sensors role:=camera_host"
run() { exec -a "python3 $MARK $1" python3 -c 'import signal, sys, time
signal.signal(signal.SIGINT, lambda *_: (time.sleep(float(sys.argv[1])), sys.exit()))
while True: signal.pause()' "${2:-0}"; }
case "$*" in
    *"astro up sensors") echo sensors >> "$HOME/started"; (run "$SENSORS deps:=false") > /dev/null 2>&1 &
        if [ -e "$HOME/orphan" ]; then (run "component_container __node:=zed_container" 1000) > /dev/null 2>&1 & fi; sleep 0.3 ;;
    *"astro up lidar") echo lidar >> "$HOME/started"; (run "$SENSORS camera:=none deps:=false") > /dev/null 2>&1 & sleep 0.3 ;;
    *"astro down"*) pkill -INT -f "python3 $MARK $SENSORS"; echo "sensors  stopped  squirtle-jetson" ;;
    *legacy_zed*) echo old >> "$HOME/started"; run "ros2 launch mhseals_nav legacy_zed.launch.py" ;;
    *"python3 - new") echo "lidar: 10.0 clouds/s"; exit "$(cat "$HOME/status" 2>/dev/null || echo 0)" ;;
esac
'''


@pytest.fixture
def boat(tmp_path):
    """run(*words, zed=True) -> (exit code, output); boat.started(): what was started since the last call."""
    mark = f'boat-sensors-test-{os.getpid()}'
    text = (SQUIRTLE / 'boat-sensors').read_text()
    for own in ("'ros2 launch ", "'__node:=", "'zed_camera"):      # find this test's own programs only
        assert own in text
        text = text.replace(own, f"'{mark} {own[1:]}" if own.startswith("'ros2") else f"'{mark} .*{own[1:]}")
    text = text.replace('exec $OLD"', 'exec ${OLD#* }"').replace('"$p" 30', '"$p" 2')
    (tmp_path / 'boat-sensors').write_text(text)
    (tmp_path / 'status.py').write_text('')
    (tmp_path / 'docker').write_text(DOCKER.replace('$MARK', mark))
    (tmp_path / 'lsusb').write_text('#!/bin/sh\n[ -e "$HOME/zed" ]\n')
    for name in ('boat-sensors', 'docker', 'lsusb'):
        (tmp_path / name).chmod(0o755)

    def run(*words, zed=True):
        (tmp_path / 'zed').touch() if zed else (tmp_path / 'zed').unlink(missing_ok=True)
        done = subprocess.run([tmp_path / 'boat-sensors', *words], text=True, capture_output=True, timeout=60, env={
            **os.environ, 'HOME': str(tmp_path), 'PATH': f'{tmp_path}:{os.environ["PATH"]}'})
        return done.returncode, done.stdout

    def started(wait=0):
        """The old camera is started in the background: WAIT for so many."""
        log, end = tmp_path / 'started', time.monotonic() + 10
        while wait and time.monotonic() < end and not (log.exists() and len(log.read_text().split()) >= wait):
            time.sleep(0.05)
        found = log.read_text().split() if log.exists() else []
        log.unlink(missing_ok=True)
        return found

    def left():
        return subprocess.run(['pgrep', '-af', f'python3 {mark}'], capture_output=True, text=True).stdout
    run.started, run.left, run.home = started, left, tmp_path
    yield run
    subprocess.run(['pkill', '-KILL', '-f', mark])


def test_start_is_astros_and_stop_leaves_nothing(boat):
    assert boat('start')[0] == 0 and boat.started() == ['sensors'] and boat.left()
    assert boat('stop') == (0, 'sensors  stopped  squirtle-jetson\nsensors: stopped\n') and boat.left() == ''


def test_without_the_zeds_video_the_sensors_start_and_the_exit_code_says_so(boat):
    code, said = boat('start', zed=False)
    assert code == 1 and 'NO CAMERA' in said and boat.started() == ['sensors']


def test_stop_says_when_the_cameras_program_stays(boat):
    (boat.home / 'orphan').touch()
    boat('start')
    code, said = boat('stop')
    assert code == 1 and 'NOT stopped' in said and 'zed_container' in said


def test_old_swaps_running_sensors_and_stays_chosen(boat):
    boat('start')
    assert boat.started() == ['sensors']
    assert boat('old')[0] == 0 and sorted(boat.started(2)) == ['lidar', 'old']
    assert boat('stop')[0] == 0 and boat.left() == ''
    boat('start')
    assert sorted(boat.started(2)) == ['lidar', 'old']
    assert 'camera software: new' in boat('new')[1] and boat.started() == ['sensors']
    boat('stop')
    assert boat('old')[0] == 0 and boat.started() == []            # nothing ran, so nothing starts


def test_the_camera_held_by_the_other_software_is_not_opened_twice(boat):
    boat('old')
    boat('start')
    boat.started(2)
    (boat.home / '.config/boat-sensors-camera').write_text('new\n')
    assert boat('start')[0] == 1 and boat.started() == []


def test_status_passes_on_what_the_sensors_send(boat):
    assert boat('status')[0] == 1 and 'not started' in boat('status')[1]
    boat('start')
    assert boat('status') == (0, 'lidar: 10.0 clouds/s\n')
    (boat.home / 'status').write_text('1')
    assert boat('status')[0] == 1


@pytest.mark.parametrize('words', [(), ('start', 'camera'), ('stop', 'lidar'), ('check', 'camra'), ('restart',)])
def test_unknown_words_start_nothing(boat, words):
    code, said = boat(*words)
    assert code == 2 and said.startswith('boat-sensors start') and boat.started() == []


# What status says of the messages it got.

spec = importlib.util.spec_from_file_location('boat_status', SQUIRTLE / 'status.py')
status = importlib.util.module_from_spec(spec)
spec.loader.exec_module(status)
RATE = {'lidar': 10.0, 'camera': 14.6}
HEALTH = {'state': 'dark', 'alarm': False, 'title': '', 'detail': '', 'mean': 14.2}
DEAD = {**HEALTH, 'state': 'dead', 'alarm': True, 'title': 'CAMERA DEAD', 'detail': 'blank pictures, 5 s'}
STILLS = {'active': True, 'tag': 'pool', 'session': {'saved': 7}}


def test_status_of_working_sensors():
    assert status.lines(RATE, HEALTH, STILLS) == ([
        'lidar: 10.0 clouds/s', 'camera: 14.6 pictures/s; the picture is dark, brightness 14 of 255',
        'stills: on, 7 saved in this run (tag pool)'], True)


@pytest.mark.parametrize('rate, health, stills, words', [
    ({**RATE, 'lidar': 0.0}, HEALTH, STILLS, 'NO CLOUDS'),
    ({**RATE, 'lidar': 3.0}, HEALTH, STILLS, 'SLOW'), ({**RATE, 'camera': 4.0}, HEALTH, STILLS, 'SLOW'),
    (RATE, HEALTH, {**STILLS, 'session': {'saved': 0, 'errors': 9}}, '9 FAILED'),
    ({**RATE, 'lidar': 20.0}, HEALTH, STILLS, 'two programs'),               # a killed one's children live on
    ({**RATE, 'camera': 0.0}, HEALTH, STILLS, 'NO PICTURES'),
    (RATE, DEAD, STILLS, 'ALARM: CAMERA DEAD, blank pictures, 5 s'),         # at full rate
    (RATE, None, STILLS, 'NOBODY CHECKS'),
    (RATE, HEALTH, None, 'NOT RUNNING')])
def test_status_is_not_good_when_any_part_is_not(rate, health, stills, words):
    said, good = status.lines(rate, health, stills)
    assert not good and words in '\n'.join(said)


@pytest.mark.parametrize('silent, health, camera, ready', [
    ((), HEALTH, True, True), (('stills',), HEALTH, True, False), (('lidar',), HEALTH, True, False),
    (('camera',), HEALTH, True, False), (('health',), HEALTH, True, False), (('camera', 'health'), HEALTH, True, False),
    (('camera',), DEAD, True, True), (('camera', 'lidar'), DEAD, True, False),
    (('camera', 'health', 'stills'), HEALTH, False, True), (('lidar',), HEALTH, False, False)])
def test_status_counts_only_when_ros_has_found_everybody(silent, health, camera, ready):
    """Counted sooner, sensors that run were called NO CLOUDS and NOT RUNNING on the busy Jetson."""
    seen = {'lidar': [1.0], 'camera': [1.0], 'health': [health], 'stills': [STILLS]}
    assert status.heard({**seen, **{name: [] for name in silent}}, camera) is ready


@pytest.mark.parametrize('after, clouds, takes', [(0.0, 15, 1.5), (2.2, 15, 3.7), (99.0, 0, 7.5)])
def test_status_counts_a_whole_window_from_the_moment_everybody_is_heard(after, clouds, takes):
    """The lidar is found AFTER seconds; until then its clouds are not missing, just not found."""
    now, seen = [0.0], {'lidar': [], 'camera': [1.0], 'health': [HEALTH], 'stills': [STILLS]}

    def spin():
        now[0] += 0.1
        seen['camera'].append(now[0])
        if now[0] > after:
            seen['lidar'].append(now[0])
    status.listen(seen, True, spin, lambda: now[0])
    assert abs(len(seen['lidar']) - clouds) <= 1 and abs(now[0] - takes) < 0.25
