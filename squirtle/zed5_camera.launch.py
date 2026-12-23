"""The ZED 2i with its own buoy detector, in astro_zed5 (Foxy, SDK 5.2.3), on main's settings.

ros2 launch /squirtle/zed5_camera.launch.py

The same wrapper arguments as mhseals_nav's sensors.launch.py gives on blastoise, with the same three files from
its config folder (/nav_config): so the topics are blastoise's, /front/zed_node/*. The parts that need Jazzy
(preview, camera_info relay, overlay, image capture) are camera_viewers.launch.py's, in astro_dev.
"""
from launch import LaunchDescription
from launch.actions import IncludeLaunchDescription, SetEnvironmentVariable
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch_ros.substitutions import FindPackageShare

CONFIG = '/nav_config'
DDS = '/squirtle/zed5_dds.xml'


def generate_launch_description():
    return LaunchDescription([
        # Not in a scoped group: Foxy restores a scope's environment before its processes start.
        SetEnvironmentVariable('FASTRTPS_DEFAULT_PROFILES_FILE', DDS),
        SetEnvironmentVariable('FASTDDS_DEFAULT_PROFILES_FILE', DDS),
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource([FindPackageShare('zed_wrapper'), '/launch/zed_camera.launch.py']),
            launch_arguments={
                'camera_model': 'zed2i', 'camera_name': 'front',
                'publish_tf': 'false', 'publish_map_tf': 'false', 'publish_imu_tf': 'false',
                'publish_urdf': 'true',
                'custom_object_detection_config_path': f'{CONFIG}/custom_object_detection.yaml',
                'ros_params_override_path': f'{CONFIG}/zed_boat.yaml',
                'param_overrides': f'object_detection.custom_onnx_file:={CONFIG}/epoch60.onnx',
            }.items()),
    ])
