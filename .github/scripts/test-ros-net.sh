#!/usr/bin/env bash
# Checks ros_net's address choice with the kernel route and interface list simulated.
set -euo pipefail

root="$(cd "$(dirname "$0")/../.." && pwd)"
tmp="$(mktemp -d)"
net="$root/tests/data/profiles/a/network.env"   # fixture vessel a
trap 'rm -rf "$tmp"' EXIT

# Two interfaces on the vessel subnet (fixture vessel a): Wi-Fi .157 listed first, wired link .2 routed.
cat > "$tmp/sitecustomize.py" <<'PY'
import fcntl, os, socket
ifaces = {'wlan0': '10.0.1.157', 'eth0': '10.0.1.2'}
socket.if_nameindex = lambda: list(enumerate(ifaces, 1))
fcntl.ioctl = lambda fd, req, buf: b'\0' * 20 + socket.inet_aton(ifaces[buf[:5].split(b'\0')[0].decode()]) + b'\0' * 232
def connect(self, addr):
    if os.environ.get('FAKE_NO_ROUTE'):
        raise OSError('unreachable')
    open(os.environ['FAKE_PEER'], 'w').write(addr[0])
socket.socket.connect = connect
socket.socket.getsockname = lambda self: (os.environ['FAKE_SRC'], 0)
PY

sed -n -e '/^__astro_network_env() {/,/^}/p' \
  -e '/^ros_net() {/,/^}/p' "$root/.devcontainer/dev.bashrc" > "$tmp/ros_net.sh"
ros_net() {
  env -i PATH="$PATH" HOME="$tmp" PYTHONPATH="$tmp" XDG_RUNTIME_DIR="$tmp" ROS_WS="$root" ASTRO_NETWORK_ENV="$net" \
    FAKE_PEER="$tmp/peer" "$@" bash -c 'ros2() { :; }; . "$1"; ros_net; echo "${ASTRO_DDS_ADDRESS-unset}"' _ "$tmp/ros_net.sh"
}
check() { [[ "$2" == "$3" ]] || { echo "FAIL: $1: got '$2', want '$3'"; exit 1; }; }

check "route source wins over first interface" "$(ros_net FAKE_SRC=10.0.1.2)" 10.0.1.2
check "the first reservation is the route target" "$(cat "$tmp/peer")" 10.0.1.10
check "override wins" "$(ros_net FAKE_SRC=10.0.1.2 ASTRO_DDS_ADDRESS=10.0.1.157)" 10.0.1.157
check "off-subnet source falls back to scan" "$(ros_net FAKE_SRC=10.0.0.5)" 10.0.1.157
check "no route falls back to scan" "$(ros_net FAKE_SRC=10.0.1.2 FAKE_NO_ROUTE=1)" 10.0.1.157
twice="$(env -i PATH="$PATH" HOME="$tmp" PYTHONPATH="$tmp" XDG_RUNTIME_DIR="$tmp" ROS_WS="$root" ASTRO_NETWORK_ENV="$net" FAKE_PEER="$tmp/peer" \
  FAKE_SRC=10.0.0.5 bash -c 'ros2() { :; }; . "$1"; ros_net; export FAKE_SRC=10.0.1.2; ros_net; echo "$ASTRO_DDS_ADDRESS"' _ "$tmp/ros_net.sh")"
check "inherited auto-detected address is re-detected" "$twice" 10.0.1.2
peers() {
  env -i PATH="$PATH" HOME="$tmp" PYTHONPATH="$tmp" XDG_RUNTIME_DIR="$tmp" ROS_WS="$root" ASTRO_NETWORK_ENV="$net" \
    FAKE_PEER="$tmp/peer" "$@" bash -c 'ros2() { :; }; . "$1"; ros_net; echo "${ROS_STATIC_PEERS-unset}"' _ "$tmp/ros_net.sh"
}
check "the vessel hosts but this one are static peers" "$(peers FAKE_SRC=10.0.1.2)" "10.0.1.10;10.0.1.11"
check "a user's static peers win" "$(peers FAKE_SRC=10.0.1.2 ROS_STATIC_PEERS=10.1.1.1)" 10.1.1.1
off="$(env -i PATH="$PATH" HOME="$tmp" PYTHONPATH="$tmp" XDG_RUNTIME_DIR="$tmp" ROS_WS="$root" ASTRO_NETWORK_ENV="$net" FAKE_PEER="$tmp/peer" \
  FAKE_SRC=10.0.1.2 bash -c 'ros2() { :; }; . "$1"; ros_net; ASTRO_DDS_SUBNET=10.9.0.0/16; ros_net; echo "${ROS_STATIC_PEERS-unset}"' _ "$tmp/ros_net.sh")"
check "off the vessel subnet the derived peers are dropped" "$off" unset
# A station on the link network between boats and shore (LINK_SUBNET), beyond the robot's router: its link address
# is announced, and every robot host is a peer. The LAN wins where both are there, and another subnet is no link.
{ cat "$net"; echo LINK_SUBNET=10.9.0.0/24; } >"$tmp/link.env"
net="$tmp/link.env"
check "a link address is used" "$(ros_net FAKE_SRC=10.9.0.2)" 10.9.0.2
check "the robot's hosts are its peers" "$(peers FAKE_SRC=10.9.0.50)" "10.0.1.2;10.0.1.10;10.0.1.11"
check "no route to the robot: the LAN address before the link's" "$(ros_net FAKE_NO_ROUTE=1 FAKE_SRC=10.9.0.2)" 10.0.1.157
check "a subnet set by hand is no link" "$(ros_net ASTRO_DDS_SUBNET=10.7.0.0/16 FAKE_SRC=10.9.0.2)" ""
net="$root/tests/data/profiles/a/network.env"
check "without LINK_SUBNET a link address is not used" "$(ros_net FAKE_SRC=10.9.0.2)" 10.0.1.157
grep -q '<leaseDuration><sec>60</sec>' "$root/config/fastdds.xml" || { echo "FAIL: fastdds.xml lease"; exit 1; }

# A checkout without profiles: generic mode, quiet (no warning in ros_net -v or a person's shell), and
# ASTRO_NETWORK_ENV and ASTRO_REGISTRY are never exported empty.
generic="$tmp/generic"
mkdir -p "$generic"
git -C "$root" ls-files -z | tar -C "$root" --null -T - -cf - | tar -C "$generic" -xf -
hint='WARNING'
gen() {
  env -i PATH="$PATH" HOME="$tmp" PYTHONPATH="$tmp" XDG_RUNTIME_DIR="$tmp" ROS_WS="$generic" FAKE_PEER="$tmp/peer" \
    FAKE_SRC=10.0.1.2 "$@" bash -c 'ros2() { :; }; . "$1"; ros_net -v; env | grep -c "^ASTRO_\(NETWORK_ENV\|REGISTRY\)=" || true' _ "$tmp/ros_net.sh" 2>&1
}
out="$(gen)"
! grep -qF "$hint" <<<"$out" || { echo "FAIL: ros_net -v warned in generic mode: $out"; exit 1; }
check "no empty ASTRO_NETWORK_ENV or ASTRO_REGISTRY exported" "$(tail -1 <<<"$out")" 0
check "an inherited empty ASTRO_NETWORK_ENV is dropped" "$(gen ASTRO_NETWORK_ENV= | tail -1)" 0
{ cat "$tmp/ros_net.sh"; echo ". '$root/.devcontainer/astro-banner.sh'"; } > "$tmp/rc.sh"
shell() {
  env -i PATH="$PATH" HOME="$tmp" TERM=xterm ROS_WS="$generic" ASTRO_BANNER=0 "$@" \
    script -qec "bash --rcfile '$tmp/rc.sh' -i" /dev/null <<<exit 2>&1
}
! shell | grep -qF "$hint" || { echo "FAIL: a person's shell warned in generic mode"; exit 1; }
echo "ros_net ok"
