# This file's directory: the repository's .devcontainer, or /etc/astro in an image
# started without the repository (whose ENV sets ROS_WS).
ASTRO_DIR="${BASH_SOURCE[0]%/*}"
export ROS_WS="${ROS_WS:-${ASTRO_DIR%/.devcontainer}}"

# hw.sh resolving the vessel for the shell loading this file (__astro_network_env below) is itself a bash
# script, so BASH_ENV brings it here too. It reads profile files only: it needs no ROS, vessel or DDS pin,
# and doing them again there made every container shell several seconds slower and stopped the shared
# ros2 daemon (the child saw a different DDS address than its parent).
[[ -z "${__ASTRO_NET_RESOLVING:-}" ]] || return 0

# Load ROS, the image overlays and the built workspace. Later entries take
# precedence: each overlay was built on the ones before it, and the workspace
# overrides installed packages.
ros_env() {
  local prefix
  for prefix in "/opt/ros/${ROS_DISTRO:-jazzy}" /opt/zed_ros2 /opt/velodyne /opt/astro-extra "$ROS_WS/install"; do
    # setup.bash sources local_setup.bash: skip a half-installed overlay rather than warn on every shell.
    if [[ -f "$prefix/setup.bash" && -f "$prefix/local_setup.bash" ]]; then
      source "$prefix/setup.bash"
    fi
  done
  # A run.yaml-managed shell keeps the projected transport; an overlay cannot add rivals.
  [[ -z "${ASTRO_RUN_MANAGED:-}" ]] || unset FASTDDS_BUILTIN_TRANSPORTS CYCLONEDDS_URI \
    ROS_LOCALHOST_ONLY ASTRO_DDS_SUBNET ASTRO_DDS_ADDRESS ASTRO_ROS_DOMAIN_ID
}
ros_env

# Reload right after the commands that change installed packages, so results are
# usable in this shell without checking before every ros2 call.
colcon() {
  command colcon "$@" || return
  if [[ "${1:-}" == build ]]; then
    ros_env
    if [[ "$PWD" != "$ROS_WS" && -f install/setup.bash ]]; then source install/setup.bash; fi
  fi
}
astro-ros-install() {
  sudo -E astro-ros-install "$@" && ros_env
}

# Jazzy replaces ROS_LOCALHOST_ONLY with an explicit discovery range. Unset
# the legacy variable as well so shells in containers created before this
# migration do not emit a warning.
if [[ -z "${ASTRO_RUN_MANAGED:-}" ]]; then
  unset ROS_LOCALHOST_ONLY
  export ROS_AUTOMATIC_DISCOVERY_RANGE="${ROS_AUTOMATIC_DISCOVERY_RANGE:-SUBNET}"
fi
if [[ -f /workspace/venv/bin/activate ]]; then
  source /workspace/venv/bin/activate
fi

# Terminals use the default DDS transport; a package that needs another profile
# (e.g. large raw point clouds) opts into it from its launch files.
[[ -n "${ASTRO_RUN_MANAGED:-}" ]] || unset FASTDDS_BUILTIN_TRANSPORTS

# Pin DDS to this host's address on the vessel subnet. A viewer laptop may also be
# on Wi-Fi, WARP or Docker networks; left to choose, Fast DDS advertises every
# interface and Cyclone binds the default-route one, so data goes nowhere while
# discovery still lists the topics. Detected again by each new shell and by
# rviz2, so a changed adapter or address only needs the process restarted.
# Off the vessel subnet (simulation, home) the static profile applies unchanged.
# Set ASTRO_DDS_ADDRESS to force an address. Silent at shell start; ros_net -v
# prints the choice, and the banner shows it too.
# The vessel's network env, host registry and pin map, resolved once per shell tree by hw.sh and exported as
# ASTRO_NETWORK_ENV, ASTRO_REGISTRY and TETHER_MAP, in every shell (a run.yaml-managed one too; prebuild also puts
# them in the container's environment for processes no shell starts); never exported empty (nav and
# testing would read that as "no network" and stay quiet), so without a vessel (generic mode or an
# unregistered machine without ASTRO_VESSEL) they stay unset.
__astro_network_env() {
  local env registry pins
  if [[ -z "${ASTRO_NETWORK_ENV:-}" && -z "${__ASTRO_NET_RESOLVED:-}${__ASTRO_NET_RESOLVING:-}" ]]; then
    __ASTRO_NET_RESOLVED=1    # once per shell, not exported
    # One lookup for both (each hw.sh run resolves the vessel, about a second on a boat computer).
    { read -r env; read -r registry; read -r pins; } < <(__ASTRO_NET_RESOLVING=1 "$ROS_WS/hw.sh" whoami --paths 2>/dev/null)
    if [[ -n "$env" ]]; then export ASTRO_NETWORK_ENV="$env"; else unset ASTRO_NETWORK_ENV; fi
    if [[ -z "${ASTRO_REGISTRY:-}" ]]; then
      if [[ -n "$registry" ]]; then export ASTRO_REGISTRY="$registry"; else unset ASTRO_REGISTRY; fi
    fi
    # The vessel's pin map layers for tether (TETHER_MAP); a set one (astro on, astro sim) wins.
    [[ -n "${TETHER_MAP:-}" || -z "$pins" ]] || export TETHER_MAP="$pins"
  fi
  printf '%s' "${ASTRO_NETWORK_ENV:-/nonexistent}"
}
__astro_network_env >/dev/null

ros_net() {
  [[ -z "${ASTRO_RUN_MANAGED:-}" ]] || return 0
  local profile="$ROS_WS/config/fastdds.xml" subnet address pinned transport override peers host lan run="${XDG_RUNTIME_DIR:-/tmp}"
  __astro_network_env >/dev/null    # here, not in a subshell, so the export reaches this shell
  if [[ ! -d "$run" || ! -w "$run" ]]; then
    # World-writable /tmp: use a private per-user directory, and only if it is ours, a real directory, 0700.
    run="/tmp/astro-$(id -u)"
    mkdir -m 700 "$run" 2>/dev/null
    [[ -d "$run" && ! -L "$run" && -O "$run" && "$(stat -c %a "$run" 2>/dev/null)" == 700 ]] || return 0
  fi
  [[ "${ROS_DISTRO:-jazzy}" == jazzy && -f "$profile" ]] || return 0
  # The vessel's network env as profile.py reads it (data, never run as shell): its subnet, the first
  # reservation's address, then the gateway and every reserved address.
  mapfile -t lan < <(python3 -I -c '
import importlib.util, sys
spec = importlib.util.spec_from_file_location("astro_profile", sys.argv[1])
profile = importlib.util.module_from_spec(spec)
spec.loader.exec_module(profile)
env = profile.network(sys.argv[2])
leased = [address for _, _, address in profile.leases(env)]
print(env.get("LAN_SUBNET", ""), (leased or [""])[0], " ".join([env.get("GATEWAY_IP", ""), *leased]), sep="\n")' "$ROS_WS/devices/profile.py" "$(__astro_network_env)" 2>/dev/null)
  subnet="${ASTRO_DDS_SUBNET:-${lan[0]:-}}"
  # A user-set ASTRO_DDS_ADDRESS wins; the address ros_net itself exported
  # (remembered in __ASTRO_DDS_AUTO) is not an override and is detected again.
  # Otherwise the kernel's source address toward the vessel
  # (a host with Wi-Fi and the vessel link both on the subnet must use the route's
  # one), else the first interface primary address (SIOCGIFADDR) in the subnet;
  # secondaries such as a bridge's own are skipped; the image has no iproute2.
  # The route target is any vessel host: the first reservation.
  transport="${lan[1]:-}"
  override="${ASTRO_DDS_ADDRESS:-}"
  [[ "$override" != "${__ASTRO_DDS_AUTO:-}" ]] || override=
  address="${override:-$(python3 -c '
import fcntl, ipaddress, socket, struct, sys
net = ipaddress.ip_network(sys.argv[1], strict=False)
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
try:
    s.connect((sys.argv[2], 9))
    ip = ipaddress.ip_address(s.getsockname()[0])
    if ip in net:
        print(ip); sys.exit()
except (OSError, ValueError):
    pass
for _, name in socket.if_nameindex():
    try:
        raw = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", name.encode()[:15]))
    except OSError:
        continue
    ip = ipaddress.ip_address(socket.inet_ntoa(raw[20:24]))
    if ip in net:
        print(ip); break' "$subnet" "$transport" 2>/dev/null)}"
  # Loopback stays allowed so localhost-only discovery, whose peers are 127.0.0.1,
  # still works; Fast DDS never announces loopback beside a whitelisted address.
  if [[ -n "$address" ]]; then
    pinned="$run/astro-fastdds-$address.xml"
    python3 - "$profile" "$pinned" "$address" <<'EOF' || return 1
import sys, xml.etree.ElementTree as ET
ns = 'http://www.eprosima.com/XMLSchemas/fastRTPS_Profiles'
ET.register_namespace('', ns)
tree = ET.parse(sys.argv[1])
for udp in tree.iter(f'{{{ns}}}transport_descriptor'):
    if udp.findtext(f'{{{ns}}}type') == 'UDPv4':
        allow = ET.SubElement(udp, f'{{{ns}}}interfaceWhiteList')
        for address in (sys.argv[3], '127.0.0.1'):
            ET.SubElement(allow, f'{{{ns}}}address').text = address
tree.write(sys.argv[2], xml_declaration=True, encoding='UTF-8')
EOF
    profile="$pinned"
    export CYCLONEDDS_URI="<CycloneDDS><Domain><General><Interfaces><NetworkInterface address=\"$address\"/></Interfaces></General></Domain></CycloneDDS>"
    # The vessel hosts (the gateway and every reserved address) are static peers: discovery
    # reaches them by unicast even when the radio drops multicast. Multicast stays on, so
    # other hosts still find each other. A user-set ROS_STATIC_PEERS wins, as for the address.
    peers=
    for host in ${lan[2]:-}; do [[ "$host" == "$address" ]] || peers+="$host;"; done
    if [[ -z "${ROS_STATIC_PEERS:-}" || "$ROS_STATIC_PEERS" == "${__ASTRO_DDS_PEERS:-}" ]]; then
      export ROS_STATIC_PEERS="${peers%;}" __ASTRO_DDS_PEERS="${peers%;}"
    fi
  else
    unset CYCLONEDDS_URI
    [[ "${ROS_STATIC_PEERS:-}" != "${__ASTRO_DDS_PEERS:-}" ]] || unset ROS_STATIC_PEERS __ASTRO_DDS_PEERS
  fi
  # The ros2 CLI daemon is shared by every shell and keeps the transport it
  # started with: restart it when the address or the peers differ from the last seen.
  local state="$run/astro-dds-address-$(id -u)"
  if [[ "$(cat "$state" 2>/dev/null)" != "$address ${ROS_STATIC_PEERS:-}" ]]; then
    ros2 daemon stop >/dev/null 2>&1 || true
    printf '%s' "$address ${ROS_STATIC_PEERS:-}" > "$state" 2>/dev/null || true
  fi
  export ASTRO_DDS_ADDRESS="$address"
  [[ -n "$override" ]] || export __ASTRO_DDS_AUTO="$address"
  export FASTRTPS_DEFAULT_PROFILES_FILE="$profile" FASTDDS_DEFAULT_PROFILES_FILE="$profile"
  [[ "${1:-}" != -v ]] || echo "DDS: ${address:-all interfaces (not on ${subnet:-the vessel subnet})}"
  return 0
}
ros_net
export GZ_SIM_SYSTEM_PLUGIN_PATH="${ROS_WS}/install/lib${GZ_SIM_SYSTEM_PLUGIN_PATH:+:${GZ_SIM_SYSTEM_PLUGIN_PATH}}"

unalias rviz2 2>/dev/null || true
rviz2() {
  if [[ -n "${ASTRO_RUN_MANAGED:-}" ]]; then
    command rviz2 -d "$ROS_WS/config/dark.rviz" --stylesheet "$ROS_WS/config/dark.qss" "$@"
    return
  fi
  local middleware="${RMW_IMPLEMENTATION:-rmw_fastrtps_cpp}"
  ros_net >/dev/null
  # On the vessel subnet ros_net already pins Fast DDS to one interface, the vessel
  # one, so RViz stays on it. Elsewhere Cyclone keeps a viewer with Ethernet,
  # Wi-Fi and several addresses on one interface.
  if [[ -z "$ASTRO_DDS_ADDRESS" && "${ROS_DISTRO:-}" == jazzy && -f "/opt/ros/jazzy/lib/librmw_cyclonedds_cpp.so" ]]; then
    middleware=rmw_cyclonedds_cpp
  fi
  RMW_IMPLEMENTATION="$middleware" command rviz2 -d "$ROS_WS/config/dark.rviz" --stylesheet "$ROS_WS/config/dark.qss" "$@"
}
alias rqt_tf_tree="ros2 run rqt_tf_tree rqt_tf_tree"

# astro, the workspace's robot tool (tools/bin/astro; `astro help` lists every command), on PATH.
# astro-help is its old name for the browser.
case ":$PATH:" in *":$ROS_WS/tools/bin:"*) ;; *) export PATH="$ROS_WS/tools/bin:$PATH" ;; esac
alias astro-help='astro help'

# Browse the commands every workspace package describes in its help.yaml. A command
# confirmed there runs in this shell, with its functions, and lands in the history.
help() {
  local out line
  out="$(mktemp)" || return
  ASTRO_HELP_OUT="$out" python3 -I "$ASTRO_DIR/astro-help.py" "$@"
  line="$(<"$out")"
  rm -f "$out"
  [[ -n "$line" ]] || return 0
  history -s "$line"
  eval "$line"
}

# An interactive shell says when install/ holds old copies of src/ (a build without --symlink-install).
[[ $- != *i* || ! -f "$ASTRO_DIR/install-check.py" ]] || python3 -I "$ASTRO_DIR/install-check.py" "$ROS_WS" || true

[[ ! -f "$ASTRO_DIR/astro-banner.sh" ]] || source "$ASTRO_DIR/astro-banner.sh"

