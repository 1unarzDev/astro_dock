"""What mhseals_nav runs beside the ZED wrapper, without the wrapper: in astro_dev (Jazzy), while the camera itself
runs in astro_zed5 (zed5_camera.launch.py).

ros2 launch ~/astro_zed5/squirtle/camera_viewers.launch.py

The /front_camera/camera_info and preview relays, the detection overlay and image_capture, built by
sensors.launch.py's own functions so they stay as on blastoise.
"""
import importlib.util
from pathlib import Path

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription

from mhseals_nav.camera_configuration import resolve_camera


def generate_launch_description():
    path = Path(get_package_share_directory('mhseals_nav')) / 'launch/sensors.launch.py'
    spec = importlib.util.spec_from_file_location('nav_sensors', path)
    sensors = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sensors)
    zed = '/front/zed_node/rgb/color/rect'
    return LaunchDescription([
        *sensors.camera_relays('front', resolve_camera().preview_rate),
        *sensors.camera_viewers(f'{zed}/image/compressed', True, f'{zed}/camera_info'),
    ])
