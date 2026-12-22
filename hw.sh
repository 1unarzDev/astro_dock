#!/usr/bin/env bash
# Robot device tooling: ./hw.sh [--vessel V] [--host H] KIND VERB [ARGS]. KIND is a YAML file of the
# vessel's profile chain (PROFILES/<vessel>/KIND.yaml, merged over its parents) whose `driver:` names
# devices/<driver>.sh. PROFILES is the user's profile set (ASTRO_PROFILES, else the profiles/ checkout of
# ASTRO_PROFILES_URL; ~/.config/astro/profiles.env); without one, generic mode.
# Every driver implements status, plan, apply, verify and rollback; status and plan change nothing.
set -Eeuo pipefail

HW_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
HW_PROGRAM=${HW_PROGRAM:-${0##*/}}
# shellcheck source=devices/lib.sh
source "$HW_ROOT/devices/lib.sh"
HW_REQUIRED=(status plan apply verify rollback)
HW_HEARTBEAT_UNIT=astro-operator-heartbeat.service   # station take's systemd --user service

# hw_driver NAME: source devices/NAME.sh and refuse it unless it implements the whole contract.
hw_driver() {
    local verb missing=()
    HW_DRIVER_FILE=${HW_DRIVERS:-$HW_ROOT/devices}/$1.sh
    [[ $1 =~ ^[a-z0-9_]+/[a-z0-9_]+$ && -r $HW_DRIVER_FILE ]] || die "No driver '$1' ($HW_DRIVER_FILE)"
    # shellcheck source=/dev/null
    source "$HW_DRIVER_FILE"
    for verb in "${HW_REQUIRED[@]}"; do
        declare -F "driver_$verb" >/dev/null || missing+=("driver_$verb")
    done
    ((${#missing[@]} == 0)) || die "Driver $1 breaks the device contract: missing ${missing[*]}"
}

verbs() { declare -F | sed -n 's/^declare -f driver_//p' | grep -vx usage | tr '\n' ' '; }

# The commands besides KIND VERB, as usage prints them (usage|description, split at the last |);
# `hw.sh COMMAND --help` prints its own line.
HW_COMMANDS=(
    "whoami [--root|--registry|--pins|--paths]|this machine's host and vessel, and how found (or the profile root, the registry, or --pins: the pin map layers for tether, or --paths: the network env, the registry and the pin map layers, one per line, from one lookup)"
    "env [KEY]|the vessel's network env path, or one of its keys or role addresses (<ROLE>_IP)"
    "profile show [NAME]|a merged profile (no secrets)"
    "profile sync [URL [REF]]|check out your profile set at the latest of its branch, or at its pin (URL: record a new source, following its default branch; REF: a branch to follow, or a commit or tag to pin)"
    "secrets check|the secrets file and the missing key names (never values)"
    "device VERB KIND [ARGS]|one device kind's VERB (status, plan, apply, verify, rollback; KIND VERB is the same); device kinds lists the kinds and their drivers"
    "hot [REPO...] [--all] [--host NAME] [--untracked] [--dry-run]|put the working tree (uncommitted edits too; untracked files only with --untracked) of src/REPO, astro_dock or profiles on the boat hosts running it, directly or through the operator station, and build once per host (no REPO: pick a changed one; --dry-run: route, commits, files, build; sends nothing)"
    "station take [--dry-run] [--i-am-the-station]|make this computer the operator station (boat link, gateway and time roles, keys, station file, and a heartbeat service if the profile names one); refused on a robot computer unless --i-am-the-station"
    "station status|who holds the vessel's gateway address: this computer or the one answering for it on the LAN; warns (and fails) when it is a robot computer"
    "station release [--dry-run]|undo station take here: the gateway hook, address, service and rules, the heartbeat service and this computer's station file (also undoes a mistaken take on a robot computer)"
    "overlay PATH [--base REF] [--all] [--dry-run]|colcon-build a worktree's packages touched against REF (origin/main) as an overlay on the workspace install, in the dev container; prints the source line"
    "pyenv PATH|the PYTHONPATH that runs a worktree's pure-Python packages from source, no colcon"
    "repos [PROFILE_URL] [--dry-run] [--role ROLE]|(PROFILE_URL: profile sync it first) clone the team repositories the profile names for this computer under src/ (missing ones only) and build them"
    "build [--ws DIR] [--container NAME] [-- ARGS]|the workspace's colcon build of DIR (in NAME, default its ROS_WS), from clean when its image or colcon defaults changed"
    "image [--pull] [--local]|the dev image the Compose config names (--pull: when the registry has a newer one; --local: the local image built on it)"
)

# command_usage [NAME]: the usage lines of every command, or of NAME only.
command_usage() {
    local line
    for line in "${HW_COMMANDS[@]}"; do
        [[ -n ${1:-} && ${line%% *} != "$1" && ${line%|*} != "$1" ]] \
            || printf '       %s %-26s %s\n' "$HW_PROGRAM" "${line%|*}" "${line##*|}"
    done
}

usage() {
    local kind
    printf 'Usage: %s [--robot R] [--host H] KIND VERB [ARGS]   (KIND VERB --help for details)\n' "$HW_PROGRAM"
    command_usage
    printf '\n'
    printf 'Without a match, --robot R (or ASTRO_ROBOT; --vessel, ASTRO_VESSEL: its old name) picks the robot;\n'
    printf 'and --host H (or ASTRO_HOST) the host.\n'
    printf 'An operator laptop is a control station: a registry host with the operator role, --host NAME\n'
    printf 'of no registry, or an address on one vessel'"'"'s LAN_SUBNET (never a boat computer).\n'
    if [[ -z $HW_PROFILES_ROOT ]]; then
        printf 'Generic mode: no profiles (%s profile sync URL [REF], or ASTRO_PROFILES=DIR), so no device kinds.\n' "$HW_PROGRAM"
        return
    fi
    printf 'Kinds in profile %s%s:\n' "${HW_PROFILE_CHAIN// / -> }" \
        "${HW_SCOPE_ERROR:+ (the fleet; no vessel, so only hosts repos runs)}"
    for kind in $HW_PROFILE_KINDS; do
        (hw_load_kind "$kind" 2>/dev/null; printf '  %-8s %s\n' "$kind" "$(cfg driver)")
    done
}

# profiles_source: " (URL following BRANCH|pinned to REF, commit[; stale pin note])" for the profiles/
# checkout of a configured source.
profiles_source() {
    [[ -z ${ASTRO_PROFILES:-} && -n ${ASTRO_PROFILES_URL:-} ]] || return 0
    hw_profiles_follow
    printf ' (%s %s, %s%s)' "$(hw_url_shown "$ASTRO_PROFILES_URL")" "$(hw_profiles_at)" \
        "$(git -C "$HW_PROFILES_ROOT" rev-parse --short HEAD 2>/dev/null)" "${HW_PROFILES_STALE:+; $HW_PROFILES_STALE}"
}

whoami_report() {
    if [[ -z $HW_PROFILES_ROOT ]]; then
        printf 'profiles  none: generic mode (%s profile sync URL [REF], or ASTRO_PROFILES=DIR)\n' "$HW_PROGRAM"
        return
    fi
    printf 'profiles  %s%s\n' "$HW_PROFILES_ROOT" "$(profiles_source)"
    printf 'fleet     %s; members %s\n' "$HW_FLEET" "$HW_MEMBERS"
    printf 'host      %s (%s)\n' "${ASTRO_HOST:-none}" "$HW_SELF_HOW"
    [[ -z $HW_SELF_MEMBER ]] || printf 'station   %s\n' "$HW_SELF_MEMBER"
    heartbeat_report
    if [[ -n $ASTRO_VESSEL ]]; then
        printf 'vessel    %s (%s)\n' "$ASTRO_VESSEL" "$HW_SCOPE_HOW"
        printf 'network   %s\n' "${ASTRO_NETWORK_ENV:-none}"
        printf 'registry  %s\n' "${ASTRO_REGISTRY:-none}"
    else
        printf 'vessel    none: pass --vessel V (device verbs and env need one)\n'
    fi
}

# The operator heartbeat service of station take, when installed here.
heartbeat_report() {
    local state
    [[ -f ${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$HW_HEARTBEAT_UNIT ]] || return 0
    state=$(${HW_SYSTEMCTL:-systemctl} --user is-active "$HW_HEARTBEAT_UNIT" 2>/dev/null) || true
    printf 'heartbeat %s (%s; %s station release stops it)\n' "${state:-unknown}" "$HW_HEARTBEAT_UNIT" "$HW_PROGRAM"
}

# secrets check: the fleet's secrets.keys (KEY, or KEY? when optional) against the environment and the
# secrets file. Names only; fails when a required key is missing.
secrets_check() {
    local keys key missing=() optional=() rc=0
    printf 'secrets   %s (%s)\n' "$HW_SECRETS" "$( [[ -e $HW_SECRETS ]] && stat -L -c 'mode %a' -- "$HW_SECRETS" || echo missing)"
    keys=${HW_PROFILES_ROOT:+$HW_PROFILES_ROOT/${HW_FLEET:-}/secrets.keys}
    [[ -n $keys && -r $keys ]] || { printf 'keys      none listed (no secrets.keys in the fleet profile)\n'; return 0; }
    while read -r key _; do
        [[ $key =~ ^([A-Z][A-Z0-9_]*)(\??)$ ]] || continue
        [[ -n ${!BASH_REMATCH[1]:-} ]] && continue
        if [[ -n ${BASH_REMATCH[2]} ]]; then optional+=("${BASH_REMATCH[1]}"); else missing+=("${BASH_REMATCH[1]}"); fi
    done <"$keys"
    printf 'missing   %s\n' "${missing[*]:-none}"
    printf 'optional  %s (unset)\n' "${optional[*]:-none}"
    ((${#missing[@]} == 0)) || rc=1
    return "$rc"
}

need_scope() { [[ -z $HW_SCOPE_ERROR ]] || die "$HW_SCOPE_ERROR"; }

# Global flags: --robot R (--vessel, its old name), --host H.
while (($#)); do
    case $1 in
        --robot) [[ -n ${2:-} ]] || die "--robot requires a name"; ASTRO_ROBOT=$2; unset ASTRO_PROFILE_DIR; shift 2 ;;
        --vessel) [[ -n ${2:-} ]] || die "--vessel requires a name"; ASTRO_VESSEL=$2; unset ASTRO_ROBOT ASTRO_PROFILE_DIR
                  shift 2 ;;    # the old name of --robot
        --host) [[ -n ${2:-} ]] || die "--host requires a name"; ASTRO_HOST=$2; shift 2 ;;
        *) break ;;
    esac
done
# profile sync needs no profile root: it makes one.
if [[ "${1:-} ${2:-}" == "profile sync" && ! " ${3:-} " =~ \ (-h|--help)\  ]]; then
    hw_profiles_config
    [[ -z ${3:-} ]] || hw_profiles_use "$3" "${4:-}"
    hw_profiles_sync "${4:+fresh}"
    exit 0
fi
# station take says "reboot needed" before anything else.
if [[ "${1:-} ${2:-}" == "station take" ]]; then
    # shellcheck source=devices/field.sh
    source "$HW_ROOT/devices/field.sh"
    station_kernel
fi
# overlay and pyenv work on a worktree, build and image are the workspace's build and its dev image: no profiles.
if [[ ${1:-} =~ ^(overlay|pyenv|build|image|repos)$ ]]; then
    if [[ " ${*:2:2} " =~ \ (-h|--help)\  ]]; then command_usage "$1" | sed '1s/^      /Usage:/'; exit 0; fi
    [[ $1 != repos ]] || exec bash "$HW_ROOT/devices/repos.sh" "${@:2}"
    [[ $1 != build ]] || exec bash "$HW_ROOT/devices/build.sh" "${@:2}"
    [[ $1 != image ]] || exec bash "$HW_ROOT/.devcontainer/dev-image.sh" "${@:2}"
    exec bash "$HW_ROOT/devices/overlay.sh" "$@"
fi
hw_init
if [[ " ${*:2:2} " =~ \ (-h|--help)\  && -n $(command_usage "${1:-}") ]]; then
    command_usage "$1" | sed '1s/^      /Usage:/'
    exit 0
fi
case ${1:-} in
    ''|-h|--help|help) usage; exit 0 ;;
    whoami)
        case ${2:-} in
            --root) printf '%s\n' "$HW_PROFILES_ROOT" ;;
            --registry) printf '%s\n' "${ASTRO_REGISTRY:-}" ;;
            # dev.bashrc's one lookup per shell: the network env (empty unless readable, as env requires),
            # the registry and the pin map layers
            --paths) [[ -r ${ASTRO_NETWORK_ENV:-} ]] && printf '%s\n' "$ASTRO_NETWORK_ENV" || echo
                     printf '%s\n' "${ASTRO_REGISTRY:-}" "${TETHER_MAP:-}" ;;
            --pins) printf '%s\n' "${TETHER_MAP:-}" ;;
            *) whoami_report ;;
        esac
        exit 0
        ;;
    secrets)
        [[ ${2:-} == check ]] || die "Usage: $HW_PROGRAM secrets check"
        secrets_check
        exit
        ;;
    profile)
        [[ ${2:-} == show ]] || die "Usage: $HW_PROGRAM profile show [NAME] | profile sync [URL [REF]]"
        [[ -n $HW_PROFILES_ROOT ]] || die "$HW_SCOPE_ERROR"
        dir=$HW_PROFILE
        if [[ -n ${3:-} ]]; then
            [[ $3 =~ ^[a-z0-9][a-z0-9_-]*$ && -f $HW_PROFILES_ROOT/$3/profile.yaml ]] \
                || die "No profile '$3' in $HW_PROFILES_ROOT"
            dir=$HW_PROFILES_ROOT/$3
        fi
        exec python3 -I "$HW_ROOT/devices/profile.py" show "$dir"
        ;;
    env)
        need_scope
        [[ -n $ASTRO_NETWORK_ENV ]] || die "Profile ${HW_PROFILE_CHAIN// / -> } names no network_env"
        [[ -r $ASTRO_NETWORK_ENV ]] || die "The network env $ASTRO_NETWORK_ENV is missing"
        if [[ -z ${2:-} ]]; then printf '%s\n' "$ASTRO_NETWORK_ENV"; exit 0; fi
        [[ $2 =~ ^[A-Z][A-Z0-9_]*$ ]] || die "Not an env key: $2"
        # Network values and role keys (<ROLE>_IP) only: secrets and other variables are never printed.
        exec python3 -I "$HW_ROOT/devices/profile.py" value "$ASTRO_NETWORK_ENV" "${ASTRO_REGISTRY:-}" "$2"
        ;;
    device)
        case ${2:-} in
            kinds)
                for kind in $HW_PROFILE_KINDS; do
                    (hw_load_kind "$kind" 2>/dev/null; d=$(cfg driver); [[ -z $d ]] || printf '%s\t%s\n' "$kind" "$d")
                done
                exit 0
                ;;
            ''|-*) command_usage device | sed '1s/^      /Usage:/'; exit 2 ;;
        esac
        [[ -n ${3:-} ]] || die "Usage: $HW_PROGRAM device VERB KIND [ARGS] (device kinds lists the kinds)"
        set -- "$3" "$2" "${@:4}"
        ;;
    hot|station)
        # shellcheck source=devices/field.sh
        source "$HW_ROOT/devices/field.sh"
        need_scope
        hw_load_kind hosts
        hw_driver "$(cfg driver)"
        "${1}_main" "${@:2}"
        exit
        ;;
esac
[[ $1 =~ ^[a-z0-9_]+$ ]] || die "Not a device kind: $1"
HW_KIND=$1
# Without a vessel only the fleet-wide `hosts repos` (the repositories per role) and `hosts compose` run.
[[ "$HW_KIND ${2:-}" =~ ^hosts\ (repos|compose)$ ]] || need_scope
hw_load_kind "$HW_KIND"
hw_driver "$(cfg driver)"
verb=${2:-}
if [[ -z $verb || $verb == -h || $verb == --help ]]; then
    if declare -F driver_usage >/dev/null; then driver_usage; else printf 'Verbs: %s\n' "$(verbs)"; fi
    exit 0
fi
[[ $verb =~ ^[a-z_]+$ && $verb != usage ]] && declare -F "driver_$verb" >/dev/null \
    || die "$HW_KIND has no verb '$verb' (verbs: $(verbs))"
"driver_$verb" "${@:3}"
