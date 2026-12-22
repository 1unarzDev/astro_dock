#!/bin/sh
# NetworkManager dispatcher hook of setup.linux.sh's gateway stage (installed as
# /etc/NetworkManager/dispatcher.d/90-astro-gateway; `hw.sh station release` removes it). On each link-up it
# claims the boat gateway address @GATEWAY@ on the wired link that joins the boat LAN @SUBNET@, and gives it
# up instead when this is a robot computer or another computer on the LAN answers for that address: a second
# holder takes both off the LAN. It runs long after setup, so it checks every time, with no Python or
# profiles: the robot markers below are the profile set's at install time (devices/profile.py robot --markers).
# HW_HOSTNAME, HW_DT_MODEL and HW_SYSFS_NET are for tests.
ROBOT_HOSTS='@ROBOT_HOSTS@'
ROBOT_MACS='@ROBOT_MACS@'
ROBOT_ADDRS='@ROBOT_ADDRS@'
ROBOT_NAMES='@ROBOT_NAMES@'
case "$2" in up|dhcp4-change) ;; *) exit 0 ;; esac
dev=$1
say() { logger -t astro-gateway "$*" 2>/dev/null; echo "astro-gateway: $*" >&2; }
ip -4 -o addr show dev "$dev" to @SUBNET@ | grep -q . || exit 0
uuid=$(nmcli -g GENERAL.CON-UUID device show "$dev") && [ -n "$uuid" ] || exit 0
held=false
case ",$(nmcli -g ipv4.addresses connection show uuid "$uuid" | tr -d ' ')," in
    *",@GATEWAY@/"*) held=true ;;
esac
# give_up WHY: refuse the address; drop it from this connection when an earlier run claimed it.
give_up() {
    if $held; then
        say "removing @GATEWAY@ from $dev: $1"
        nmcli connection modify uuid "$uuid" -ipv4.addresses @GATEWAY@/@PREFIX@ && nmcli device reapply "$dev"
    else
        say "not claiming @GATEWAY@ on $dev: $1"
    fi
    exit 0
}

# A robot computer never holds the gateway address.
host=${HW_HOSTNAME:-$(uname -n)}
host=${host%%.*}
robot=""
mark() { [ -n "$robot" ] || robot=$1; }        # the first reason found
[ ! -e "${HW_DT_MODEL:-/proc/device-tree/model}" ] || mark "a device-tree model (a board computer)"
for name in $ROBOT_HOSTS; do [ "$host" != "$name" ] || mark "hostname $host is a robot computer"; done
for name in $ROBOT_NAMES; do
    case "-$(echo "$host" | tr 'A-Z_.' 'a-z--')-" in *"-$name-"*) mark "hostname $host names robot $name" ;; esac
done
for mac in $ROBOT_MACS; do
    cat "${HW_SYSFS_NET:-/sys/class/net}"/*/address 2>/dev/null | grep -qix "$mac" && mark "MAC $mac is a robot computer's"
done
for address in $ROBOT_ADDRS; do
    ip -4 -o addr show | grep -q " $address/" && mark "address $address is a robot computer's"
done
[ -z "$robot" ] || give_up "this is a robot computer ($robot); only the operator laptop is the gateway"

# Nobody else may answer for it (duplicate address detection; iputils arping returns 1 on a reply). Our
# own copy never answers our probe.
arping -V 2>&1 | grep -q iputils || give_up "no iputils arping to check that no other computer holds it"
reply=$(arping -D -c 2 -w 3 -I "$dev" @GATEWAY@ 2>&1)
case $? in
    0) ;;
    1) give_up "another computer answers for it ($(echo "$reply" | sed -n 's/.*reply from [^[]*\[\([^]]*\)\].*/\1/p' | head -n 1))" ;;
    *) give_up "arping could not check it: $(echo "$reply" | tail -n 1)" ;;
esac
$held && [ "$(nmcli -g ipv4.never-default connection show uuid "$uuid")" = yes ] && exit 0
nmcli connection modify uuid "$uuid" +ipv4.addresses @GATEWAY@/@PREFIX@ ipv4.never-default yes ipv6.never-default yes
nmcli device reapply "$dev"
