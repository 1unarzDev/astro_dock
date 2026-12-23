#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
# The vessel's network env (its profile.yaml network_env), as hw.sh resolves it.
network_env() { "$SCRIPT_DIR/hw.sh" env; }
# net KEY: one value of that env or a registry role key (<ROLE>_IP), empty when it has neither. Read by
# hw.sh env KEY, never sourced: the file is data, not shell code.
net() { "$SCRIPT_DIR/hw.sh" env "$1" 2>/dev/null || true; }
# The profile root (empty in generic mode: no profile set configured; ./hw.sh profile sync URL [REF]).
PROFILE_ROOT_CHECKED=false
PROFILE_ROOT=""
profile_root() {
    $PROFILE_ROOT_CHECKED || PROFILE_ROOT="$("$SCRIPT_DIR/hw.sh" whoami --root)" || exit 1
    PROFILE_ROOT_CHECKED=true
    [[ -n "$PROFILE_ROOT" ]]
}
# needs_profile STAGE: false (with one note for the run) in generic mode.
GENERIC_NOTED=false
needs_profile() {
    profile_root && return 0
    $GENERIC_NOTED || echo "Generic mode (no profiles: ./hw.sh profile sync URL [REF], or ASTRO_PROFILES=DIR): skipping the repos, gateway, boat and jetson stages."
    GENERIC_NOTED=true
    SKIPPED+=("$1")
    return 1
}
# robot_guard WHAT: exit unless this is no robot computer (devices/lib.sh hw_robot_guard, the one check;
# --i-am-the-station overrides it). The gateway and operator time roles belong to the operator laptop only.
STATION_OVERRIDE=""
robot_guard() {
    ( HW_ROOT="$SCRIPT_DIR" HW_PROGRAM=hw.sh; source "$SCRIPT_DIR/devices/lib.sh"; hw_robot_guard "$1" $STATION_OVERRIDE ) || exit 1
}
# The running dev container of this checkout, by its name (devices/lib.sh hw_dev_container).
dev_container() { ( source "$SCRIPT_DIR/devices/lib.sh" && hw_dev_container "$SCRIPT_DIR" ); }

DRY_RUN=false
ASSUME_YES=false
NON_INTERACTIVE=false
COMPONENTS="clock,docker,gpu,devices,devtools,compose,repos,crane"
OS_ID=unknown
OS_LIKE=""
OS_VERSION=""
OS_CODENAME=""
ARCH="$(uname -m)"
IMMUTABLE=false
RUNTIME=docker
HAS_NVIDIA=false
COMPLETED=()
SKIPPED=()
ROLES=()

usage() {
    cat <<'EOF'
Usage: ./setup.linux.sh [options]

Options:
  --dry-run                 Print commands without running them
  --components LIST         clock,docker,gpu,devices,devtools,deps,mdns,compose,crane,repos,gateway,boat,jetson,operator-key
  --robot NAME              The robot profile (default: this machine's, as ./hw.sh whoami finds it;
                            --vessel is its old name)
  --host NAME               This machine's registry host, or any other name for a generic control
                            station (default: found by hostname, MAC or boat-LAN address)
  --role ROLE               Repos stage: the role whose repositories to add to repos.all (repeatable;
                            default: this host's registry roles)
  --i-am-the-station        Run the gateway stage and the operator clock (ASTRO_NTP_ALLOW=operator) even
                            though this machine looks like a robot computer (refused otherwise)
  --non-interactive         Disable prompts (requires --yes)
  --yes                     Approve the overall plan and every stage
  -h, --help                Show this help
EOF
}

while (($#)); do
    case "$1" in
        --dry-run) DRY_RUN=true ;;
        --yes) ASSUME_YES=true ;;
        --non-interactive) NON_INTERACTIVE=true ;;
        --i-am-the-station) STATION_OVERRIDE=--i-am-the-station ;;
        --components)
            shift
            [[ $# -gt 0 ]] || { echo "--components requires a value" >&2; exit 2; }
            COMPONENTS="$1"
            ;;
        --robot|--vessel|--host|--role)
            option="$1"
            shift
            [[ $# -gt 0 ]] || { echo "$option requires a value" >&2; exit 2; }
            case "$option" in
                --robot|--vessel) export ASTRO_ROBOT="$1" ;;
                --host) export ASTRO_HOST="$1" ;;
                --role) ROLES+=(--role "$1") ;;
            esac
            ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

if $NON_INTERACTIVE && ! $ASSUME_YES && ! $DRY_RUN; then
    echo "--non-interactive requires --yes (or --dry-run)" >&2
    exit 2
fi

has_component() {
    [[ ",$COMPONENTS," == *",$1,"* ]]
}

quote_command() {
    printf '  $'
    printf ' %q' "$@"
    printf '\n'
}

run() {
    quote_command "$@"
    $DRY_RUN || "$@"
}

run_shell() {
    quote_command bash -c "$1"
    $DRY_RUN || bash -c "$1"
}

approve() {
    local prompt="$1"
    $DRY_RUN && return 0
    $ASSUME_YES && return 0
    $NON_INTERACTIVE && return 1
    local answer
    read -r -p "$prompt [y/N] " answer
    [[ "$answer" =~ ^[Yy]([Ee][Ss])?$ ]]
}

# pkg_mgr: this host's package manager (pacman, apt or dnf); pkg_install PKG...: install with it.
pkg_mgr() {
    if [[ "$OS_ID" == arch ]] || [[ "$OS_LIKE" == *arch* ]]; then echo pacman
    elif [[ "$OS_ID" =~ ^(ubuntu|debian)$ ]] || [[ "$OS_LIKE" == *debian* ]]; then echo apt
    else echo dnf; fi
}
pkg_install() {
    case "$(pkg_mgr)" in
        pacman) run sudo pacman -S --needed --noconfirm "$@" ;;
        apt) run sudo apt-get update && run sudo apt-get install -y "$@" ;;
        dnf) run sudo dnf -y install "$@" ;;
    esac
}

heading() {
    printf '\n== %s ==\n' "$1"
}

detect_platform() {
    [[ -r /etc/os-release ]] || { echo "Cannot read /etc/os-release" >&2; exit 1; }
    # shellcheck disable=SC1091
    source /etc/os-release
    OS_ID="${ID:-unknown}"
    OS_LIKE="${ID_LIKE:-}"
    OS_VERSION="${VERSION_ID:-}"
    OS_CODENAME="${VERSION_CODENAME:-}"

    if command -v rpm-ostree >/dev/null 2>&1 || command -v bootc >/dev/null 2>&1 \
        || [[ "$OS_ID" =~ ^(coreos|fedora-coreos|fedora-iot)$ ]] \
        || [[ -e /run/ostree-booted ]]; then
        IMMUTABLE=true
        RUNTIME=podman
    elif [[ "$OS_ID" == "ubuntu-core" ]] || { command -v snap >/dev/null 2>&1 && snap list core >/dev/null 2>&1; }; then
        IMMUTABLE=true
        RUNTIME=docker
    fi

    if command -v nvidia-smi >/dev/null 2>&1 || { [[ -r /proc/device-tree/compatible ]] && grep -aqi tegra /proc/device-tree/compatible; }; then
        HAS_NVIDIA=true
    fi
}

show_probe() {
    heading "Detected host"
    printf 'OS:          %s %s\n' "$OS_ID" "$OS_VERSION"
    printf 'OS family:   %s\n' "${OS_LIKE:-$OS_ID}"
    printf 'Architecture:%s\n' " $ARCH"
    printf 'Immutable:   %s\n' "$IMMUTABLE"
    printf 'Runtime:     %s\n' "$RUNTIME"
    printf 'NVIDIA:      %s\n' "$HAS_NVIDIA"
    printf 'Components:  %s\n' "$COMPONENTS"
    command -v rpm-ostree >/dev/null 2>&1 && rpm-ostree status || true
    command -v bootc >/dev/null 2>&1 && bootc status || true
    [[ -r /proc/device-tree/model ]] && { printf 'Board:       '; tr -d '\0' < /proc/device-tree/model; printf '\n'; }
    return 0
}

install_docker_debian() {
    run sudo install -m 0755 -d /etc/apt/keyrings
    run_shell "curl -fsSL https://download.docker.com/linux/${OS_ID}/gpg | sudo gpg --dearmor --yes -o /etc/apt/keyrings/docker.gpg"
    run sudo chmod a+r /etc/apt/keyrings/docker.gpg
    local codename="${OS_CODENAME:-$(. /etc/os-release && echo "${VERSION_CODENAME:-}")}"
    local repo="deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/${OS_ID} ${codename} stable"
    run_shell "printf '%s\\n' '$repo' | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null"
    run sudo apt-get update
    run sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
}

install_docker_rpm() {
    local repo_os=centos
    [[ "$OS_ID" == fedora ]] && repo_os=fedora
    run sudo dnf -y install dnf-plugins-core
    if dnf config-manager --help 2>&1 | grep -q add-repo; then
        run sudo dnf config-manager --add-repo "https://download.docker.com/linux/${repo_os}/docker-ce.repo"
    else
        run sudo dnf config-manager addrepo --from-repofile="https://download.docker.com/linux/${repo_os}/docker-ce.repo"
    fi
    run sudo dnf -y install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
}

stage_docker() {
    heading "Container runtime"
    if $IMMUTABLE; then
        if command -v podman >/dev/null 2>&1; then
            echo "Immutable rpm-ostree/bootc host: using the existing rootful Podman installation."
            RUNTIME=podman
        elif command -v docker >/dev/null 2>&1; then
            echo "Immutable host: using the existing Docker installation."
            RUNTIME=docker
        else
            echo "No container runtime is installed. Install it through the OS image/snap configuration; this script will not mutate an immutable root." >&2
            SKIPPED+=(docker)
            return
        fi
        COMPLETED+=(docker)
        return
    fi

    echo "This stage installs Docker Engine from Docker's official repository unless Docker and Compose"
    echo "are already present, enables it, and adds $USER to the docker group."
    approve "Run the container-runtime stage?" || { SKIPPED+=(docker); return; }
    if docker compose version >/dev/null 2>&1; then
        echo "Docker and Compose are installed; keeping them."
    elif [[ "$OS_ID" == arch ]] || [[ "$OS_LIKE" == *arch* ]]; then
        pkg_install docker docker-buildx docker-compose
    elif [[ "$OS_ID" =~ ^(ubuntu|debian)$ ]] || [[ "$OS_LIKE" == *debian* ]]; then
        install_docker_debian
    elif [[ "$OS_ID" == fedora ]] || [[ "$OS_LIKE" == *rhel* ]] || [[ "$OS_ID" =~ ^(rhel|rocky|almalinux)$ ]]; then
        install_docker_rpm
    else
        echo "Unsupported mutable distribution: $OS_ID ($OS_LIKE)" >&2
        SKIPPED+=(docker)
        return
    fi
    run sudo systemctl enable --now docker
    run sudo groupadd -f docker
    run sudo usermod -aG docker "$USER"
    COMPLETED+=(docker)
}

# JetPack 7 (L4T R39): it needs the boot changes below, and its dev image is built on the board (stage_compose).
is_jetpack7() { [[ "$(head -n 1 /etc/nv_tegra_release 2>/dev/null)" == '# R39 '* ]]; }

# JetPack 7.2 boot race: a program that opens the GPU while it is starting (nvidia-cdi-refresh, a container) can
# leave it dead until the next boot. The kernel command line names /etc/firmware, a directory the image does not
# have (NVIDIA: a packaging mismatch), so each firmware file is looked up through /lib's symlink instead, and the
# thread's analysis, which NVIDIA has not reproduced, is that these lookups reach the kernel's symlink limit. Naming
# /usr/lib/firmware is a community workaround, which NVIDIA calls reasonable until it has a fix.
# https://forums.developer.nvidia.com/t/389715
# Opened before nvpmodel has run, the GPU also keeps the wrong power mode; NVIDIA's fix is to order them.
# https://forums.developer.nvidia.com/t/388123
REBOOT_NEEDED=false
BOOT_ERROR=""
fix_jetson_gpu_boot() {
    local conf=/boot/extlinux/extlinux.conf old='firmware_class\.path=/etc/firmware/?([[:space:]]|$)' unit dropin changed=false would=
    is_jetpack7 || return 0
    ! $DRY_RUN || would="would change: "
    if [[ ! -r "$conf" ]]; then
        echo "GPU firmware path: skipped, $conf is missing or not readable."
    elif ! grep -Eq "$old" "$conf"; then
        echo "GPU firmware path: nothing to change, $conf sets $(grep -o 'firmware_class\.path=[^[:space:]]*' "$conf" | sort -u | paste -sd ' ' | grep . || echo 'no firmware_class.path')."
    elif [[ ! -d /usr/lib/firmware/nvidia/ga10b ]]; then
        echo "GPU firmware path: skipped, the firmware is not in /usr/lib/firmware/nvidia/ga10b."
    elif patch_boot_firmware_path "$conf" "$old"; then
        echo "GPU firmware path: $would/etc/firmware -> /usr/lib/firmware in $conf (backup: $conf.before-gpufix)."
        REBOOT_NEEDED=true
    else
        BOOT_ERROR="GPU firmware path: could not write the change; $conf is as it was"
        echo "WARNING: $BOOT_ERROR (the error is above)." >&2
    fi
    for unit in nvidia-cdi-refresh docker; do
        dropin="/etc/systemd/system/$unit.service.d/10-after-nvpmodel.conf"
        if [[ "$(cat "$dropin" 2>/dev/null)" == $'[Unit]\nAfter=nvpmodel.service' ]]; then
            echo "$unit.service: already starts after nvpmodel.service."
            continue
        fi
        run sudo mkdir -p "${dropin%/*}"
        run_shell "printf '[Unit]\\nAfter=nvpmodel.service\\n' | sudo tee $dropin >/dev/null"
        echo "$unit.service: ${would}starts after nvpmodel.service from the next boot ($dropin)."
        changed=true
    done
    ! $changed || { run sudo systemctl daemon-reload; REBOOT_NEEDED=true; }
    ! $DRY_RUN || REBOOT_NEEDED=false
    ! $REBOOT_NEEDED || echo "Reboot for these to take effect."
}
# patch_boot_firmware_path CONF OLD: the board boots from CONF, so the new text is written beside it, compared, and
# only then renamed over it; any failure leaves CONF alone.
patch_boot_firmware_path() {
    local conf="$1" work ok=false
    work="$(mktemp)" || return 1
    if sed -E "s#$2#firmware_class.path=/usr/lib/firmware\\1#g" "$conf" > "$work" \
        && [[ "$(wc -l < "$work")" == "$(wc -l < "$conf")" ]] \
        && run sudo cp -p --update=none "$conf" "$conf.before-gpufix" \
        && run sudo cp -p "$conf" "$conf.new" && run sudo cp "$work" "$conf.new" \
        && run cmp "$work" "$conf.new" && run sudo sync && run sudo mv "$conf.new" "$conf"; then
        ok=true
        run sudo sync || true
    else
        run sudo rm -f "$conf.new" || true
    fi
    rm -f "$work"
    $ok
}

stage_gpu() {
    heading "NVIDIA container runtime"
    if ! $HAS_NVIDIA; then
        echo "No NVIDIA GPU was detected; skipping toolkit installation."
        SKIPPED+=(gpu)
        return
    fi
    if $IMMUTABLE; then
        echo "NVIDIA support on an immutable host must be part of its OS image/runtime configuration; no driver or toolkit changes will be made."
        SKIPPED+=(gpu)
        return
    fi
    echo "This installs NVIDIA Container Toolkit unless present and registers the nvidia runtime."
    echo "It does not install or replace the host GPU driver."
    local before prompt="Install NVIDIA Container Toolkit?"
    if is_jetpack7; then
        echo "On JetPack 7 it also changes how the board boots, so the GPU starts reliably: in /boot/extlinux/extlinux.conf"
        echo "the kernel's firmware path becomes /usr/lib/firmware (a backup is kept), and docker.service and"
        echo "nvidia-cdi-refresh.service start after nvpmodel.service. A reboot applies it."
        prompt="Install NVIDIA Container Toolkit and make these boot changes?"
    fi
    approve "$prompt" || { SKIPPED+=(gpu); return; }
    if command -v nvidia-ctk >/dev/null 2>&1; then
        echo "NVIDIA Container Toolkit is installed; keeping it."
    else
        # JetPack's own apt source carries the toolkit build matched to L4T; Arch packages it.
        if [[ -e /etc/apt/sources.list.d/nvidia-l4t-apt-source.list ]]; then :
        elif [[ "$(pkg_mgr)" == apt ]]; then
            run_shell "curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | sudo gpg --dearmor --yes -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg"
            run_shell "curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' | sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list >/dev/null"
        elif [[ "$(pkg_mgr)" == dnf ]]; then
            run_shell "curl -fsSL https://nvidia.github.io/libnvidia-container/stable/rpm/nvidia-container-toolkit.repo | sudo tee /etc/yum.repos.d/nvidia-container-toolkit.repo >/dev/null"
        fi
        pkg_install nvidia-container-toolkit
    fi
    before="$(cat /etc/docker/daemon.json 2>/dev/null || true)"
    run sudo nvidia-ctk runtime configure --runtime="$RUNTIME"
    # Restarting Docker restarts running containers, so only do it for a new runtime entry.
    if [[ "$RUNTIME" == docker && "$before" != "$(cat /etc/docker/daemon.json 2>/dev/null || true)" ]]; then
        run sudo systemctl restart docker
    fi
    fix_jetson_gpu_boot
    COMPLETED+=(gpu)
}

stage_devices() {
    heading "Robot device access"
    echo "This installs scoped CubePilot/ZED/OAK/camera udev rules and adds $USER to dialout, video, and render when those groups exist."
    echo "It never recursively changes /dev. Containers remain privileged and bind the complete /dev tree."
    $IMMUTABLE && echo "The rules are written to /etc only if the host permits it; otherwise bake them into the immutable OS image."
    approve "Install device rules and group memberships?" || { SKIPPED+=(devices); return; }
    local rules_file
    rules_file="$(mktemp)"
    printf '%s\n' \
        'SUBSYSTEM=="tty", ATTRS{idVendor}=="2dae", GROUP="dialout", MODE="0666", TAG+="uaccess"' \
        'SUBSYSTEM=="usb", ATTR{idVendor}=="2b03", GROUP="video", MODE="0666", TAG+="uaccess"' \
        'SUBSYSTEM=="usb", ATTR{idVendor}=="03e7", GROUP="video", MODE="0666", TAG+="uaccess"' \
        'SUBSYSTEM=="video4linux", GROUP="video", MODE="0666", TAG+="uaccess"' \
        > "$rules_file"
    run sudo install -m 0644 "$rules_file" /etc/udev/rules.d/99-astro-robotics.rules
    rm -f "$rules_file"
    if [[ -r "$SCRIPT_DIR/.devcontainer/99-z-astro-gpu.rules" ]] && [[ -r /proc/device-tree/compatible ]] \
        && grep -aqi tegra /proc/device-tree/compatible; then
        run sudo install -m 0644 "$SCRIPT_DIR/.devcontainer/99-z-astro-gpu.rules" /etc/udev/rules.d/99-z-astro-gpu.rules
    fi
    if [[ -r "$SCRIPT_DIR/.devcontainer/99-z-astro-zed.rules" ]]; then
        run sudo install -m 0644 "$SCRIPT_DIR/.devcontainer/99-z-astro-zed.rules" /etc/udev/rules.d/99-z-astro-zed.rules
    fi
    for group in dialout video render; do
        getent group "$group" >/dev/null 2>&1 && run sudo usermod -aG "$group" "$USER"
    done
    command -v udevadm >/dev/null 2>&1 && run sudo udevadm control --reload-rules
    command -v udevadm >/dev/null 2>&1 && run sudo udevadm trigger
    # Show attached robot devices and their access so problems are visible now.
    local device
    for device in /dev/serial/by-id/* /dev/ttyACM* /dev/video*; do
        if [[ -e "$device" ]]; then
            stat -Lc '  %n  %U:%G  %A' "$device"
        fi
    done
    COMPLETED+=(devices)
}

# Avahi, so NAME.local resolves; a boat host advertises only its IPv4 boat address (the boat
# LAN has no routable IPv6, and link-local AAAA answers hang clients), a dev host resolves. nsswitch's
# hosts: line keeps its entries and gains mdns4_minimal after files once (a backup first).
ensure_mdns() {
    local role="$1" conf=/etc/avahi/avahi-daemon.conf nss=${HW_NSSWITCH:-/etc/nsswitch.conf}  # HW_NSSWITCH: tests
    if ! command -v avahi-daemon >/dev/null 2>&1 \
        || [[ -z "$(find /lib* /usr/lib* -maxdepth 2 -name libnss_mdns4_minimal.so.2 -print -quit 2>/dev/null)" ]]; then
        if [[ "$(pkg_mgr)" == apt ]]; then pkg_install avahi-daemon libnss-mdns; else pkg_install avahi nss-mdns; fi
    fi
    run sudo systemctl enable --now avahi-daemon
    if [[ "$role" == boat ]] && ! { grep -qx 'use-ipv6=no' "$conf" && grep -qx 'publish-aaaa-on-ipv4=no' "$conf"; }; then
        run sudo sed -i -e 's/^#\?use-ipv6=.*/use-ipv6=no/' -e 's/^#\?publish-aaaa-on-ipv4=.*/publish-aaaa-on-ipv4=no/' "$conf"
        run sudo systemctl restart avahi-daemon
    fi
    if ! grep -Eq '^hosts:.*\bmdns' "$nss"; then
        run sudo cp -n "$nss" "$nss.astro-bak"
        run sudo sed -i 's/^\(hosts:.*\bfiles\)/\1 mdns4_minimal [NOTFOUND=return]/' "$nss"
    fi
}

stage_mdns() {
    heading "mDNS (.local names)"
    echo "This installs Avahi and nss-mdns, enables avahi-daemon and adds mdns4_minimal to nsswitch's hosts: line."
    echo "A boat host's IPv4-only Avahi settings come from --components boat (this stage leaves them as they are)."
    $IMMUTABLE && { echo "Skipping package mutation on immutable host."; SKIPPED+=(mdns); return; }
    approve "Set up mDNS name resolution?" || { SKIPPED+=(mdns); return; }
    ensure_mdns dev
    COMPLETED+=(mdns)
}

# link_astro: astro in the host shell, as a link in ~/.local/bin (on the login PATH of the distributions this
# sets up) to this checkout's tools/bin/astro. A user file, so immutable hosts get it too; a non-link is left.
# An immutable host gets no packages, so PyYAML (astro's and profile.py's one module) comes from pip --user.
PYYAML_PIN="pyyaml==6.0.3"
link_astro() {
    if $IMMUTABLE && ! python3 -c 'import yaml' 2>/dev/null; then
        run python3 -m pip install --user --quiet "$PYYAML_PIN"
    fi
    local bin="$HOME/.local/bin" target="$SCRIPT_DIR/tools/bin/astro"
    [[ "$(readlink -f "$bin/astro" 2>/dev/null)" == "$(readlink -f "$target")" ]] && { echo "astro: $bin/astro already links here."; return; }
    if [[ -e $bin/astro && ! -L $bin/astro ]]; then
        echo "Leaving $bin/astro: it is not a link (remove it to use this checkout's astro)."
        return
    fi
    run mkdir -p "$bin"
    run ln -sfn "$target" "$bin/astro"
    case ":$PATH:" in *":$bin:"*) ;; *) echo "$bin is not on PATH here: add it (e.g. in ~/.profile) to run astro from any shell." ;; esac
}

stage_devtools() {
    heading "Developer command-line tools"
    echo "This links astro into ~/.local/bin, then installs the host tools every repo declares in its deps.yaml (devices/deps.sh names them; config/host-deps.yaml maps them to packages) and mDNS (.local) resolution."
    echo "It does not install VS Code, Node, or clone repositories."
    link_astro
    $IMMUTABLE && { echo "Skipping package mutation on immutable host."; SKIPPED+=(devtools); return; }
    approve "Install host developer tools?" || { SKIPPED+=(devtools); return; }
    pkg_install $("$SCRIPT_DIR/devices/deps.sh" packages "$(pkg_mgr)")
    ensure_mdns dev
    run "$SCRIPT_DIR/devices/deps.sh" hooks
    COMPLETED+=(devtools)
}

# Only the declared host tools (after a pull or a new repo changed a deps.yaml): no mDNS, no prompts beyond one.
stage_deps() {
    heading "Declared host tools"
    echo "This installs the host tools the repos declare in their deps.yaml (missing now: $("$SCRIPT_DIR/devices/deps.sh" missing | tr '\n' ' ')) and sets the git hooks that recommend this after a pull."
    $IMMUTABLE && { echo "Skipping package mutation on immutable host."; SKIPPED+=(deps); return; }
    approve "Install the declared host tools?" || { SKIPPED+=(deps); return; }
    pkg_install $("$SCRIPT_DIR/devices/deps.sh" packages "$(pkg_mgr)")
    run "$SCRIPT_DIR/devices/deps.sh" hooks
    COMPLETED+=(deps)
}

stage_compose() {
    heading "Compose selection"
    if is_jetpack7; then
        echo "This selects the JetPack 7 adapter and builds its dev image on this board (about 25 GB on disk; the first"
        echo "build downloads most of it), so astro start opens at once."
    else
        echo "This selects the repository's host adapter and pulls the dev container's image (several GB the first time,"
        echo "with docker's progress), so astro start opens at once."
    fi
    approve "Select the Compose adapter now?" || { SKIPPED+=(compose); return; }
    if is_jetpack7; then
        build_jetpack7_image || { SKIPPED+=(compose); return; }
    else
        run bash "$SCRIPT_DIR/.devcontainer/prebuild.sh"
    fi
    COMPLETED+=(compose)
}

# prebuild.sh on JetPack 7, where it builds the image and fails without one. On a fresh board the docker stage has just
# put the user in the docker group, which this login gets only when it is renewed: sg runs prebuild with it now.
# On a failure COMPOSE_ERROR says why, for the summary, and the remaining stages still run.
COMPOSE_ERROR=""
build_jetpack7_image() {
    local prebuild="$SCRIPT_DIR/.devcontainer/prebuild.sh" shell=(bash -c) new_group=false interrupted=false error status=0
    [[ " $(id -nG) " == *" docker "* || " $(id -nG "$USER") " != *" docker "* ]] || new_group=true
    if $new_group && command -v sg >/dev/null; then shell=(sg docker -c) new_group=false; fi
    # docker takes Ctrl-C itself and just fails, so note it here: it ends the setup, where a failed build doesn't.
    trap 'interrupted=true' INT
    run "${shell[@]}" "bash $(printf %q "$prebuild")" || status=$?
    trap - INT
    ! $interrupted || { echo "Interrupted." >&2; exit 130; }
    (( status )) || return 0
    if ! command -v docker >/dev/null; then
        COMPOSE_ERROR="docker is not installed (--components docker installs it)"
    elif $new_group; then
        COMPOSE_ERROR="this login does not have the docker group yet; log out and back in"
    elif ! error="$("${shell[@]}" "docker version --format '{{.Server.Version}}'" 2>&1 >/dev/null)"; then
        COMPOSE_ERROR="docker does not answer: $(tail -n 1 <<<"$error")"
    elif ! docker buildx version >/dev/null 2>&1; then
        COMPOSE_ERROR="docker buildx is missing; install docker-buildx-plugin (Docker's packages) or docker-buildx (Ubuntu's)"
    else
        COMPOSE_ERROR="prebuild.sh failed, its error is above (the first build needs internet)"
    fi
    return 1
}

# crane, the simulator, when it is installed (its release installer: github.com/1unarzDev/crane_sim): the stack
# files of this workspace's packages (src/*/config/crane) go on crane's stack path (stacks: in
# ~/.config/crane/crane.yaml), so `crane sim up` runs the team's software, then crane pulls the images its sim
# needs. Without crane this says how to get it and changes nothing.
stage_crane() {
    local crane dirs=() d
    heading "crane simulator"
    crane="$(command -v crane || true)"
    [[ -n $crane || ! -x "$HOME/.local/bin/crane" ]] || crane="$HOME/.local/bin/crane"
    if [[ -z $crane ]]; then
        echo "crane is not installed; for the simulator run its release installer, then this stage again:"
        echo "  curl -fsSL https://github.com/1unarzDev/crane_sim/releases/latest/download/install.sh | bash -s -- --release"
        SKIPPED+=(crane); return
    fi
    for d in "$SCRIPT_DIR"/src/*/config/crane; do [[ -d $d ]] && dirs+=("$d"); done
    echo "This puts this workspace's crane stacks (${dirs[*]:-none}) on crane's stack path and pulls the images"
    echo "crane sim up needs (crane images pull)."
    approve "Set up crane for this workspace?" || { SKIPPED+=(crane); return; }
    ((${#dirs[@]})) && run env PYTHONPATH="$SCRIPT_DIR/tools" python3 -m astro.crane_stacks "${dirs[@]}"
    run "$crane" images pull || echo "WARNING: an image did not pull; crane images pull tries again."
    COMPLETED+=(crane)
}

# This computer's repositories (./hw.sh hosts repos: repos.all and its roles'): clone the missing ones
# under src/, keep them out of git status, then build them (hw.sh build) here when colcon is on PATH, else
# in the dev container. The profile set names them (hw.sh checks out a configured one on first use).
stage_repos() {
    local list name url branch exclude names=() build container pkgs
    heading "Workspace repositories"
    needs_profile repos || return 0
    list="$("$SCRIPT_DIR/hw.sh" hosts repos "${ROLES[@]}")" || { SKIPPED+=(repos); return; }
    echo "Clones this computer's repositories under src/ (existing checkouts are kept) and builds them (astro repos does the same):"
    sed 's/^/  /' <<<"$list"
    approve "Clone and build these repositories?" || { SKIPPED+=(repos); return; }
    exclude="$(git -C "$SCRIPT_DIR" rev-parse --path-format=absolute --git-path info/exclude 2>/dev/null || true)"
    while read -r name url branch; do
        if [[ -d "$SCRIPT_DIR/src/$name" ]]; then
            echo "src/$name exists; keeping it."
        elif ! GIT_TERMINAL_PROMPT=0 run git clone --branch "$branch" "$url" "$SCRIPT_DIR/src/$name"; then
            # A listed repository may not be published yet: the others still clone and build.
            echo "Cannot clone $url yet; skipping src/$name (rerun the repos stage once it exists)." >&2
            SKIPPED+=("repos:$name")
            continue
        fi
        names+=("src/$name")
        [[ -z "$exclude" ]] || git -C "$SCRIPT_DIR" check-ignore -q "src/$name/" && continue
        quote_command sh -c "echo /src/$name/ >> $exclude"
        $DRY_RUN || echo "/src/$name/" >>"$exclude"
    done <<<"$list"
    ((${#names[@]})) || { SKIPPED+=(repos-build); return; }
    # Their packages (package.xml names) and what they depend on, in the workspace's one build (hw.sh build).
    # A directory with COLCON_IGNORE (or AMENT_/CATKIN_IGNORE) hides its tree from colcon, so from this list too.
    pkgs=($(cd "$SCRIPT_DIR" && find "${names[@]}" -type d -exec sh -c \
        'for i in COLCON_IGNORE AMENT_IGNORE CATKIN_IGNORE; do [ ! -e "$1/$i" ] || exit 0; done; exit 1' _ {} \; -prune \
        -o -name package.xml -exec grep -m1 -ohP '<name>\s*\K[^<\s]+' {} + 2>/dev/null | sort -u || true))
    build=()
    if command -v colcon >/dev/null 2>&1; then
        build=(--ws "$SCRIPT_DIR")
    elif container="$(dev_container)" && [[ -n "$container" ]]; then
        build=(--container "$container")
    else
        echo "Start the dev container (the Compose dev service), then build: ./hw.sh build --container NAME -- --packages-up-to ${pkgs[*]}" >&2
        SKIPPED+=(repos-build)
    fi
    if ((${#build[@]} && ${#pkgs[@]})); then run "$SCRIPT_DIR/hw.sh" build "${build[@]}" -- --packages-up-to "${pkgs[@]}"; fi
    COMPLETED+=(repos)
}

stage_operator_key() {
    heading "Operator ssh key"
    echo "The TUI starts and reads parts on the other boat hosts over ssh with the operator key (~/.config/<the profile's operator_key>/id_ed25519)."
    echo "Creates it if missing and installs it on each registry host (./hw.sh hosts keys) the TUI cannot reach yet."
    approve "Provision the operator key on the boat hosts?" || { SKIPPED+=(operator-key); return; }
    run "$SCRIPT_DIR/hw.sh" hosts keys || { echo "Some hosts were not reached; rerun when they are up." >&2; SKIPPED+=(operator-key); return; }
    COMPLETED+=(operator-key)
}

stage_clock() {
    local servers allow="${ASTRO_NTP_ALLOW:-}" server file config service lan_server lan_subnet peers=""
    local chrony=false lan=false local_servers=() sources=/etc/chrony/astro-sources operators=() stratum=true serve_lan=false
    # The boats' computers: boat-clock decides whom chrony follows between the boats, with chrony settings of its own. This
    # stage's would let a clock jump into a recording, and Ubuntu 20.04's chrony doesn't start with a confdir line.
    if [[ -e "${ASTRO_BOAT_CLOCK:-/usr/local/sbin/boat-clock}" ]]; then
        echo "boat-clock keeps this computer's clock (sudo systemctl status boat-clock): the clock stage changes nothing."
        SKIPPED+=(clock)
        return
    fi
    # Serving the boat LAN as its operator laptop: never from a robot computer.
    [[ "$allow" != operator ]] || robot_guard "the operator time role (ASTRO_NTP_ALLOW=operator)"
    # "lan" names the vessel's time server (the registry's time_server role, TIME_SERVER_IP) and subnet
    # (LAN_SUBNET of the profile network env); the operator role's hosts (OPERATOR_IP) have internet time.
    # Read only for the lan and operator modes: generic mode and an unmatched machine have none.
    if [[ "${ASTRO_NTP_SERVER:-}" == lan || "$allow" == lan || "$allow" == operator ]]; then
        local env
        env="$(network_env)" || { echo "ASTRO_NTP_SERVER/ASTRO_NTP_ALLOW lan and operator need the vessel's network env (hw.sh env)." >&2; exit 1; }
        lan_server="$(net TIME_SERVER_IP)" lan_subnet="$(net LAN_SUBNET)"
        read -r -a operators <<<"$(net OPERATOR_IP)"
        [[ "${ASTRO_NTP_SERVER:-}" != lan || -n "$lan_server" ]] || {
            echo "ASTRO_NTP_SERVER=lan needs a time server (a registry host with the time_server role) for $env; add the role there or name the servers in ASTRO_NTP_SERVER." >&2; exit 1; }
        [[ "$allow" != lan && "$allow" != operator || -n "$lan_subnet" ]] || {
            echo "ASTRO_NTP_ALLOW=$allow needs LAN_SUBNET (the subnet to serve) in $env; set it there or name the subnet in ASTRO_NTP_ALLOW." >&2; exit 1; }
    fi
    servers=(${ASTRO_NTP_SERVER:-time.cloudflare.com})
    # A client of the LAN server also answers the LAN subnet, so every host can follow it.
    [[ "${servers[*]}" == lan ]] && servers=("$lan_server") peers="$lan_subnet" lan=true
    # The LAN server also follows an operator laptop that has internet time; "operator" serves the
    # subnet from such a laptop, and at local stratum 10 without internet too: its RTC keeps time, while
    # a boat computer without one boots far off and must follow the station's clock at the lake.
    [[ "$allow" == lan ]] && allow="$lan_subnet" serve_lan=true
    [[ "$allow" == operator ]] && allow="$lan_subnet"
    # Only a time server on the LAN (or another private address) is preferred and polled fast.
    for server in "${servers[@]}"; do
        if $lan || [[ "$server" =~ ^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.) ]]; then
            local_servers+=("$server")
        fi
    done
    # Listed after the loop: an operator laptop is a source, never preferred over the internet.
    $serve_lan && servers=("${operators[@]}" "${servers[@]}")
    command -v chronyd >/dev/null && ! systemctl is-active --quiet systemd-timesyncd && chrony=true
    # Serving time or following the LAN server needs chrony (the LAN query asks chrony): install it if missing and replace systemd-timesyncd with it.
    local switch=false
    if { [[ -n "$allow" ]] || $lan; } && ! $IMMUTABLE; then
        switch=true chrony=true
    fi
    heading "Automatic host time synchronization"
    $switch && echo "Installs chrony if missing and disables systemd-timesyncd, which cannot serve time or answer the LAN query."
    echo "Points the host's existing NTP client (chrony or systemd-timesyncd) at: ${servers[*]}."
    echo "Containers share the host clock. Set ASTRO_NTP_SERVER only when a local time server is available."
    if $chrony && ((${#local_servers[@]})); then
        echo "Prefers ${local_servers[*]} and polls it every 4-16 s; public servers stay as the fallback away from it."
    fi
    if [[ ! -e /sys/class/rtc/rtc0 ]] || grep -qs Jetson /proc/device-tree/model; then
        echo "No battery-backed clock here: it boots at the last saved time and steps on the first sync."
    fi
    for server in "${servers[@]}"; do
        [[ "$server" =~ ^[a-zA-Z0-9][a-zA-Z0-9.:-]*$ ]] || { echo "Invalid NTP server: $server" >&2; exit 2; }
    done
    if [[ -n "$allow" ]]; then
        [[ "$allow" =~ ^[0-9a-fA-F.:/]+$ ]] || { echo "Invalid ASTRO_NTP_ALLOW: $allow" >&2; exit 2; }
        if $stratum; then
            echo "Serves time to $allow (chrony allow) and keeps serving at local stratum 10 when the internet is gone."
        else
            echo "Serves time to $allow (chrony allow) while this host is synchronized."
        fi
    fi
    approve "Enable host time synchronization?" || { SKIPPED+=(clock); return; }
    if $switch; then
        command -v chronyd >/dev/null || [[ -x /usr/sbin/chronyd ]] || pkg_install chrony
        if systemctl is-enabled --quiet systemd-timesyncd 2>/dev/null || systemctl is-active --quiet systemd-timesyncd; then
            run sudo systemctl disable --now systemd-timesyncd
        fi
    fi
    file="$(mktemp)"
    if $chrony; then
        config=/etc/chrony.conf service=chronyd
        [[ -f /etc/chrony/chrony.conf ]] && config=/etc/chrony/chrony.conf service=chrony
        # Tests point the stage at a scratch configuration; its directory holds astro-sources.
        [[ -z "${ASTRO_CHRONY_CONF:-}" ]] || config="$ASTRO_CHRONY_CONF" sources="${ASTRO_CHRONY_CONF%/*}/astro-sources"
        [[ -f "$config" ]] || $DRY_RUN || { echo "Cannot locate the chrony configuration." >&2; exit 1; }
        : > "$file"
        for server in "${servers[@]}"; do
            if [[ " ${local_servers[*]} " == *" $server "* ]]; then
                printf 'server %s iburst prefer minpoll 2 maxpoll 4\n' "$server" >> "$file"
            else
                printf 'server %s iburst\n' "$server" >> "$file"
            fi
        done
        [[ -z "${ASTRO_NTP_SERVER:-}" ]] || printf 'pool time.cloudflare.com iburst\n' >> "$file"
        run sudo install -D -m 0644 "$file" "$sources/boat.sources"
        # Step (not slew) the first 3 updates after a start, so a cold boot converges at once.
        printf 'makestep 1 3\n' > "$file"
        # The single LAN server keeps serving with no upstream. Not orphan: it can hold off
        # serving for about 300 s after boot while it looks for orphan peers.
        [[ -z "$allow" ]] || printf 'allow %s\n' "$allow" >> "$file"
        [[ -z "$allow" ]] || ! $stratum || printf 'local stratum 10\n' >> "$file"
        [[ -z "$peers" || "$peers" == "$allow" ]] || printf 'allow %s\n' "$peers" >> "$file"
        run sudo install -D -m 0644 "$file" "$sources/astro.conf"
        run sudo rm -f "$sources/boat-serve.conf"
        grep -Fxq "confdir $sources" "$config" \
            || run sudo sh -c "printf '\nconfdir $sources\n' >> '$config'"
        grep -Fxq "sourcedir $sources" "$config" \
            || run sudo sh -c "printf '\nsourcedir $sources\n' >> '$config'"
    elif [[ -n "$allow" ]]; then
        echo "ASTRO_NTP_ALLOW needs chrony; systemd-timesyncd cannot serve time." >&2
        exit 1
    elif systemctl list-unit-files systemd-timesyncd.service --no-legend 2>/dev/null | grep -q timesyncd; then
        service=systemd-timesyncd
        # FallbackNTP is ignored while NTP= is set, so list public peers explicitly.
        printf '[Time]\nNTP=%s time.cloudflare.com time.google.com\nFallbackNTP=time.cloudflare.com\nPollIntervalMinSec=16\nPollIntervalMaxSec=64\n' \
            "${servers[*]}" > "$file"
        run sudo install -D -m 0644 "$file" /etc/systemd/timesyncd.conf.d/60-astro.conf
    else
        rm -f "$file"
        echo "Install chrony or systemd-timesyncd, then rerun this stage." >&2
        exit 1
    fi
    rm -f "$file"
    # The retired astro_clock container (chronyd as PID 1, host network) loops on its stale
    # /run/chronyd.pid after a power loss and holds UDP 123 against the host chrony: remove it.
    if $chrony && command -v docker >/dev/null && [[ "$(sudo docker inspect -f "{{.Config.Image}}" astro_clock 2>/dev/null)" == astro:clock-local ]]; then
        run sudo docker rm -f astro_clock
    fi
    run sudo systemctl enable --now "$service"
    run sudo systemctl restart "$service"
    if ! $DRY_RUN; then
        for _ in $(seq 30); do
            [[ "$(timedatectl show -p NTPSynchronized --value)" == yes ]] && break
            sleep 1
        done
        [[ "$(timedatectl show -p NTPSynchronized --value)" == yes ]] \
            || echo "NTP is not synchronized yet; check the network before installing packages." >&2
    fi
    echo "Offsets of the robot hosts: astro clock"
    COMPLETED+=(clock)
}

stage_gateway() {
    local subnet link gateway_ip unit hook device markers
    needs_profile gateway || return 0
    robot_guard "the gateway stage (claiming the gateway address)"
    network_env >/dev/null || exit 1
    subnet="$(net LAN_SUBNET)" gateway_ip="$(net GATEWAY_IP)"
    heading "Boat LAN internet gateway"
    echo "Forwards and NATs $subnet through this host's normal routing (WARP when connected),"
    echo "persisted as astro-gateway.service. Run it only on the device that serves as the boat gateway."
    echo "Its NetworkManager hook claims $gateway_ip on each link-up only while no other computer answers for it"
    echo "(arping -D) and never on a robot computer; ./hw.sh station release undoes the stage."
    [[ "$subnet" =~ ^[0-9.]+/[0-9]+$ ]] || { echo "Invalid LAN_SUBNET in $(network_env): $subnet" >&2; exit 2; }
    [[ "$gateway_ip" =~ ^[0-9.]+$ ]] || { echo "Invalid GATEWAY_IP in $(network_env): $gateway_ip" >&2; exit 2; }
    # The network the address is claimed on: the boat LAN, or the link network behind the boats' routers.
    link="$(python3 -I -c 'import ipaddress, sys
print(next((n for n in sys.argv[2:] if n and ipaddress.ip_address(sys.argv[1]) in ipaddress.ip_network(n, strict=False)), ""))' \
        "$gateway_ip" "$subnet" "$(net LINK_SUBNET)" 2>/dev/null)"
    [[ -n "$link" ]] || { echo "GATEWAY_IP $gateway_ip is in neither LAN_SUBNET nor LINK_SUBNET of $(network_env)" >&2; exit 2; }
    approve "Share this host's internet with $subnet?" || { SKIPPED+=(gateway); return; }
    # The hook's duplicate-address check needs iputils arping (another arping's -D means something else).
    if ! arping -V 2>&1 | grep -q iputils; then
        case "$(pkg_mgr)" in apt) pkg_install iputils-arping ;; *) pkg_install iputils ;; esac
        $DRY_RUN || arping -V 2>&1 | grep -q iputils \
            || echo "No iputils arping: the gateway hook will not claim $gateway_ip until it is installed." >&2
    fi
    # The boat routes internet back through us; accepting its default route loops.
    # A NetworkManager dispatcher claims the gateway address on whichever link joins the boat LAN.
    if command -v nmcli >/dev/null 2>&1 && [[ "$(nmcli -g RUNNING general 2>/dev/null)" == running ]]; then
        hook="$(mktemp)"
        # The robot markers the hook checks at each link-up (profile.py robot --markers: shell assignments).
        markers="$(python3 -I "$SCRIPT_DIR/devices/profile.py" robot "$SCRIPT_DIR" --markers)" || exit 1
        eval "$markers"
        sed -e "s|@SUBNET@|$link|g" -e "s|@GATEWAY@|$gateway_ip|g" -e "s|@PREFIX@|${link#*/}|g" \
            -e "s|@ROBOT_HOSTS@|$ROBOT_HOSTS|" -e "s|@ROBOT_MACS@|$ROBOT_MACS|" -e "s|@ROBOT_ADDRS@|$ROBOT_ADDRS|" \
            -e "s|@ROBOT_NAMES@|$ROBOT_NAMES|" "$SCRIPT_DIR/devices/gateway-hook.sh" > "$hook"
        run sudo install -m 0755 "$hook" /etc/NetworkManager/dispatcher.d/90-astro-gateway
        rm -f "$hook"
        for device in $(nmcli -g DEVICE device); do
            run sudo /etc/NetworkManager/dispatcher.d/90-astro-gateway "$device" up
        done
    fi
    unit="$(mktemp)"
    # Rules name no interfaces except docker0, which is never a target for the boat LAN.
    # They go in DOCKER-USER when Docker owns FORWARD. Doubled dollars are systemd's escape.
    cat > "$unit" <<EOF
[Unit]
Description=Share this host's internet with the boat LAN ($subnet)
After=network-pre.target docker.service iptables.service nftables.service
PartOf=docker.service iptables.service

[Service]
Type=oneshot
RemainAfterExit=yes
# Traffic follows the host's routing, so it uses WARP when connected and the
# default uplink otherwise. Each rule is added once.
ExecStart=/bin/sh -c 'c=FORWARD; iptables -nL DOCKER-USER >/dev/null 2>&1 && c=DOCKER-USER; r() { t=\$\$1; k=\$\$2; shift 2; iptables -t \$\$t -C \$\$k "\$\$@" 2>/dev/null || iptables -t \$\$t -I \$\$k 1 "\$\$@"; }; r filter \$\$c -s $subnet ! -o docker0 -j ACCEPT; r filter \$\$c -d $subnet -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT; r nat POSTROUTING -s $subnet ! -d $subnet ! -o docker0 -j MASQUERADE'
# Keep the boat LAN on the main table ahead of WARP's rule at 9999.
ExecStart=/bin/sh -c 'ip rule show priority 9000 | grep -q "to $subnet" || ip rule add priority 9000 to $subnet lookup main'

[Install]
WantedBy=multi-user.target
EOF
    run sudo install -m 0644 "$unit" /etc/systemd/system/astro-gateway.service
    rm -f "$unit"
    if $DRY_RUN; then
        quote_command sudo tee /etc/sysctl.d/90-astro-gateway.conf
    else
        echo net.ipv4.ip_forward=1 | sudo tee /etc/sysctl.d/90-astro-gateway.conf >/dev/null
    fi
    run sudo sysctl -q -p /etc/sysctl.d/90-astro-gateway.conf
    run sudo systemctl daemon-reload
    run sudo systemctl enable astro-gateway.service
    run sudo systemctl restart astro-gateway.service
    COMPLETED+=(gateway)
}

stage_boat() {
    local subnet gateway_ip env lease_mac lease_ip candidate type device="" address uuid mac reserved="" saved session_device session_ip
    needs_profile boat || return 0
    env="$(network_env)" || exit 1
    subnet="$(net LAN_SUBNET)" gateway_ip="$(net GATEWAY_IP)"
    heading "Boat LAN computer"
    echo "Moves the wired boat link (the one addressed in $subnet) to the router's DHCP reservation"
    echo "under a 120 s auto-revert, turns Wi-Fi off once that link is up and this session is not"
    echo "on Wi-Fi, advertises NAME.local over IPv4 only, and raises net.core.rmem_max to the 4 MiB"
    echo "that config/fastdds.xml requests."
    approve "Configure this host as a boat LAN computer?" || { SKIPPED+=(boat); return; }
    if command -v nmcli >/dev/null 2>&1 && [[ "$(nmcli -g RUNNING general 2>/dev/null)" == running ]]; then
        while IFS=: read -r candidate type; do
            [[ "$type" == ethernet ]] || continue
            address="$(ip -4 -o addr show dev "$candidate" to "$subnet" | awk '{print $4; exit}')"
            [[ -n "$address" ]] && { device="$candidate"; break; }
        done < <(nmcli -g DEVICE,TYPE device)
    else
        echo "NetworkManager is not running; configure wired DHCP and Wi-Fi off in the OS image." >&2
    fi
    session_device=""
    if [[ -n "${SSH_CONNECTION:-}" ]]; then
        read -r _ _ session_ip _ <<<"$SSH_CONNECTION"
        session_device="$(ip -o addr show | awk -v a="$session_ip" 'index($4, a "/") == 1 {print $2; exit}')"
    fi
    if [[ -z "$device" ]]; then
        echo "No wired link is on $subnet; leaving the network unchanged."
    elif ip -4 -o addr show dev "$device" to "$subnet" | grep -q " $gateway_ip/"; then
        echo "$device holds the gateway address $gateway_ip; leaving the gateway's network unchanged."
        device=""
    else
        [[ "$session_device" == "$device" ]] \
            && echo "This session runs over $device; run on the console or under systemd-run/tmux so a dropped link cannot stop the setup." >&2
        uuid="$(nmcli -g GENERAL.CON-UUID device show "$device")"
        mac="$(cat "${HW_SYSFS_NET:-/sys/class/net}/$device/address")"
        while read -r lease_mac _ lease_ip; do
            [[ "$lease_mac" == "${mac,,}" ]] && reserved="$lease_ip"
        done < <(python3 -I "$SCRIPT_DIR/devices/profile.py" leases "$env")
        if [[ "$(nmcli -g ipv4.method,ipv4.addresses connection show uuid "$uuid" | tr '\n' ' ')" == "auto  " ]]; then
            echo "$device already takes DHCP (${address%/*})."
        else
            # Revert to the saved profile unless the reservation is confirmed within 120 s.
            saved="$(nmcli -t -f ipv4.method,ipv4.addresses,ipv4.gateway,ipv4.dns connection show uuid "$uuid" \
                | sed -E 's/^([^:]*):(.*)$/\1 "\2"/' | tr '\n' ' ')"
            run sudo systemd-run --collect --unit astro-boat-revert --on-active=120 \
                sh -c "nmcli connection modify $uuid $saved && nmcli device reapply $device"
            run sudo nmcli connection modify "$uuid" ipv4.method auto ipv4.addresses "" ipv4.gateway "" ipv4.dns "" connection.autoconnect yes
            run sudo nmcli device reapply "$device"
            if ! $DRY_RUN; then
                for _ in $(seq 30); do
                    address="$(ip -4 -o addr show dev "$device" dynamic to "$subnet" | awk '{print $4; exit}')"
                    [[ -n "$address" && ( -z "$reserved" || "${address%/*}" == "$reserved" ) ]] && break
                    address=""; sleep 2
                done
                [[ -n "$address" ]] || { echo "No DHCP reservation on $device; the profile reverts in 120 s." >&2; exit 1; }
            fi
            run sudo systemctl stop astro-boat-revert.timer
        fi
        [[ -z "$reserved" ]] && echo "Add $mac to STATIC_LEASES in $env for a fixed address." >&2
    fi
    if [[ -z "$device" ]]; then
        echo "Leaving Wi-Fi on: no wired boat link."
    elif [[ -n "$session_device" && "$(nmcli -g GENERAL.TYPE device show "$session_device" 2>/dev/null)" == wifi ]]; then
        echo "Leaving Wi-Fi on: this session uses $session_device; rerun over the wired link."
    else
        # NetworkManager persists the radio state across reboots.
        run sudo nmcli radio wifi off
    fi
    ensure_mdns boat
    if $DRY_RUN; then
        quote_command sudo tee /etc/sysctl.d/90-astro-dds.conf
    else
        echo net.core.rmem_max=4194304 | sudo tee /etc/sysctl.d/90-astro-dds.conf >/dev/null
    fi
    run sudo sysctl -q -p /etc/sysctl.d/90-astro-dds.conf
    COMPLETED+=(boat)
}

# Without linger, logind's RemoveIPC deletes this user's /dev/shm (the Fast DDS segments of an
# ipc=host container) when the last login session closes.
ensure_linger() {
    [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" == yes ]] && return
    echo "Enabling linger for $USER so closing the last SSH session keeps /dev/shm."
    run sudo loginctl enable-linger "$USER"
}

stage_jetson() {
    local mode swap=/swapfile size=16G
    needs_profile jetson || return 0
    heading "Jetson host"
    if [[ ! -r /proc/device-tree/compatible ]] || ! grep -aqi tegra /proc/device-tree/compatible; then
        echo "Not a Jetson; skipping."
        SKIPPED+=(jetson)
        return
    fi
    # Prefer the Super power mode where the board has one.
    mode="$(sed -n 's/.*POWER_MODEL ID=\([0-9]*\) NAME=MAXN_SUPER .*/\1/p' /etc/nvpmodel.conf 2>/dev/null || true)"
    [[ -n "$mode" ]] || mode="$(sed -n 's/.*POWER_MODEL ID=\([0-9]*\) NAME=MAXN .*/\1/p' /etc/nvpmodel.conf 2>/dev/null || true)"
    echo "Sets the persistent nvpmodel power mode ${mode:-?} (MAXN), adds a $size swap file at $swap,"
    echo "and boots to the headless multi-user target (the desktop stops at the next boot)."
    [[ "$mode" =~ ^[0-9]+$ ]] || { echo "No MAXN power mode in /etc/nvpmodel.conf." >&2; exit 1; }
    approve "Configure this Jetson for headless full-power use?" || { SKIPPED+=(jetson); return; }
    # nvpmodel keeps the mode across boots; answer no to its reboot prompt and report it instead.
    if [[ "$(nvpmodel -q 2>/dev/null | sed -n 2p)" != "$mode" ]]; then
        run_shell "echo no | sudo nvpmodel -m $mode"
    fi
    if ! grep -q "^$swap " /proc/swaps; then
        [[ -e "$swap" ]] || run sudo fallocate -l "$size" "$swap"
        run sudo chmod 600 "$swap"
        run sudo mkswap "$swap"
        run sudo swapon "$swap"
    fi
    grep -q "^$swap " /etc/fstab || run sudo sh -c "printf '%s none swap sw 0 0\n' '$swap' >> /etc/fstab"
    run sudo systemctl set-default multi-user.target
    ensure_linger
    $DRY_RUN || nvpmodel -q 2>/dev/null | head -1
    COMPLETED+=(jetson)
}

main() {
    detect_platform
    show_probe
    echo
    echo "No commands have been run. Each selected stage will explain and preview its commands."
    approve "Continue with this setup plan?" || { echo "Cancelled."; exit 0; }

    has_component clock && stage_clock
    has_component docker && stage_docker
    has_component gpu && stage_gpu
    has_component devices && stage_devices
    has_component devtools && stage_devtools
    has_component deps && stage_deps
    has_component mdns && stage_mdns
    has_component compose && stage_compose
    has_component repos && stage_repos
    has_component crane && stage_crane
    has_component gateway && stage_gateway
    has_component boat && stage_boat
    has_component jetson && stage_jetson
    has_component operator-key && stage_operator_key

    heading "Summary"
    $DRY_RUN && printf 'Planned:   %s\n' "${COMPLETED[*]:-none}" || printf 'Completed: %s\n' "${COMPLETED[*]:-none}"
    printf 'Skipped:   %s\n' "${SKIPPED[*]:-none}"
    if [[ " ${COMPLETED[*]} " == *" docker " || " ${COMPLETED[*]} " == *" devices " ]]; then
        echo "Log out and back in before relying on new group memberships."
    fi
    ! $REBOOT_NEEDED || echo "Reboot for the GPU boot changes to take effect."
    [[ -z "$BOOT_ERROR" ]] || echo "WARNING: $BOOT_ERROR." >&2
    echo "Rerun ./setup.linux.sh --components devices to reapply and list device access."
    [[ -z "$COMPOSE_ERROR" ]] || {
        echo "The dev image was not built: $COMPOSE_ERROR. Then run ./setup.linux.sh --components compose" >&2
        exit 1
    }
}

main
