#!/usr/bin/env bash
# devices/repos.sh [PROFILE_URL] [--dry-run] [--role ROLE...]: this computer's team repositories (./hw.sh hosts repos: the profile's
# repos.all and its roles', from its sources) cloned under src/ and built. A checkout already there is kept (astro
# update moves it); one that cannot be cloned yet is skipped and named. Clones stay out of astro_dock's git status.
# The build is the workspace's one build (hw.sh build): here when colcon is on PATH (inside the dev container),
# else in the running dev container. PROFILE_URL first points this computer at that profile set (hw.sh profile
# sync URL), for a first setup in one command. astro repos and setup.linux.sh's repos stage run this.
set -uo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
dry=false roles=() url=
while (($#)); do
    case $1 in
        --dry-run) dry=true ;;
        --role) roles+=(--role "${2:?--role needs a value}"); shift ;;
        -h|--help) sed -n '2,8s/^# \{0,1\}//p' "${BASH_SOURCE[0]}"; exit 0 ;;
        -*) echo "repos: unknown option $1 (--dry-run, --role ROLE)" >&2; exit 2 ;;
        *) url=$1 ;;
    esac
    shift
done
run() { printf '+ %s\n' "$*"; $dry || "$@"; }
if [[ -n $url ]]; then
    run "$root/hw.sh" profile sync "$url" || { echo "repos: could not sync the profile set from $url" >&2; exit 2; }
fi

list="$("$root/hw.sh" hosts repos "${roles[@]}" 2>/dev/null)" || {
    [[ -n $url ]] && $dry && { echo "repos: (dry run) the list comes from that profile set once it is synced"; exit 0; }
    echo "repos: no profile set on this computer yet, so no repository list:" >&2
    echo "  astro profile sync URL      (your team's profile repository), then astro repos again" >&2
    exit 2
}
[[ -n $list ]] || { echo "repos: the profile names no repositories for this computer"; exit 0; }
exclude="$(git -C "$root" rev-parse --path-format=absolute --git-path info/exclude 2>/dev/null || true)"
cloned=() kept=() failed=()
while read -r name from branch; do
    [[ -n $name ]] || continue
    if [[ -d "$root/src/$name" ]]; then
        kept+=("$name")
        continue
    fi
    echo "repos: cloning $name ($from, $branch)"
    if ! GIT_TERMINAL_PROMPT=0 run git clone --branch "$branch" "$from" "$root/src/$name"; then
        failed+=("$name")
        continue
    fi
    cloned+=("$name")
    if [[ -n $exclude ]] && ! git -C "$root" check-ignore -q "src/$name/"; then
        $dry || echo "/src/$name/" >>"$exclude"
    fi
done <<<"$list"
((${#kept[@]})) && echo "repos: already here: ${kept[*]} (astro update keeps them current)"
((${#failed[@]})) && echo "repos: could not clone: ${failed[*]} (no access, or not published yet; astro repos tries again)" >&2

# Build every listed repository that is here (a new clone, or one never built), with what it needs.
dirs=()
while read -r name _; do [[ -n $name && -d "$root/src/$name" ]] && dirs+=("src/$name"); done <<<"$list"
if $dry; then
    echo "repos: (dry run) then builds the packages in: ${dirs[*]} ${cloned[*]}"
    exit 0
fi
((${#dirs[@]})) || exit 1
pkgs=($(cd "$root" && find "${dirs[@]}" -type d -exec sh -c \
    'for i in COLCON_IGNORE AMENT_IGNORE CATKIN_IGNORE; do [ ! -e "$1/$i" ] || exit 0; done; exit 1' _ {} \; -prune \
    -o -name package.xml -exec grep -m1 -ohP '<name>\s*\K[^<\s]+' {} + 2>/dev/null | sort -u || true))
((${#pkgs[@]})) || { echo "repos: no ROS packages to build"; exit 0; }
if command -v colcon >/dev/null 2>&1; then
    build=(--ws "${ROS_WS:-$root}")
else
    container="$( (source "$root/devices/lib.sh" && hw_dev_container "$root") 2>/dev/null || true)"
    # only a container whose workspace is this checkout (another checkout's astro_dev has the same name)
    if [[ -n $container ]] && ! docker inspect -f '{{range .Mounts}}{{println .Source}}{{end}}' "$container" 2>/dev/null \
            | grep -qxF "$(cd "$root" && pwd -P)"; then
        container=
    fi
    if [[ -z $container ]]; then
        echo "repos: to build them, start the dev container (astro start) and run astro repos there" >&2
        exit 1
    fi
    build=(--container "$container")
fi
echo "repos: building ${pkgs[*]}"
run "$root/hw.sh" build "${build[@]}" -- --packages-up-to "${pkgs[@]}" || exit 1
((${#failed[@]})) && exit 1
echo "repos: done"
