#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
selection="${ASTRO_RUN_CONFIG:-}"
if (($#)); then
    [[ $# == 2 && $1 == --config && -n $2 ]] || { echo 'Usage: prebuild.sh [--config FILE]' >&2; exit 2; }
    selection="$2"
fi
hw="$script_dir/../hw.sh"
os_type=linux

if [[ "$(uname -s)" == Darwin ]]; then
    os_type=mac
elif [[ -n "${WSL_DISTRO_NAME:-}" ]]; then
    os_type=windows
elif [[ "$(uname -s)" == Linux ]]; then
    arch="$(uname -m)"
    if command -v rpm-ostree >/dev/null 2>&1 || command -v bootc >/dev/null 2>&1 || [[ -e /run/ostree-booted ]]; then
        os_type=immutable
    elif [[ "$arch" == aarch64 ]] && [[ -r /proc/device-tree/model ]] && grep -aqi jetson /proc/device-tree/model; then
        os_type=jetson
    elif [[ "$arch" == aarch64 ]] && { [[ -f /etc/rpi-issue ]] || { [[ -r /proc/device-tree/model ]] && grep -aqi raspberry /proc/device-tree/model; }; }; then
        os_type=rpi
    elif command -v nvidia-smi >/dev/null 2>&1; then
        os_type=nvidia
    fi
else
    echo "Unsupported host kernel: $(uname -s)" >&2
    exit 1
fi

adapter="$os_type"
if [[ "$os_type" == jetson ]]; then
    case "$(head -n 1 /etc/nv_tegra_release 2>/dev/null)" in
        '# R36 '*) ;;
        '# R39 '*) adapter=jetson-jp7 ;;
        *) echo 'Unsupported JetPack: expected JetPack 6 (L4T R36) or 7.2 (R39); JetPack 5 is on legacy/jp5-foxy.' >&2; exit 1 ;;
    esac
fi
override_file="${script_dir}/docker-compose.override.${adapter}.yml"
[[ -f "$override_file" ]] || { echo "Missing Compose adapter: $override_file" >&2; exit 1; }
if [[ -n "$selection" && "$os_type" != linux ]]; then
    echo 'Selected YAML supports Linux static off-boat only.' >&2; exit 2
fi
# Stage every derivation; selected validation never damages the active adapter.
work_file="$(mktemp "${script_dir}/.adapter.XXXXXX")"
trap 'rm -f "$work_file" "$work_file.bak" "$work_file.err" "$script_dir/docker-compose.override.yml.new"' EXIT
cp "$override_file" "$work_file"
host_name="${ASTRO_HOSTNAME:-$(uname -n)}"
host_name="${host_name%%.*}"
[[ "$host_name" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]] || {
    echo "Invalid host name: $host_name" >&2; exit 1;
}
# Inject into the generated adapter only, for every service it defines, so each
# container is named after its device. docker-compose.yml keeps its base alias
# (ASTRO_ALIAS); Docker adds the actual hostname to /etc/hosts itself.
sed -i.bak -E "/^  (dev):$/a\\
    hostname: ${host_name}\\
    extra_hosts: [\"${host_name}:127.0.1.1\"]
" "$work_file"
if command -v getent >/dev/null; then
    device_gids=()
    for group in dialout video render gpio; do
        device_gid="$(getent group "$group" | cut -d: -f3 || true)"
        [[ "$device_gid" =~ ^[0-9]+$ ]] && device_gids+=("$device_gid")
    done
    if ((${#device_gids[@]})); then
        gid_list="$(IFS=,; echo "${device_gids[*]}")"
        sed -i.bak "/^  dev:$/a\\
    group_add: [${gid_list}]
" "$work_file"
    fi
fi
# This workspace also at its host path, where the worktrees' .git files point (their gitdirs live here).
host_ws="$(cd "$script_dir/.." && pwd -P)"
if [[ "$host_ws" =~ ^/[A-Za-z0-9_./@+-]+$ ]]; then
    if [[ -n "$(sed -n '/^  dev:$/,/^  [^ ]/{/^    volumes:$/p;}' "$work_file")" ]]; then
        sed -i.bak "/^  dev:$/,/^  [^ ]/{/^    volumes:$/a\\
      - ${host_ws}:${host_ws}
}" "$work_file"
    else
        sed -i.bak "/^  dev:$/a\\
    volumes:\\
      - ${host_ws}:${host_ws}
" "$work_file"
    fi
fi
# The robot this host resolves (hw.sh whoami), written into the adapter as ASTRO_ROBOT so the container keeps
# it, also off the robot's LAN; ASTRO_ROBOT where Compose runs overrides it. Nothing else of the robot is
# pinned: the dev shell resolves its ROS domain, discovery range, network env, registry and pin map from ASTRO_ROBOT
# (dev.bashrc, astro env), so `astro use R` can switch them. Without a robot the container has ROS 2's default
# domain (ASTRO_ROS_DOMAIN_ID overrides it). No PyYAML here: macOS has none.
robot_fix="rerun prebuild with ASTRO_ROBOT=NAME (hw.sh --robot), or set ASTRO_ROBOT=NAME where the dev container opens"
robot=""
reason() { sed -e 's/\x1b\[[0-9;]*m//g' -e '$!d' "$work_file.err"; }
profiles_error=""
if ! profiles_root="$("$hw" whoami --root 2>"$work_file.err")"; then
    profiles_error=1
    echo "WARNING: hw.sh cannot load the profiles ($(reason)); the dev container gets no robot." >&2
elif [[ -z "$profiles_root" ]]; then
    echo "Robot: none, generic mode (no profiles)"
elif robot="$("$hw" whoami 2>"$work_file.err" | sed -n 's/^vessel  *\([a-z0-9][a-z0-9_-]*\) (.*/\1/p')"; [[ -z "$robot" ]]; then
    "$hw" env >/dev/null 2>"$work_file.err" || true
    {
        echo "WARNING: This host resolves no robot (see ./hw.sh whoami): $(reason)"
        echo "WARNING: The dev container gets none. An operator laptop off the robot's LAN or prebuilt with"
        echo "WARNING: --host and no robot: $robot_fix."
    } >&2
fi
# The dev container's names (container, hostname alias, operator config directory): the profile's
# (hw.sh hosts compose: hosts.yaml container:) into .env, which Compose reads for docker-compose.yml's
# variables; without a profile, or one that names none, its generic defaults. Regenerated on each run.
# A failing hw.sh (bad profile, no PyYAML) also leaves the generic names, which would rename this host's
# container and config dir on the next compose up: said, with hw.sh's reason. Generic mode (no profiles) has none.
names=""
if [[ -n "$profiles_root" || -n "$profiles_error" ]] && ! names="$("$hw" hosts compose)"; then
    names=""
    echo "WARNING: hw.sh hosts compose failed (above): the dev container gets docker-compose.yml's generic names" \
        "(container, hostname alias, config dir) unless ASTRO_CONTAINER, ASTRO_ALIAS, ASTRO_CONFIG_DIR are set. Fix it and rerun prebuild." >&2
fi
{ echo '# Written by prebuild.sh from the profile (hw.sh hosts compose); rerun prebuild to change it.'
  [[ -z "$names" ]] || printf '%s\n' "$names"; } > "$script_dir/.env"
# As docker-compose.yml resolves them (devices/lib.sh hw_dev_name: the environment, else .env, else its default).
source "$script_dir/../devices/lib.sh"
config_dir="$(hw_dev_name "$script_dir/.." ASTRO_CONFIG_DIR)"
container="$(hw_dev_name "$script_dir/..")"
# Host operator config dir, bind-mounted by docker-compose.yml (Docker would create it root-owned).
mkdir -p "${HOME}/.config/${config_dir}" "${HOME}/worktrees" "${HOME}/.cache/wt"
# The registry host this machine is (by hostname or MAC; never a --host or generic guess) as ASTRO_HOST,
# for what names the machine inside a container (the operator heartbeat); hw.sh there resolves the same.
astro_host=""
[[ -z "$profiles_root" ]] || astro_host="$("$hw" whoami 2>/dev/null | sed -n 's/^host  *\([A-Za-z0-9][A-Za-z0-9._-]*\) (\(hostname\|MAC\) .*/\1/p')"
if [[ -n "$robot$astro_host" ]]; then
    [[ -z "$robot" ]] || echo "Robot $robot for the dev container${ASTRO_ROBOT:+ (ASTRO_ROBOT=$ASTRO_ROBOT there overrides it)}"
    lines=()
    [[ -z "$astro_host" ]] || lines+=("      ASTRO_HOST: \"\${ASTRO_HOST:-$astro_host}\"")
    [[ -z "$robot" ]] || lines+=("      ASTRO_ROBOT: \"\${ASTRO_ROBOT:-$robot}\"")
    lines="$(printf '%s\n' "${lines[@]}")"
    # Into services.dev.environment (a mapping in every adapter), replacing an adapter's own values.
    awk -v lines="$lines" '
        { line[NR] = $0 }
        END {
            for (i = 1; i <= NR; i++) if (line[i] == "  dev:") { start = i; break }
            if (!start) { print "prebuild: the adapter has no services.dev" > "/dev/stderr"; exit 1 }
            for (stop = start + 1; stop <= NR && line[stop] !~ /^([^ ]|  ?[^ ])/; stop++)
                if (line[stop] == "    environment:") env = stop
            for (i = 1; i <= NR; i++) {
                if (i > start && i < stop && line[i] ~ /^      (ROS_DOMAIN_ID|ASTRO_ROBOT|ASTRO_VESSEL|ASTRO_HOST|ASTRO_NETWORK_ENV|ASTRO_REGISTRY|TETHER_MAP):/) continue
                print line[i]
                if (env ? i == env : i == start) {
                    if (!env) print "    environment:"
                    print lines
                }
            }
        }' "$work_file" > "$work_file.bak" && mv "$work_file.bak" "$work_file"
fi
operator_file="${HOME}/.config/${config_dir}/run.yaml"
if [[ "$os_type" == linux && ( -n "$selection" || -f "$operator_file" ) ]]; then
    files=(--file "$script_dir/../config/run.yaml")
    [[ ! -f "$operator_file" ]] || files+=(--file "$operator_file")
    [[ -z "$selection" ]] || files+=(--file "$selection")
    python3 -I "$script_dir/run_env.py" "${files[@]}" --adapter "$work_file" \
        --output "$script_dir/docker-compose.override.yml.new"
    mv "$script_dir/docker-compose.override.yml.new" "$script_dir/docker-compose.override.yml"
else
    mv "$work_file" "$script_dir/docker-compose.override.yml"
fi
echo "Selected ${adapter} adapter: $override_file"
# Pull the dev image when the registry has a newer one than this machine (dev-image.sh: the one resolver
# of the dev image, which the testing preview and sim use too).
"$script_dir/dev-image.sh" --pull >/dev/null || true
# JetPack 7's image is a layer on core built here (cached; ASTRO_IMAGE replaces it, ASTRO_NO_PULL=1 keeps the local core).
if [[ "$adapter" == jetson-jp7 && -z "${ASTRO_IMAGE:-}" ]]; then
    pull=(--pull); [[ "${ASTRO_NO_PULL:-0}" != 1 ]] || pull=()
    docker compose -f "$script_dir/docker-compose.yml" -f "$script_dir/docker-compose.override.yml" build "${pull[@]}" dev \
        || { docker image inspect astro-jetson-jp7:local >/dev/null 2>&1 && echo "WARNING: could not rebuild the JetPack 7 image; keeping the local one." >&2; } \
        || { echo "Could not build the JetPack 7 image; the error is above (it needs docker access and buildx, and internet the first time)." >&2; exit 1; }
fi
# Warn when the running dev container is not built on the image its tag now names (after a
# pull). Dev Containers adds a UID layer on top, so the tag's layers must prefix the container's.
compose=(docker compose -f "$script_dir/docker-compose.yml" -f "$script_dir/docker-compose.override.yml")
running="$(docker inspect --format '{{.Image}}' "$container" 2>/dev/null || true)"
if [[ -n "$running" ]]; then
    expected="$("${compose[@]}" config --images dev 2>/dev/null || true)"
    layers() { docker image inspect --format '{{json .RootFS.Layers}}' "$1" 2>/dev/null || true; }
    tag_layers="$(layers "$expected")"
    [[ -z "$tag_layers" || "$(layers "$running")" == "${tag_layers%]}"* ]] \
        || echo "WARNING: $container is not running the current $expected; recreate it with compose up -d dev." >&2
fi
