# Architecture

Setup and usage: [README](README.md).

## The problem

A robot team works across several kinds of computers: laptops, the robot's onboard computers (Jetson, Raspberry
Pi), a shore or ground station, and a simulator. Each needs the same ROS 2 Jazzy environment, the same team code
built the same way, and a way to start, record, test and tune the robot that survives an ssh drop in the field.
astro_dock is that shared workspace and tooling. It is generic on purpose: it holds no facts about any one team,
robot, network or machine. Those live in a *profile set* (a separate git repository of YAML profiles) and in the
team's own repositories, which astro_dock checks out under `src/` and `profiles/` without tracking them.

## How it fits together

There are three layers, each built on the one before:

1. **Setup and the container.** `setup.linux.sh` (or `setup.mac.sh`, `setup.windows.bat`) installs host
   dependencies and builds or pulls the dev container defined in `.devcontainer/`. The repository itself is the
   container's workspace.
2. **Device tooling, `hw.sh`.** Low-level, profile-driven configuration of hosts and devices (Jetson, lidar,
   radio, router, the host fleet), plus the workspace build, team repo checkout and profile sync. It reads the
   profile set through `devices/profile.py`.
3. **The `astro` tool, `tools/astro/`.** The high-level field tool: start the robot's stacks on their hosts,
   show status, record and fetch bags, run tests, write measured results into the team's state file, and keep
   the day's log. Every verb composes plain ROS 2 commands. Robot facts come from the `astro:` section of the
   robot's profile, loaded by `tools/astro/config.py`.

Data flows one way: a profile set (the fleet, its vessels and stations, their devices and hosts) is read by
`hw.sh` and `astro`; they act on hosts over ssh and `docker exec`; and what a day produces (logs, bags, test
results) lands under the data root as `DATE/` folders. The data root is the profile's `astro.data`, else
`$ASTRO_DATA` (the container sets it from `data.root` in `config/run.yaml`), else `bags/` in the workspace; a
simulated instance adds `i<N>/`.

## Codemap

### Top level

- `hw.sh`: entry point of the device tooling, `./hw.sh [--vessel V] [--host H] KIND VERB [ARGS]`. KIND is a YAML
  file of the vessel's profile chain whose `driver:` names a script under `devices/`.
- `setup.linux.sh`, `setup.mac.sh`, `setup.windows.bat`: staged installers; `--dry-run` previews the stages.
- `deps.yaml`: astro_dock's own host dependencies, by name from `config/host-deps.yaml`.
- `colcon_defaults.yaml`: the workspace's colcon settings.

### `devices/`

The device contract and its drivers. `devices/lib.sh` holds shared helpers (logging, env layering, profile
values, ssh). `devices/profile.py` implements layered profiles: each profile directory has a `profile.yaml`
(with `extends:` naming its parent) and one `KIND.yaml` per device kind, merged parent first. The fleet is the
one profile without `extends`. Drivers live in `devices/<kind>/<name>.sh`: `devices/jetson/l4t.sh`,
`devices/lidar/vlp16.sh`, `devices/radio/airmax.sh`, `devices/router/ddwrt.sh`, `devices/hosts/fleet.sh`. Other
scripts back `hw.sh` verbs: `devices/build.sh` (the one colcon build), `devices/repos.sh` (clone the profile's
team repos under `src/`), `devices/deps.sh` (merge every repo's `deps.yaml`), `devices/overlay.sh` (test a
worktree in place), and `devices/field.sh` with its pure logic in `devices/field.py`.

### `tools/astro/`

The `astro` command. `tools/bin/astro` puts `tools/` on the path and calls `astro.cli.main`.

- `cli.py`: argument parsing and the verb table (`VERBS`); dispatches to the modules below.
- `config.py`: resolves the robot (`--robot`, `ASTRO_ROBOT`, else this machine's registry host) and loads the
  `astro:` section of its profile, which points at team files (tests, bag presets, state file, state check).
- `stacks.py`: `astro up|down|logs`; each long-running stack starts on its own host, detached from the ssh
  session. `look.py`, sent there, finds what runs outside astro, also the programs a killed launch left.
- `remote.py`: `astro on NAME` and `astro sim`; where a command runs (ssh then `docker exec`, or locally for a
  simulated robot).
- `status.py`, `health.py`, `probe.py`: the `astro status` page, per-subsystem health and topic rates.
- `rec.py`, `fetch.py`, `sync.py`, `bagscan.py`: recording bags, finding and copying them across the robot's
  computers, and keeping a computer's bags in sync.
- `field.py`: the field log (`astro check|issue|sync|show`), a git repository the profile names.
- `help.py`: the `astro help` browser over each package's `help.yaml`.
- `plan.py`: the day plan's stages, shown by `astro status` and used to group `astro help`.
- `update.py`, `snapshot.py`, `clock.py`, `docs.py`: fast-forward checkouts and rebuild, snapshot and restore a
  robot computer, compare host clocks, and say where information lives.
- `durable.py`: writes that survive a power cut (a file holds either its old or its new content).
- `crane_stacks.py`: puts team stack directories on a simulator's stack path.
- `style.py`: the shared look of terminal screens.

### `tools/astro/engine/`

The generic test engine, with no robot-specific words. `procedures.py` defines the test types a team's tests
file composes (still, couple, speed, steps, nav2, watch). `runner.py` is the single ROS node of a test run: it
publishes `geometry_msgs/Twist` commands and records odometry. `fit.py` is the pure maths. `results.py` writes
result files under `DATE/results/` and tracks each test's status (pending, aborted, stale, measured).
`apply.py` writes a result into the state file. `log.py` writes the day's `log.txt` and publishes each line.

### `.devcontainer/`

The container images and their composition. `Dockerfile.deps`, `Dockerfile.dev`, `Dockerfile.jetson` and
`Dockerfile.sitl` build the images; `docker-compose.yml` plus one `docker-compose.override.*.yml` per platform
(linux, mac, windows, nvidia, jetson, jetson-jp7, rpi, immutable) run them. `prebuild.sh` picks the platform (a Jetson
by its L4T release) and, on a JetPack 7 host, builds `Dockerfile.jetson-jp7` there: core plus the OAK camera driver,
lidar-inertial odometry and GPU inference (24.5 GB on disk against core's 7.8).
`postcreate.sh`, `run_env.py` and `install-check.py` set up and check a container.

### Other directories

- `config/`: shared defaults: `config/run.yaml` (ROS discovery, data root, transport), `config/fastdds.xml`,
  `config/host-deps.yaml`, RViz and Qt styling, the banner.
- `net/`: `net/mesh.sh` (a private WARP mesh) and `net/share.sh`.
- `.github/workflows/`: CI that builds and checks the container images, promotes hardware-validated Jetson
  images, prunes the registry, and rejects committed keys.
- `src/`: the workspace's ROS packages. Only the `src/ros_tcp_endpoint` submodule is tracked; team repos are
  cloned here by `devices/repos.sh` and ignored.
- `profiles/`: the profile set checkout (`./hw.sh profile sync URL`), ignored.
- `tests/`: unit tests (`python3 -m unittest discover -s tests`), the landing gate `tests/smoke.sh`, and a
  complete fixture profile set in `tests/data/profiles` that tests use instead of a real fleet.

## Invariants

- **No team facts in tracked files.** `tests/test_agnostic.py` fails when a tracked file names a specific
  team's robots, hosts or network; such facts go in the profile set. Its `PENDING` list holds the files still
  being cleaned and may only shrink.
- **The device contract.** Every driver implements `status`, `plan`, `apply`, `verify` and `rollback`, and
  `hw.sh` refuses a driver that lacks one. `status` and `plan` change nothing.
- **astro composes plain ROS 2.** A person or agent can do anything astro does with `ros2` commands; astro adds
  no hidden robot interface.
- **State writes are reversible.** `astro apply` backs up the state file, runs the profile's check, and rolls
  back when the check refuses; each apply is appended to a history file so `astro undo` can reverse it.
- **A test run stops safely.** On Ctrl-C or any error the test runner publishes zero commands before exiting.
- **Secrets stay out of repositories.** They live in `~/.config/astro/secrets.env`; CI's no-keys workflow guards
  this.

## Boundaries

- astro_dock owns the workspace, container, device tooling and the generic `astro` tool.
- A profile set owns the fleet: robots, hosts, devices, networks, pins, and the `astro:` section naming the
  team's tests, bag presets and state file.
- Team repositories under `src/` own robot code and may add `help.yaml` entries for `astro help`.
- Named hardware pins come from tether, a separate package; astro only exports `TETHER_MAP`.
