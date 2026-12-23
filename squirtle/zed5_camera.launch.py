"""The ZED 2i with its own buoy detector, in astro_zed5 (Foxy, SDK 5.2.3), on main's settings.

ros2 launch /squirtle/zed5_camera.launch.py

The same wrapper arguments as mhseals_nav's sensors.launch.py gives on blastoise, with the same three files from
its config folder (/nav_config): so the topics are blastoise's, /front/zed_node/*. The parts that need Jazzy
(preview, camera_info relay, overlay, image capture) are camera_viewers.launch.py's, in astro_dev.

The wrapper's launch is a process of its own, because it ends when the camera process does (a crash, a camera that
doesn't open, a dropout on USB) and then starts again; Foxy can't reload a node into a restarted container.
"""
from launch import LaunchDescription
from launch.actions import ExecuteProcess, SetEnvironmentVariable

CONFIG = '/nav_config'
DDS = '/squirtle/zed5_dds.xml'
WRAPPER = {
    'camera_model': 'zed2i', 'camera_name': 'front',
    'publish_tf': 'false', 'publish_map_tf': 'false', 'publish_imu_tf': 'false',
    'publish_urdf': 'true',
    'custom_object_detection_config_path': f'{CONFIG}/custom_object_detection.yaml',
    'ros_params_override_path': f'{CONFIG}/zed_boat.yaml',
    'param_overrides': f'object_detection.custom_onnx_file:={CONFIG}/epoch60.onnx',
}


def generate_launch_description():
    return LaunchDescription([
        SetEnvironmentVariable('FASTRTPS_DEFAULT_PROFILES_FILE', DDS),
        SetEnvironmentVariable('FASTDDS_DEFAULT_PROFILES_FILE', DDS),
        ExecuteProcess(
            cmd=['ros2', 'launch', 'zed_wrapper', 'zed_camera.launch.py',
                 *(f'{name}:={value}' for name, value in WRAPPER.items())],
            output='screen', respawn=True, respawn_delay=2.0, sigterm_timeout='12'),
    ])
