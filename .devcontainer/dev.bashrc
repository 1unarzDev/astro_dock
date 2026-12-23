# This file's directory: the repository's .devcontainer, or /etc/astro in an image
# started without the repository (whose ENV sets ROS_WS).
ASTRO_DIR="${BASH_SOURCE[0]%/*}"
export ROS_WS="${ROS_WS:-${ASTRO_DIR%/.devcontainer}}"

# astro resolving the robot for the shell loading this file (__astro_network_env below) may start bash
# scripts, so BASH_ENV brings them here too. They read profile files only: they need no ROS, robot or DDS pin,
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

# Pin DDS to this host's address on the robot subnet. A viewer laptop may also be
# on Wi-Fi, WARP or Docker networks; left to choose, Fast DDS advertises every
# interface and Cyclone binds the default-route one, so data goes nowhere while
# discovery still lists the topics. Detected again by each new shell and by
# rviz2, so a changed adapter or address only needs the process restarted.
# Off the robot subnet (simulation, home) the static profile applies unchanged.
# Set ASTRO_DDS_ADDRESS to force an address. Silent at shell start; ros_net -v
# prints the choice, and the banner shows it too.
# The robot's environment (astro env: ASTRO_ROBOT, ROS_DOMAIN_ID, the discovery range, ASTRO_NETWORK_ENV,
# ASTRO_REGISTRY, TETHER_MAP, ASTRO_ROLES, the state file, the profile's astro.env), resolved once per shell tree and again when
# ASTRO_ROBOT names another robot than the one resolved (__ASTRO_NET_ROBOT; `astro use R` exports both). An
# older container's pinned values belong to its ASTRO_VESSEL, the robot's old name. A run.yaml-managed shell
# keeps the domain and discovery range its run.yaml sets explicitly (ASTRO_RUN_PINNED), else takes the
# robot's. Without a robot (generic mode, or an unregistered machine without ASTRO_ROBOT) nothing is exported: nav and testing would read an empty path as "no network".
[[ -n "${ASTRO_ROBOT:-}" || -z "${ASTRO_VESSEL:-}" ]] || export ASTRO_ROBOT="$ASTRO_VESSEL"
__astro_network_env() {
  local want="${ASTRO_ROBOT:-}" have="${__ASTRO_NET_ROBOT:-${ASTRO_VESSEL:-}}" out domain range
  if [[ -z "${__ASTRO_NET_RESOLVING:-}" ]] && { [[ -n "$want" && "$want" != "$have" ]] ||
      [[ -z "${ASTRO_NETWORK_ENV:-}" && -z "${__ASTRO_NET_RESOLVED:-}" ]]; }; then
    __ASTRO_NET_RESOLVED=1    # once per shell, not exported
    out="$(__ASTRO_NET_RESOLVING=1 python3 "$ROS_WS/tools/bin/astro" env 2>/dev/null)" || out=
    if [[ -n "$out" ]]; then
      domain="${ROS_DOMAIN_ID-}" range="${ROS_AUTOMATIC_DISCOVERY_RANGE-}"
      eval "$out"
      export __ASTRO_NET_ROBOT="$ASTRO_ROBOT"
      # run.yaml's own choice (ASTRO_RUN_PINNED: what it or an override set) stays; the rest is the robot's
      [[ " ${ASTRO_RUN_PINNED:-} " != *" ROS_DOMAIN_ID "* ]] || export ROS_DOMAIN_ID="$domain"
      [[ " ${ASTRO_RUN_PINNED:-} " != *" ROS_AUTOMATIC_DISCOVERY_RANGE "* ]] || export ROS_AUTOMATIC_DISCOVERY_RANGE="$range"
    fi
    [[ -n "${ASTRO_NETWORK_ENV:-}" ]] || unset ASTRO_NETWORK_ENV
    [[ -n "${ASTRO_REGISTRY:-}" ]] || unset ASTRO_REGISTRY
  fi
  printf '%s' "${ASTRO_NETWORK_ENV:-/nonexistent}"
}
__astro_network_env >/dev/null

# The prompt says which robot and domain a shell works on: [ROBOT:DOMAIN] (astro use R opens one for R).
__astro_prompt() { [[ -z "${ASTRO_ROBOT:-}" ]] || printf '[%s:%s] ' "$ASTRO_ROBOT" "${ROS_DOMAIN_ID:-0}"; }
if [[ $- == *i* && "${PS1:-}" != *__astro_prompt* ]]; then
  [[ ! "${PS1:-}" =~ ^\[[a-z0-9_-]+:[0-9-]+\]\ (.*)$ ]] || PS1="${BASH_REMATCH[1]}"   # astro use's own marker
  PS1='$(__astro_prompt)'"${PS1:-\$ }"
fi

ros_net() {
  [[ -z "${ASTRO_RUN_MANAGED:-}" ]] || return 0
  local profile="$ROS_WS/config/fastdds.xml" subnet address pinned transport override peers host lan link run="${XDG_RUNTIME_DIR:-/tmp}"
  __astro_network_env >/dev/null    # here, not in a subshell, so the export reaches this shell
  if [[ ! -d "$run" || ! -w "$run" ]]; then
    # World-writable /tmp: use a private per-user directory, and only if it is ours, a real directory, 0700.
    run="/tmp/astro-$(id -u)"
    mkdir -m 700 "$run" 2>/dev/null
    [[ -d "$run" && ! -L "$run" && -O "$run" && "$(stat -c %a "$run" 2>/dev/null)" == 700 ]] || return 0
  fi
  [[ "${ROS_DISTRO:-jazzy}" == jazzy && -f "$profile" ]] || return 0
  # The robot's network env as profile.py reads it (data, never run as shell): its subnet, the first
  # reservation's address, then the gateway and every reserved address, then the link network between the
  # boats and the shore (LINK_SUBNET, may be absent): a station there reaches the robot through its router.
  mapfile -t lan < <(python3 -I -c '
import importlib.util, sys
spec = importlib.util.spec_from_file_location("astro_profile", sys.argv[1])
profile = importlib.util.module_from_spec(spec)
spec.loader.exec_module(profile)
env = profile.network(sys.argv[2])
leased = [address for _, _, address in profile.leases(env)]
print(env.get("LAN_SUBNET", ""), (leased or [""])[0], " ".join([env.get("GATEWAY_IP", ""), *leased]), env.get("LINK_SUBNET", ""), sep="\n")' "$ROS_WS/devices/profile.py" "$(__astro_network_env)" 2>/dev/null)
  subnet="${ASTRO_DDS_SUBNET:-${lan[0]:-}}"
  link="${lan[3]:-}"; [[ -z "${ASTRO_DDS_SUBNET:-}" ]] || link=
  # A user-set ASTRO_DDS_ADDRESS wins; the address ros_net itself exported
  # (remembered in __ASTRO_DDS_AUTO) is not an override and is detected again.
  # Otherwise the kernel's source address toward the robot
  # (a host with Wi-Fi and the robot link both on the subnet must use the route's
  # one), else the first interface primary address (SIOCGIFADDR) in the subnet;
  # secondaries such as a bridge's own are skipped; the image has no iproute2.
  # The route target is any robot host: the first reservation.
  transport="${lan[1]:-}"
  override="${ASTRO_DDS_ADDRESS:-}"
  [[ "$override" != "${__ASTRO_DDS_AUTO:-}" ]] || override=
  address="${override:-$(python3 -c '
import fcntl, ipaddress, socket, struct, sys
nets = [ipaddress.ip_network(a, strict=False) for a in sys.argv[1:4:2] if a]
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
try:
    s.connect((sys.argv[2], 9))
    ip = ipaddress.ip_address(s.getsockname()[0])
    if any(ip in net for net in nets):
        print(ip); sys.exit()
except (OSError, ValueError):
    pass
for net, (_, name) in ((net, i) for net in nets for i in socket.if_nameindex()):
    try:
        raw = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", name.encode()[:15]))
    except OSError:
        continue
    ip = ipaddress.ip_address(socket.inet_ntoa(raw[20:24]))
    if ip in net:
        print(ip); break' "$subnet" "$transport" "$link" 2>/dev/null)}"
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
    # The robot hosts (the gateway and every reserved address) are static peers: discovery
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
  [[ "${1:-}" != -v ]] || echo "DDS: ${address:-all interfaces (not on ${subnet:-the robot subnet})}"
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
  local middleware="${RMW_IMPLEMENTATION:-rmw_fastrtps_cpp}" layout="${ASTRO_RVIZ_CONFIG:-$ROS_WS/config/dark.rviz}"
  local clock=()
  ros_net >/dev/null
  # On the robot subnet ros_net already pins Fast DDS to one interface, the robot
  # one, so RViz stays on it. Elsewhere Cyclone keeps a viewer with Ethernet,
  # Wi-Fi and several addresses on one interface. On loopback (a sim) RViz keeps
  # the stack's Fast DDS: nothing to choose between, and one middleware is sure.
  if [[ -z "$ASTRO_DDS_ADDRESS" && "${ROS_AUTOMATIC_DISCOVERY_RANGE:-}" != LOCALHOST &&
        "${ROS_DISTRO:-}" == jazzy && -f "/opt/ros/jazzy/lib/librmw_cyclonedds_cpp.so" ]]; then
    middleware=rmw_cyclonedds_cpp
  fi
  # A sim robot's stack runs on the sim's /clock (ASTRO_SIM_TIME): RViz too, or TF and goals are seconds off.
  [[ "${ASTRO_SIM_TIME:-}" != 1 ]] || clock=(--ros-args -p use_sim_time:=true)
  # The robot profile's layout (astro.env ASTRO_RVIZ_CONFIG, e.g. the team's nav view), else the generic one.
  layout="${layout//\$ROS_WS/$ROS_WS}"   # a profile writes $ROS_WS literally
  [[ -f "$layout" ]] || layout="$ROS_WS/config/dark.rviz"
  RMW_IMPLEMENTATION="$middleware" command rviz2 -d "$layout" --stylesheet "$ROS_WS/config/dark.qss" "$@" "${clock[@]}"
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

