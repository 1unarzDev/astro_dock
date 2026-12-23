#!/usr/bin/env bash
# On squirtle-jetson, sensors stopped: copies this folder and the camera's compose file to ~/squirtle-sensors, links
# ~/bin/boat-sensors to it and starts the container, so the boat doesn't depend on a checkout. Again after each change.
# With `load DIR` first the image, the compiled models (32 min) and the calibration from a copy that `save DIR` made.
set -euo pipefail
here=$(dirname "$(readlink -f "$0")") to=~/squirtle-sensors image=astro:jetson-jp5-zed5
volumes=(astro_zed5_zed_resources astro_zed5_zed_settings)
if pgrep -f '__node:=zed_container' >/dev/null; then echo "the camera runs: boat-sensors stop first"; exit 1; fi
case "${1:-}" in
    save) mkdir -p "$2"; docker save "$image" | gzip -1 > "$2/image.tar.gz"
        for v in "${volumes[@]}"; do docker run --rm -v "$v:/v:ro" --user root --entrypoint tar "$image" -C /v -cz . > "$2/$v.tar.gz"; done
        exit ;;
    load) docker load < "$2/image.tar.gz"
        for v in "${volumes[@]}"; do docker volume create "$v" >/dev/null
            docker run --rm -i -v "$v:/v" --user root --entrypoint tar "$image" -C /v -xz < "$2/$v.tar.gz"; done ;;
    '') ;;
    *) sed -n '2,4s/^# \?//p' "$0"; exit 2 ;;
esac
rm -rf "$to.new"; mkdir -p "$to.new" ~/bin
find "$here" -maxdepth 1 -type f -exec cp -t "$to.new" {} +    # not __pycache__
cp "$here/../.devcontainer/docker-compose.zed5.yml" "$to.new"
git -C "$here" log -1 --format='%h %cs %s' > "$to.new/VERSION"
rm -rf "$to"; mv "$to.new" "$to"
ln -sfn "$to/boat-sensors" ~/bin/boat-sensors
docker compose -f "$to/docker-compose.zed5.yml" up -d --no-build --force-recreate   # the folder is a new one
cat "$to/VERSION"
