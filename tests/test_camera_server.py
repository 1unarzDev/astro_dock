"""squirtle/camera_server.py: when it starts, restarts and stops the camera's program, with a stand-in program."""
import importlib.util
import itertools
import os
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    'camera_server', Path(__file__).resolve().parents[1] / 'squirtle/camera_server.py')
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


class World:
    """A camera on a clock of its own: a program is `sh -c text`; at(t) runs it to second t, half a second a turn."""

    def __init__(self, text='exec sleep 1000'):
        self.now, self.usb, self.old, self.text, self.starts, self.said = 0.0, True, False, text, [], []
        self.camera = server.Camera(lambda text, ours=True: self.said.append(text), start=self.start,
                                    on_usb=lambda: self.usb, old_camera=lambda: self.old, clock=lambda: self.now)

    def start(self, waited):
        self.starts.append(self.now)
        return subprocess.Popen(['sh', '-c', self.text], stdout=subprocess.PIPE, start_new_session=True), None

    def end(self):
        """The program ends now."""
        self.camera.program.kill()
        self.camera.program.wait()

    def at(self, t, dies_after=None):
        while self.now < t:
            if dies_after is not None and self.camera.program and self.now - self.starts[-1] >= dies_after:
                self.end()
            self.camera.turn()
            self.now += 0.5


@pytest.fixture
def world():
    found = World()
    yield found
    found.camera.stop()


def test_a_missing_camera_is_looked_for_without_a_start_and_said_once(world):
    world.usb = False
    world.at(300)
    assert world.starts == [] and len([s for s in world.said if 'NO CAMERA' in s]) == 1
    world.usb = True
    world.at(302)
    assert world.starts == [300]


def test_a_program_that_keeps_ending_starts_after_growing_pauses_up_to_a_minute(world):
    world.at(400, dies_after=5)
    gaps = [b - a - 5 for a, b in itertools.pairwise(world.starts)]
    assert [round(gap) for gap in gaps[:7]] == [2, 5, 15, 30, 60, 60, 60]


def ended_once_too_often(world):
    """Four short runs: starts at 0, 7, 17 and 37 s, the next would come 30 s after the last end, at 72 s."""
    world.at(42.5, dies_after=5)
    assert len(world.starts) == 4 and world.camera.program is None


def test_after_a_long_run_the_next_start_is_quick(world):
    ended_once_too_often(world)
    world.at(140)                                    # the fifth, for a minute
    world.end()
    world.at(143)
    assert world.starts[4:] == [72, 142]


@pytest.mark.parametrize('away, back', [(15, 57.5), (3, 72)])
def test_a_replugged_camera_starts_at_once_but_not_one_that_only_blinked(world, away, back):
    """Its own reset takes it off USB for some seconds."""
    ended_once_too_often(world)
    world.usb = False
    world.at(world.now + away)
    world.usb = True
    world.at(80)
    assert world.starts[4:] == [back]


def test_a_program_that_hangs_on_its_way_out_is_killed_and_started_again():
    world = World('echo "The camera is back after a dropout: exiting, to be started anew"; exec sleep 1000')
    world.at(1)
    first = world.camera.program
    deadline = time.monotonic() + 5
    while world.camera.leaving is None and time.monotonic() < deadline:
        time.sleep(0.01)
    world.text = 'exec sleep 1000'
    world.at(13)
    assert first.wait(5) == -9 and any('hangs' in s for s in world.said)
    world.at(20)
    assert len(world.starts) == 2 and world.camera.leaving is None
    world.camera.stop()


def test_the_old_software_keeps_the_camera(world):
    world.old = True
    world.at(5)
    assert world.starts == [] and 'old camera software' in world.said[-1]


def test_a_start_that_fails_is_said_and_tried_again(world):
    def broken(waited):
        raise FileNotFoundError('/profile/network.env')
    real, world.camera.start = world.camera.start, broken
    world.at(5)
    assert len([s for s in world.said if 'network.env' in s]) == 1
    world.camera.start = real
    world.at(6)
    assert len(world.starts) == 1


def processes(mark):
    return subprocess.run(['pgrep', '-f', mark], capture_output=True, text=True).stdout.split()


@pytest.mark.parametrize('stubborn', [False, True])
def test_when_the_holder_goes_away_the_program_and_its_children_are_gone(stubborn, monkeypatch):
    monkeypatch.setattr(server, 'STOP_S', 0.5)
    mark = f'camera-test-{os.getpid()}-{stubborn}'
    text = f'{"trap : INT; " if stubborn else ""}sh -c "sleep 1000; : {mark}" & echo up; while :; do sleep 0.05; done; : {mark}'

    def start(waited):
        return subprocess.Popen(['bash', '-c', text], stdout=subprocess.PIPE, start_new_session=True), None
    ours, theirs = socket.socketpair()
    serving = threading.Thread(target=server.serve, args=(ours,), kwargs=dict(
        start=start, on_usb=lambda: True, old_camera=lambda: False))
    serving.start()
    heard = b''
    theirs.settimeout(10)
    while b'up\n' not in heard:
        heard += theirs.recv(100)
    assert b'camera_server: starting the camera\n' in heard and processes(mark)
    theirs.close()
    serving.join(10)
    assert not serving.is_alive() and processes(mark) == []


def test_the_profile_gives_domain_and_address(tmp_path, monkeypatch):
    monkeypatch.setattr(server.tempfile, 'tempdir', str(tmp_path))
    env = tmp_path / 'network.env'
    env.write_text('LAN_SUBNET=127.0.0.0/8\nROUTER_IP=127.0.0.1\n# X=1\nROS_DOMAIN_ID=43\nSTATIC_LEASES="a=b=c d"\n')
    net = server.network(env)
    assert net['ROS_DOMAIN_ID'] == '43' and net['STATIC_LEASES'] == 'a=b=c d' and 'X' not in net
    assert server.own_address(net) == '127.0.0.1'
    assert server.own_address({**net, 'LAN_SUBNET': '192.0.2.0/24'}) is None     # an address, but not the boat's
    for address, expected in (('192.0.2.9', 2), (None, 1)):
        made = server.environment(net, address)
        text = Path(made['FASTRTPS_DEFAULT_PROFILES_FILE']).read_text()
        assert made['ROS_DOMAIN_ID'] == '43' and text.count('<address>') == expected and 'BOAT_ADDRESS' not in text


def test_the_zed_is_known_by_its_video_half(tmp_path):
    def plug(name, vendor, product):
        (tmp_path / name).mkdir()
        (tmp_path / name / 'idVendor').write_text(vendor + '\n')
        (tmp_path / name / 'idProduct').write_text(product + '\n')
    plug('1-2', '2b03', 'f881')                      # the motion sensor alone: no pictures
    assert not server.on_usb(tmp_path)
    plug('2-3', '2b03', 'f880')
    assert server.on_usb(tmp_path)
