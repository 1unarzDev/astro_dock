#!/usr/bin/env python3
"""Runs the ZED 2i's program in astro_zed5 for as long as somebody holds a connection to 127.0.0.1:7643.

That somebody is the sensors layer in astro_dev (mhseals_nav config/devices/squirtle.yaml, camera_command), which can't
start a program in another container. So one start, `astro up sensors`, has the lidar, the camera and what reads it, and
when it ends in any way, killed too, the connection closes and the camera stops. The camera's log goes down the line.

- Without the ZED's video on USB (its USB 3 half) nothing is started; it looks twice a second, so plugging it in is enough.
- A program that ends is started again: 2 s later, and up to 60 s later when it keeps ending within a minute.
- One that said it is leaving (after a dropout, zed-wrapper5.patch) and hangs is killed.
- Every start resets the camera's module (the patch), so it judges no picture and never stops a running camera:
  mhseals_nav's camera_health does, by stopping the program.
The boat's address and ROS domain come from its profile's network.env. Python 3.8, standard library.
"""
import ipaddress
import os
import re
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

PORT = 7643
VIDEO = ('2b03', 'f880')             # the ZED 2i's video on USB; its motion sensor is another device
PAUSES = (0, 2, 5, 15, 30, 60)       # s before the next start, by how many short runs came before it
SHORT_S = 60.0                       # a run this long starts the pauses over
GONE_S = 10.0                        # and so does a camera that was off USB this long
ADDRESS_S = 20.0                     # wait this long for the boat network's address
LEAVING, LEAVE_S = 'exiting, to be started anew', 10.0
STOP_S = 15.0                        # SIGINT, then SIGKILL for its whole group after this

NAV = '/nav_config'
PROFILE = '/profile/network.env'
DDS = Path(__file__).with_name('zed5_dds.xml')
SETUP = 'source /opt/ros/foxy/setup.bash; source /opt/zed_ros2/setup.bash; '
# As mhseals_nav's sensors.launch.py starts the wrapper on blastoise, so the topics are the same.
LAUNCH = ('exec ros2 launch zed_wrapper zed_camera.launch.py camera_model:=zed2i camera_name:=front '
          'publish_tf:=false publish_map_tf:=false publish_imu_tf:=false publish_urdf:=true '
          f'custom_object_detection_config_path:={NAV}/custom_object_detection.yaml '
          f'ros_params_override_path:={NAV}/zed_boat.yaml '
          f'param_overrides:=object_detection.custom_onnx_file:={NAV}/epoch60.onnx')
OLD = b'legacy_zed.launch.py'        # the SDK 4 camera (boat-sensors old)


def on_usb(devices='/sys/bus/usb/devices'):
    """Is the ZED's video there?"""
    for path in Path(devices).glob('*/idProduct'):
        try:
            if (path.with_name('idVendor').read_text().strip(), path.read_text().strip()) == VIDEO:
                return True
        except OSError:              # unplugged meanwhile
            pass
    return False


def old_camera(proc='/proc'):
    """Does the old camera software run? The containers share the host's processes."""
    for path in Path(proc).glob('[0-9]*/cmdline'):
        try:
            if OLD in path.read_bytes():
                return True
        except OSError:
            pass
    return False


def network(path=PROFILE):
    """{name: value} of the profile's network.env."""
    return {name: value.strip('"') for name, value in
            re.findall(r'^([A-Z_]+)=("[^"]*"|\S*)', Path(path).read_text(), re.M)}


def own_address(net):
    """This computer's address on the boat's network, or None: the one it would reach the router from."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect((net['ROUTER_IP'], 9))
        except OSError:
            return None
        mine = s.getsockname()[0]
    return mine if ipaddress.ip_address(mine) in ipaddress.ip_network(net['LAN_SUBNET']) else None


def environment(net, address):
    """The program's environment: the domain, and a DDS profile on this address (loopback alone without one)."""
    text = DDS.read_text()
    text = text.replace('BOAT_ADDRESS', address) if address else re.sub(r'.*BOAT_ADDRESS.*\n', '', text)
    path = Path(tempfile.gettempdir()) / 'zed5_dds.xml'
    path.write_text(text)
    return {**os.environ, 'ROS_DOMAIN_ID': net['ROS_DOMAIN_ID'],
            'FASTRTPS_DEFAULT_PROFILES_FILE': str(path), 'FASTDDS_DEFAULT_PROFILES_FILE': str(path)}


def start(waited):
    """(process, None) of a new camera program, or (None, why not yet) after WAITED s of trying."""
    net = network()
    address = own_address(net)
    if address is None and waited < ADDRESS_S:
        return None, f'no address on {net["LAN_SUBNET"]} yet: waiting for the network'
    return subprocess.Popen(['bash', '-c', SETUP + LAUNCH], env=environment(net, address), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True), None


class Camera:
    """One holder's camera: turn() a few times a second, stop() at the end. The outside world comes in as functions."""

    def __init__(self, say, start=start, on_usb=on_usb, old_camera=old_camera, clock=time.monotonic):
        self.say, self.start, self.on_usb, self.old_camera, self.clock = say, start, on_usb, old_camera, clock
        self.program = None
        self.began = self.ended = clock()
        self.short = 0               # short runs in a row
        self.missing = None          # off USB since
        self.leaving = None          # it said it is leaving, then
        self.said = None
        self.asked = None            # the first try of this start

    def once(self, text):
        """Say why the camera doesn't run, once."""
        if text != self.said:
            self.say(text)
        self.said = text

    def turn(self):
        now = self.clock()
        if self.program:
            if self.program.poll() is None:
                if self.leaving and now - self.leaving > LEAVE_S:
                    self.say('the camera\'s program hangs on its way out: killing it')
                    self.kill()
                return
            self.kill()              # what it may have left behind
            self.program, self.leaving = None, None
            self.short = self.short + 1 if now - self.began < SHORT_S else 1
            self.ended = now
            self.say(f'the camera\'s program ended after {now - self.began:.0f} s')
        if not self.on_usb():
            self.missing = now if self.missing is None else self.missing
            self.once('NO CAMERA: no ZED video on USB 3; looking for it. Check its cable; if that is fine, restart the Jetson')
            return
        if self.missing is not None:
            self.say('the ZED is on USB')
            if now - self.missing > GONE_S:
                self.short = min(self.short, 1)
            self.missing = None
        if self.old_camera():
            self.once('NO CAMERA: the old camera software holds it (boat-sensors new)')
            return
        pause = PAUSES[min(self.short, len(PAUSES) - 1)]
        if now - self.ended < pause:
            return
        self.asked = now if self.asked is None else self.asked
        try:
            self.program, why = self.start(now - self.asked)
        except (OSError, KeyError, ValueError) as error:
            why = f'NO CAMERA: its program can\'t start: {error!r}'
        if why:
            self.once(why)
            return
        self.began, self.said, self.asked = now, None, None
        self.say('starting the camera' + (f' again (pause {pause} s)' if self.short else ''))
        threading.Thread(target=self.read, args=(self.program,), daemon=True).start()

    def read(self, program):
        for line in iter(program.stdout.readline, b''):
            text = line.decode(errors='replace').rstrip()
            if LEAVING in text and program is self.program:
                self.leaving = self.clock()
            self.say(text, False)

    def kill(self):
        try:
            os.killpg(self.program.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def stop(self):
        if self.program is None:
            return
        self.program.send_signal(signal.SIGINT)      # its launch stops the rest
        try:
            self.program.wait(STOP_S)
        except subprocess.TimeoutExpired:
            self.say(f'the camera\'s program did not stop in {STOP_S:.0f} s: killing it')
        self.kill()
        self.program.wait()
        self.program = None


def held(line, wait):
    """Is the other end still there after WAIT s? It never sends; closing makes its line readable."""
    try:
        return not select.select([line], [], [], wait)[0] or line.recv(64) != b''
    except OSError:
        return False


def serve(line, **world):
    """The camera for one holder, until it lets go."""
    reads = [True]

    def say(text, ours=True):
        if ours:
            text = f'camera_server: {text}'
            print(f'{time.strftime("%F %T")} {text}', flush=True)     # docker logs astro_zed5
        try:
            if reads[0]:
                line.sendall(text.encode() + b'\n')
        except OSError:                          # gone, or it reads no more: never hold the camera up for its log
            reads[0] = False
    line.settimeout(2.0)
    camera = Camera(say, **world)
    try:
        while held(line, 0.5):
            camera.turn()
    finally:
        camera.stop()
        print(f'{time.strftime("%F %T")} camera_server: stopped', flush=True)


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))            # docker stop
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('127.0.0.1', PORT))
        listener.listen(8)
        while True:
            line, _ = listener.accept()                              # one at a time; the next waits for the stop
            with line:
                serve(line)


if __name__ == '__main__':
    main()
