# shellcheck shell=bash
# Shared by hw.sh and the device drivers: logging, env layering, profile values, ssh and state helpers.
# Functions only: sourcing it changes nothing.

info() { printf '\033[1;34m[INFO]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[WARN]\033[0m %s\n' "$*" >&2; }
die() { printf '\033[1;31m[ERROR]\033[0m %s\n' "$*" >&2; exit 1; }

# hw_load_env FILE [KEY...]: KEY=value lines (quotes and CRLF stripped), only the given keys when named.
# A variable already set, even empty, wins.
hw_load_env() {
    local key value keys=" ${*:2} "
    [[ -r $1 ]] || return 0
    while IFS='=' read -r key value || [[ -n $key ]]; do
        [[ $key =~ ^[A-Z][A-Z0-9_]*$ ]] && [[ ! -v $key ]] && [[ $# == 1 || $keys == *" $key "* ]] || continue
        value=${value%$'\r'}
        [[ $value =~ ^\"(.*)\"$ || $value =~ ^\'(.*)\'$ ]] && value=${BASH_REMATCH[1]}
        printf -v "$key" '%s' "$value"
    done <"$1"
}

# hw_compose_default ROOT VAR: the default ROOT/.devcontainer/docker-compose.yml gives ${VAR:-default}.
hw_compose_default() { sed -n "s/.*\${$2:-\([^}]*\)}.*/\1/p" "$1/.devcontainer/docker-compose.yml" | head -n1; }

# hw_dev_name ROOT [VAR]: a dev container name (VAR, default ASTRO_CONTAINER) as Compose resolves it for the
# checkout ROOT: the environment, else ROOT/.devcontainer/.env's (prebuild.sh writes the hosts profile's names
# there), else docker-compose.yml's default.
hw_dev_name() {
    local var=${2:-ASTRO_CONTAINER} name
    name=${!var:-}
    [[ -n $name ]] || name=$(sed -n "s/^$var=//p" "$1/.devcontainer/.env" 2>/dev/null | tail -n1)
    printf '%s' "${name:-$(hw_compose_default "$1" "$var")}"
}

# hw_dev_container ROOT [--all]: the ID of the running dev container of the checkout ROOT (none when it is
# down; --all: a stopped one too): by its name, else by the labels Compose gives it (ROOT's .devcontainer
# project, service dev), so one created under an older default name is still this checkout's and is never
# created a second time.
hw_dev_container() {
    local id real ps=(ps -q)
    [[ ${2:-} != --all ]] || ps=(ps -aq)
    id=$(${HW_DOCKER:-docker} "${ps[@]}" --filter "name=^$(hw_dev_name "$1")\$" 2>/dev/null | head -n1)
    if [[ -z $id ]] && real=$(cd -- "$1" 2>/dev/null && pwd -P); then
        id=$(${HW_DOCKER:-docker} "${ps[@]}" --filter "label=com.docker.compose.project.working_dir=$real/.devcontainer" \
            --filter label=com.docker.compose.service=dev 2>/dev/null | head -n1)
    fi
    printf '%s\n' "$id"
}

# hw_secrets: the secrets file (ASTRO_SECRETS, default ~/.config/astro/secrets.env), refused unless
# private (mode 600 or 400) and outside every git work tree (a symlink is followed: one commit or
# `git add -f` away from a remote).
hw_secrets() {
    local mode real
    HW_SECRETS=${ASTRO_SECRETS:-${XDG_CONFIG_HOME:-$HOME/.config}/astro/secrets.env}
    if [[ -e $HW_SECRETS ]]; then
        mode=$(stat -L -c %a -- "$HW_SECRETS") || die "Cannot stat $HW_SECRETS"
        [[ $mode == [46]00 ]] || die "$HW_SECRETS is mode $mode; secrets must be private: chmod 600 $HW_SECRETS"
        real=$(realpath -e -- "$HW_SECRETS") || die "Cannot resolve $HW_SECRETS"
        if [[ $(git -C "$(dirname -- "$real")" rev-parse --is-inside-work-tree 2>/dev/null) == true ]]; then
            die "$HW_SECRETS resolves to $real, inside a git work tree; move it to ~/.config/astro/secrets.env (mode 600)"
        fi
        hw_load_env "$HW_SECRETS"
    fi
}

# The profile set is the user's, never astro_dock's. HW_PROFILES_CONFIG (ASTRO_PROFILES_CONFIG, default
# ~/.config/astro/profiles.env; set variables win) names it: ASTRO_PROFILES, a directory you keep up to
# date, or ASTRO_PROFILES_URL, a git repository hw.sh checks out at HW_ROOT/profiles (gitignored) where
# ASTRO_PROFILES_REF puts it (unset: the remote's default branch, followed; a branch: followed; a commit or
# tag: pinned). Neither: generic mode. Only those three keys load: the file is not private, unlike the
# secrets file. One reader for hw.sh and astro: profile.py source.
hw_profiles_config() {
    local out
    out=$(python3 -I "$HW_ROOT/devices/profile.py" source) || exit 1
    eval "$out"
}

# hw_url_shown URL: URL without its user[:token]@, for messages.
hw_url_shown() {
    if [[ $1 =~ ^([A-Za-z][A-Za-z0-9+.-]*://)[^/@]*@(.*)$ ]]; then
        printf '%s%s' "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}"
    else printf '%s' "$1"; fi
}

# hw_profiles_use URL [REF]: record the source in HW_PROFILES_CONFIG, keeping its other lines.
hw_profiles_use() {
    local tmp
    [[ -n $1 && $1 != -* ]] || die "Usage: $HW_PROGRAM profile sync [URL [REF]]"
    mkdir -p -- "$(dirname -- "$HW_PROFILES_CONFIG")" && tmp=$(mktemp "$HW_PROFILES_CONFIG.XXXXXX") || exit 1
    { grep -v '^ASTRO_PROFILES_\(URL\|REF\)=' "$HW_PROFILES_CONFIG" 2>/dev/null || :
      printf 'ASTRO_PROFILES_URL=%s\n' "$1"; [[ -z ${2:-} ]] || printf 'ASTRO_PROFILES_REF=%s\n' "$2"; } >"$tmp"
    chmod 644 -- "$tmp" && mv -- "$tmp" "$HW_PROFILES_CONFIG" || exit 1
    ASTRO_PROFILES_URL=$1 ASTRO_PROFILES_REF=${2:-}
}

# hw_profiles_follow [fresh]: how HW_ROOT/profiles follows ASTRO_PROFILES_REF (profile.py follow, the one
# rule): HW_PROFILES_BRANCH (the origin branch it follows) or HW_PROFILES_PIN (the commit it stays at),
# HW_PROFILES_TARGET (the commit it belongs at, a branch as last fetched) and HW_PROFILES_STALE (a stale
# pin's note). fresh: a pin holds as given.
hw_profiles_follow() {
    local out
    out=$(python3 -I "$HW_ROOT/devices/profile.py" follow "$HW_ROOT/profiles" "${ASTRO_PROFILES_REF:-}" "${1:-}") \
        || exit 1
    eval "$out"
}

# hw_profiles_at: "following BRANCH" or "pinned to REF" (a commit shortened), after hw_profiles_follow.
hw_profiles_at() {
    if [[ -n $HW_PROFILES_BRANCH ]]; then printf 'following %s' "$HW_PROFILES_BRANCH"
    elif [[ -z ${ASTRO_PROFILES_REF:-} ]]; then printf 'following its default branch (origin/HEAD unknown)'
    elif [[ $ASTRO_PROFILES_REF =~ ^[0-9a-f]{40}$ ]]; then printf 'pinned to %s' "${ASTRO_PROFILES_REF:0:7}"
    else printf 'pinned to %s' "$ASTRO_PROFILES_REF"; fi
}

# hw_profiles_sync [fresh]: HW_ROOT/profiles cloned (or fetched) from ASTRO_PROFILES_URL and checked out where
# ASTRO_PROFILES_REF puts it: no REF, the remote's latest default branch; a branch, its latest; a commit or
# tag, there (fresh: REF was just given). A stale pin (profile.py follow) is replaced by the branch it
# follows in HW_PROFILES_CONFIG. Refused over local changes, which belong in the profile repository.
hw_profiles_sync() {
    local dir=$HW_ROOT/profiles fresh=${1:-} default
    [[ -z ${ASTRO_PROFILES:-} ]] || die "ASTRO_PROFILES=$ASTRO_PROFILES is your own directory: update it there"
    [[ -n ${ASTRO_PROFILES_URL:-} ]] \
        || die "No profile source: $HW_PROGRAM profile sync URL [REF] records one in $HW_PROFILES_CONFIG"
    if [[ -e $dir/.git ]]; then
        [[ -z $(git -C "$dir" status --porcelain) ]] \
            || die "$dir has local changes: push them to the profile repository or discard them, then sync"
        git -C "$dir" remote set-url origin "$ASTRO_PROFILES_URL" && git -C "$dir" fetch -q --tags origin \
            || die "Cannot fetch $(hw_url_shown "$ASTRO_PROFILES_URL") into $dir"
    else
        [[ ! -e $dir ]] || rmdir -- "$dir" 2>/dev/null || die "$dir is not a git checkout; move it away to sync"
        git clone -q --no-checkout -- "$ASTRO_PROFILES_URL" "$dir" || die "Cannot clone $(hw_url_shown "$ASTRO_PROFILES_URL")"
        fresh=fresh
    fi
    # The remote's default branch as it is now, not as first cloned (never assumed to be main).
    [[ -n ${ASTRO_PROFILES_REF:-} ]] || git -C "$dir" remote set-head origin --auto >/dev/null 2>&1 || :
    hw_profiles_follow "$fresh"
    [[ -n $HW_PROFILES_TARGET ]] \
        || die "$(hw_url_shown "$ASTRO_PROFILES_URL") has no ${ASTRO_PROFILES_REF:-default branch (origin/HEAD)}"
    if [[ -n $HW_PROFILES_STALE ]]; then                    # recorded: no REF when it is the default branch
        default=$(git -C "$dir" symbolic-ref -q --short refs/remotes/origin/HEAD 2>/dev/null) || :
        [[ origin/$HW_PROFILES_BRANCH != "$default" ]] || default=''
        info "$HW_PROFILES_STALE" >&2
        hw_profiles_use "$ASTRO_PROFILES_URL" "${default:+$HW_PROFILES_BRANCH}"
    fi
    git -C "$dir" checkout -q --detach "$HW_PROFILES_TARGET" || die "Cannot check out $HW_PROFILES_TARGET in $dir"
    info "profiles $dir: $(hw_url_shown "$ASTRO_PROFILES_URL") $(hw_profiles_at) (${HW_PROFILES_TARGET:0:7})" >&2
    [[ -z $HW_PROFILES_PIN ]] || info "pinned: $HW_PROGRAM profile sync URL (no REF) follows the latest" >&2
}

# hw_profiles_root: ASTRO_PROFILES > HW_ROOT/profiles once it holds a profile > empty (generic mode); as astro
# finds it (profile.py root).
hw_profiles_root() {
    ASTRO_PROFILES=${ASTRO_PROFILES:-} python3 -I "$HW_ROOT/devices/profile.py" root "$HW_ROOT" || exit 1
}

# hw_init: layers environment > secrets file > the profile chain (devices/profile.py). Every profile of
# the root loads and is checked; resolution picks this machine's host (--host/ASTRO_HOST, else hostname or
# a permanent MAC in a registry's STATIC_LEASES) and robot (--robot/ASTRO_ROBOT, else its old name
# --vessel/ASTRO_VESSEL, else the host's). A host
# with the operator role, an unlisted --host NAME, or an unlisted machine with an address on exactly one
# vessel's LAN_SUBNET is a control station (HW_SELF_MEMBER, the fleet's station member; HW_SELF_ROLES);
# a boat computer never is.
# ASTRO_PROFILE_DIR (a directory) is for tests.
# Sets HW_PROFILE (the vessel's directory, else the fleet's), HW_PROFILE_CHAIN, HW_PROFILE_KINDS,
# HW_SCOPE_ERROR (non-empty without a robot), ASTRO_HOST, ASTRO_ROBOT (and ASTRO_VESSEL), ASTRO_NETWORK_ENV,
# ASTRO_REGISTRY (absolute, or empty) and TETHER_MAP (the chain's pins.yaml layers, for tether). Without a profile root (generic mode) HW_PROFILES_ROOT is empty.
hw_init() {
    local out
    hw_secrets
    hw_profiles_config
    HW_PROFILES_ROOT='' HW_SCOPE_ERROR='' HW_PROFILE_KINDS='' HW_PROFILE_CHAIN=''
    export ASTRO_HOST=${ASTRO_HOST:-} ASTRO_ROBOT=${ASTRO_ROBOT:-} ASTRO_VESSEL=${ASTRO_VESSEL:-}
    if [[ -n ${ASTRO_PROFILE_DIR:-} ]]; then
        HW_PROFILE=$ASTRO_PROFILE_DIR HW_PROFILES_ROOT=$(dirname -- "$ASTRO_PROFILE_DIR")
        out=$(python3 -I "$HW_ROOT/devices/profile.py" meta "$HW_PROFILE") || exit 1
        eval "$out"
        return
    fi
    # A configured source is checked out on first use; moving it to a new ref is `profile sync`.
    if [[ -z ${ASTRO_PROFILES:-} && -n ${ASTRO_PROFILES_URL:-} ]]; then
        if ! compgen -G "$HW_ROOT/profiles/*/profile.yaml" >/dev/null; then
            hw_profiles_sync
        else
            hw_profiles_follow
            [[ $HW_PROFILES_TARGET == "$(git -C "$HW_ROOT/profiles" rev-parse -q --verify HEAD 2>/dev/null)" ]] \
                || warn "profiles/ is not at its ref ($(hw_profiles_at), $HW_PROFILES_CONFIG): run $HW_PROGRAM profile sync"
        fi
    fi
    HW_PROFILES_ROOT=$(hw_profiles_root) || exit 1
    if [[ -z $HW_PROFILES_ROOT ]]; then
        HW_SCOPE_ERROR="No profiles (generic mode): $HW_PROGRAM profile sync URL [REF], or ASTRO_PROFILES=DIR"
        ASTRO_NETWORK_ENV=${ASTRO_NETWORK_ENV:-} ASTRO_REGISTRY=${ASTRO_REGISTRY:-} TETHER_MAP=${TETHER_MAP:-}
    else
        out=$(python3 -I "$HW_ROOT/devices/profile.py" resolve "$HW_PROFILES_ROOT") || exit 1
        eval "$out"
        export ASTRO_HOST ASTRO_ROBOT ASTRO_VESSEL
    fi
    # An empty ASTRO_NETWORK_ENV would read as "resolved, no network" to the consumers: never exported.
    [[ -n $ASTRO_NETWORK_ENV ]] || export -n ASTRO_NETWORK_ENV
    if [[ -n $TETHER_MAP ]]; then export TETHER_MAP; else export -n TETHER_MAP; fi
}

# hw_robot_guard WHAT [--i-am-the-station]: refuse WHAT (something only the operator station may do: claim the
# gateway address, serve the LAN its time) on a robot computer, as profile.py robot finds one; also when that
# check cannot run. Claimed by a boat computer, the gateway address clashes with the operator laptop's and
# takes both off the LAN. --i-am-the-station: go ahead anyway, with a warning.
hw_robot_guard() {
    local what=$1 why host=${HW_HOSTNAME:-$(uname -n)}
    host=${host%%.*}
    why=$(python3 -I "$HW_ROOT/devices/profile.py" robot "$HW_ROOT") || why="cannot tell whether it is one (devices/profile.py robot failed)"
    [[ -n $why ]] || return 0
    why=$(paste -sd ';' <<<"$why" | sed 's/;/; /g')
    if [[ ${2:-} == --i-am-the-station ]]; then
        warn "$host looks like a robot computer ($why); doing $what anyway (--i-am-the-station)"
        return 0
    fi
    printf '\033[1;31m[ERROR]\033[0m Refusing %s on %s: this is a robot computer (%s).\n' "$what" "$host" "$why" >&2
    printf 'Run it on the operator laptop instead. If %s really is the operator station, rerun with --i-am-the-station.\n' "$host" >&2
    [[ ! -e ${HW_NM_DISPATCHER:-/etc/NetworkManager/dispatcher.d}/90-astro-gateway ]] \
        || printf '%s already has the gateway hook from an earlier take: %s station release undoes it.\n' "$host" "${HW_PROGRAM:-hw.sh}" >&2
    return 1
}

# hw_load_kind KIND: the merged KIND.yaml of the profile chain as HW_* variables; set HW_* win.
hw_load_kind() {
    local out
    [[ -n $HW_PROFILE_CHAIN ]] || die "$HW_SCOPE_ERROR"
    [[ " $HW_PROFILE_KINDS " == *" $1 "* ]] || die "Profile $(basename -- "$HW_PROFILE") has no $1.yaml"
    out=$(python3 -I "$HW_ROOT/devices/profile.py" kind "$HW_PROFILE" "$1" "$ASTRO_NETWORK_ENV" "${ASTRO_REGISTRY:-}") || exit 1
    eval "$out"
}

# cfg a.b.c: a profile value (HW_A_B_C). cfg_keys a.b: the keys of a mapping. secret a.b: the value of
# the secrets key the profile names at a.b (credentials stay out of every repo; the profile names them).
hw_var() { local v=${1^^}; v=${v//[^A-Z0-9]/_}; printf 'HW_%s' "$v"; }
cfg() { local n; n=$(hw_var "$1"); printf '%s' "${!n:-}"; }
cfg_keys() { local n; n=$(hw_var "$1")__KEYS; printf '%s' "${!n:-}"; }
secret() {
    local key
    key=$(cfg "$1")
    [[ -z $key ]] && return 0
    [[ $key =~ ^[A-Z][A-Z0-9_]*$ ]] || die "$1 must name a secrets key, not '$key'"
    printf '%s' "${!key:-}"
}

# hw_with_password PASSWORD CMD...: run an ssh command that may ask for PASSWORD (sshpass when
# installed, else SSH_ASKPASS). The password travels in the environment, never on a command line.
hw_with_password() {
    local password=$1 askpass rc=0
    shift
    [[ -n $password ]] || { "$@"; return; }
    if command -v sshpass >/dev/null; then
        SSHPASS=$password sshpass -e "$@"
        return
    fi
    askpass=$(mktemp) && printf '#!/bin/sh\nprintf "%%s\\n" "$HW_ASKPASS"\n' >"$askpass" && chmod 700 "$askpass"
    HW_ASKPASS=$password SSH_ASKPASS=$askpass SSH_ASKPASS_REQUIRE=force "$@" || rc=$?
    rm -f -- "$askpass"
    return "$rc"
}

# hw_state NAME: a private state directory under XDG_STATE_HOME/astro_dock.
hw_state() {
    local dir=${XDG_STATE_HOME:-$HOME/.local/state}/astro_dock/$1
    mkdir -p -m 700 "$dir" && printf '%s\n' "$dir"
}
