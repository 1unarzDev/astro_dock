# astro_dock

### Overview

A ROS 2 Jazzy container workspace and the `astro` tool for running robots in the field. It holds no team or robot
facts: the fleet, network, hosts and tests live in a profile set and the team's own repos.

### Setup

```bash
git clone --recurse-submodules https://github.com/1unarzDev/astro_dock.git && cd astro_dock
./setup.linux.sh                    # asks before each stage; --dry-run previews them
tools/bin/astro start               # starts the dev container and opens a shell in it
astro repos URL                     # the profile set at URL, then clone and build the team repos it lists
astro profile                       # which host and robot this is
astro update                        # later: pull every checkout here and rebuild what changed
```

On Windows or macOS use `setup.windows.bat` or `./setup.mac.sh` with Docker Desktop running. This repository is the
container's workspace, and `~/.config` is mounted so state survives a rebuild.

### Usage

```bash
astro up                           # start the robot's stacks, each on its host
astro status                       # stacks, nodes, topics, recording, next test
astro rec start lean lake          # record a bag
astro test                         # pick a test; runs in this terminal, Ctrl-C = neutral
astro apply                        # write a measured result into the state file
astro mark "wind picked up"        # a line in the day's log
astro rec stop && astro rec fetch  # close the bag and copy it here
```

`astro help` browses every command, including each package's `help.yaml` entries (`astro mix 0.5 0 0`). Stacks run in
the background on their host, so an ssh drop never stops them. Logs, bags and results go under `DATA/DATE/`
(`$ASTRO_DATA`, else the profile's `astro.data`).

Named hardware pins come from [tether](https://github.com/1unarzDev/tether), a separate package: astro exports
`TETHER_MAP`, the `pins.yaml` of each profile in the chain (root first), and a sim profile's `pins.yaml` puts the
same pins on virtual boards.

Devices and hosts: `astro device status|plan|verify|apply KIND` and `astro device hosts apply`, which checks the synced
profile commit out on every host. Secrets live in `~/.config/astro/secrets.env`, never in a repo.
[tests/data/profiles](tests/data/profiles) is a complete example profile set.

### Development

Codemap: [ARCHITECTURE.md](ARCHITECTURE.md).

```bash
python3 -m unittest discover -s tests
tests/smoke.sh                 # contacts nothing; must pass before landing
```
