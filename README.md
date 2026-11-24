# robot_application

The application takes a command such as "Pick up all cups at table B" and runs the XLeRobot pipeline: parse the
command with Qwen3 through Ollama, navigate to the table, align the base, run the VLA policy to clear the cups, and
return to where the task started.

It owns the command interface, the orchestration and the safety rules. Navigation, adjustment and the VLA policy
stay in their own repositories; the application talks to each through a thin adapter.

**Run on the robot (supervised, 2026-11-24):** the full pipeline with physical navigation, real table alignment and
the reverse away from the table; the VLA is still mock. See
[docs/INTEGRATION_STATUS.md](docs/INTEGRATION_STATUS.md#physical-runs-on-the-robot-2026-11-24). The default
configuration moves nothing.

## Repositories

| Part | Where | How the application uses it |
| --- | --- | --- |
| Application | this repository | Typed commands, Ollama/Qwen3 parsing, validation, orchestrator, adapters, configuration, task logs |
| Navigation | `~/determ/room-map-v1.0.0`, branch `feature/vln-navigation-api` | HTTP client for the VLN navigation API (`/api/v1`). A mock adapter is also provided |
| Adjustment | `~/determ/XLeRobot/software/examples/table_alignment` | Runs `align_to_table.py` as a subprocess |
| VLA | lerobot 0.7.0 in `~/determ/XLeRobot/.venv`, model in `models/pi05_base/` | Runs `lerobot-rollout` as a subprocess, robot type `xlerobot_nohead` (`plugins/`) |
| Ollama | external service, `qwen3:8b` | Command parsing only |

The application never starts, stops or restarts Ollama or the navigation service, and never changes ARM.

## Status

| Part | Status |
| --- | --- |
| Command parsing, validation, orchestrator, logging, interlocks | Working, tested |
| Navigation, mock adapter | Working, tested. Used by the default configuration |
| Navigation, HTTP adapter for the VLN API | Tested against a fake service and against the real `web/nav_api.py` code. Against the deployed service only `GET /health` and `GET /regions` have been sent. Physical mode is not verified |
| Adjustment adapter | Wraps the real script. Dry-run through the application measured the table on the robot (2026-11-19). The script itself reached `BASE_READY` on the robot when run by hand; a real-motion run through the application is still to do |
| VLA adapter | The real command starts and loads pi0.5, then stops at a gated tokenizer download. Never connected to a robot |
| pi0.5 model | `lerobot/pi05_base`, the generic base model. It is not trained for this robot and will not pick up cups |
| Cups-cleared and travel-readiness checks | Operator confirmation. No repository can measure either |

Details, blockers and open questions are in [docs/INTEGRATION_STATUS.md](docs/INTEGRATION_STATUS.md).

## Quick start

```bash
cd ~/determ/robot_application
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"

.venv/bin/robot-app doctor                              # configuration, Ollama, adapters
.venv/bin/robot-app run "Pick up all cups at table B"   # full pipeline, everything mock
.venv/bin/robot-app run "Go to table A"                 # navigation only
.venv/bin/python -m pytest                              # 137 tests, no hardware
```

`run` exits 0 on success and 1 on failure. `-v` prints every event, and each task is logged to
`logs/tasks/<task_id>.jsonl`.

## Configurations

| File | Navigation | Adjustment and VLA | Moves the real robot |
| --- | --- | --- | --- |
| `config/default.yaml` | Mock | Mock | No |
| `config/vln_sim.yaml` | VLN service, `simulation` mode | Mock | No, as long as the robot is disarmed in the room-map UI |
| `config/vln_sim_handover.yaml` | VLN service, `simulation` mode, with `base_handover` | Mock | No, with ARM off. Frees and retakes the real wheel port. Needs room-map `feature/robot-app-integration` and the bridge |
| `config/adjust_bench.yaml` | Mock (robot placed at table B by hand) | Real alignment, mock VLA | Yes, the base. Needs `--confirm-real-motion` |
| `config/physical_nav.yaml` | VLN service, `physical` mode | Mock | Yes, the base, driven by navigation. Needs ARM, live tracking and `--confirm-real-motion` |
| `config/physical_adjust.yaml` | VLN service, `physical` mode, with `base_handover` | Real alignment, mock VLA | Yes, the base: navigation, then the alignment. Needs ARM, live tracking, the tag cube on the table and `--confirm-real-motion` |
| `config/robot.example.yaml` | Mock (robot placed at the table by hand) | Real | Yes. Never run. Needs both real-motion switches |

Real motion needs `safety.allow_real_motion: true` in the file and `--confirm-real-motion` on the command line.

## Pipeline

For "Pick up all cups at table B":

1. Parse and validate the command.
2. Check that navigation is ready, in the expected execution mode, and knows the destination.
3. Navigate to the table. Navigation captures the starting pose before it moves.
4. Wait for confirmed arrival, stopping and control release.
5. Run the pose adjustment.
6. Confirm the adjustment finished and the base is stopped.
7. Run the VLA cup picking.
8. Verify that all cups are cleared. A finished rollout does not count.
9. Prepare the robot for travel.
   With `back_off` configured, reverse straight back (0.15 m by default) so the tray clears the table.
10. Navigate back to the saved starting pose.
11. Wait for confirmed arrival, stopping and control release.
12. Report overall success.

A navigation-only command ("Go to table A") runs steps 1 to 4.

## Navigation

The navigation service is the VLN API served by room-map on port 8000. The full mapping is in
[docs/NAVIGATION_CONTRACT.md](docs/NAVIGATION_CONTRACT.md).

| Where the application runs | `navigation.http.base_url` |
| --- | --- |
| On the DGX | `http://localhost:8000/api/v1` |
| Elsewhere on the LAN | `http://192.168.150.220:8000/api/v1` |

The service is started and stopped by hand on the DGX with `./start_roommap.sh` and `./stop_roommap.sh` in
`~/determ/room-map-v1.0.0`. Restarting it discards every operation and saved start reference, so a task that is
running at that moment fails.

Rules the application enforces on every navigation leg:

- One task ID for the whole pipeline and a new, unique operation ID for each leg.
- A leg hands over to the next stage only when `status` is `SUCCEEDED` and `goal_reached`, `base_stopped` and
  `control_released` are all true, in the expected execution mode, for the matching task and operation.
- A missing value is unknown, never true.
- An unanswered submission is retried only with the same operation ID and an identical body.
- The return leg goes to the start reference captured for that task. A fixed location such as the `home` region is
  never substituted, and a reference is not reused after a restart.
- Destinations are region IDs read from `GET /regions` at the start of each task.

### Execution mode

The service runs a goal in `simulation` (virtual robot) or `physical` (real robot), following the ARM toggle in the
room-map UI. The application keeps its own expected mode, `navigation.expected_execution_mode`, `simulation` by
default.

- Goals are sent with the expected mode, so the service refuses a goal without moving when ARM selects the other
  mode.
- A reply in another mode, or a mode that changes during an operation, cancels the leg and blocks everything after
  it.
- With `simulation` navigation, a real adjustment or VLA stage is refused when the configuration is loaded.
- `ready: true` from the service does not mean physical. Simulation is ready too.

## Failure handling

- A rejection, failure, timeout, malformed reply or unknown result stops the pipeline at that stage. The report
  names the stage and the reason.
- A timeout or a lost connection is never taken to mean the robot stopped. The application requests a cancel and
  waits for a final result that confirms stopping and control release.
- Requesting a cancel and having it confirmed are separate events.
- If a stop cannot be confirmed, the motion block is set. No task starts while it is set, and it survives a
  restart. After checking the robot: `robot-app clear-motion-block`.
- After a failure at the table the robot stays there. It returns only if recovery is configured and travel
  readiness is confirmed. Manipulation is never retried automatically.
- One task at a time, including across processes on the same machine.

## Running it on the DGX

The application runs on top of room-map. Start room-map the way its developer describes, then the application.
The application never starts or stops room-map, the bridge, Ollama, or ARM.

The reference is the VLN v1.1.0 User Guide and DGX Deployment (20 November 2026). v1.1.0 is the tag on commit
`fda643e`, the commit already deployed in `~/determ/room-map-v1.0.0`. The folder keeps its v1.0.0 name because the
launchers refer to it. The guide also records an unresolved turning and circling problem on the real base, so
physical navigation is not yet validated.

`start_roommap.sh` is a restart: it first stops any running room-map. Do not run it while a task is running.

### 1. Start the services (every time)

```bash
sudo systemctl start ollama                                    # qwen3:8b must be installed
~/determ/room-map-v1.0.0/start_roommap.sh                      # wait for "running"
```

Open the dashboard at `http://localhost:8000` (or `http://192.168.150.220:8000`) and leave **ARM off**.

### 2a. Simulation: navigation for real, everything else mock

The virtual robot drives; the real base must not. The base bridge is not needed.

```bash
cd ~/determ/robot_application
.venv/bin/robot-app --config config/vln_sim.yaml doctor
.venv/bin/robot-app --config config/vln_sim.yaml -v run "Go to the coffee table"
.venv/bin/robot-app --config config/vln_sim.yaml -v run "Pick up all cups at the computer table"
```

The configurations that use the VLN service name the tables as the room-map dashboard does: "coffee table"
(`coffee_table`) and "computer table" (`computer_table`), each sent as the region of the same id. "Table A" and
"table B" are only used by the mock and bench configurations.

If the virtual robot gets stuck (it keeps switching between planning and moving), it cannot be removed, but it
can be reset: `stop_roommap.sh` then `start_roommap.sh` puts it back at its start position. Or drive it to open
floor with the DRIVE controls in the dashboard. On 2026-11-19 it stuck every time on the way to the computer table,
next to a round obstacle; try the coffee table first.

### 2a+. Wheel-port handover, ARM off

Needs room-map on `feature/robot-app-integration` and the bridge running. Navigation drives the virtual robot; at
the table the application asks the bridge to free the wheel port and takes it back before the return. The mock
adjustment lasts 20 s, so `fuser /dev/ttyACM0` can be checked while the port is free (it should print nothing).

```bash
cd ~/determ/room-map-v1.0.0
./stop_bridge.sh; ./stop_roommap.sh
git checkout feature/robot-app-integration
./start_roommap.sh
./start_bridge.sh                                              # second terminal
cd ~/determ/robot_application
.venv/bin/robot-app --config config/vln_sim_handover.yaml doctor    # base handover must be [ok]
.venv/bin/robot-app --config config/vln_sim_handover.yaml -v run "Pick up all cups at the coffee table"
```

Expected stages: `NAVIGATE_TO_TABLE`, `RELEASE_BASE`, the table stages, `BACK_OFF` (simulated),
`ACQUIRE_BASE`, `RETURN_TO_START`. Return
to v1.1.0 the same way with `git checkout feature/vln-navigation-api`.

### 2b. Real table alignment, robot placed by hand

The bridge must **not** be running: it keeps the wheel port open and sends zero speed to the wheels many times a
second, even disarmed, which would cancel the alignment's movements. The application checks this and refuses to
start the alignment while any other program holds the wheel port.

```bash
~/determ/room-map-v1.0.0/stop_bridge.sh                        # if it was started
cd ~/determ/robot_application
.venv/bin/robot-app --config config/adjust_bench.yaml doctor
.venv/bin/robot-app --config config/adjust_bench.yaml --confirm-real-motion -v run "Pick up all cups at table B"
```

The base moves in short pulses. Keep a hand on the power cutoff.

### 2c. Physical navigation (supervised)

Only with room-map on `feature/robot-app-integration` (commits `409ad06`, `ec9b851`; not pushed), because v1.1.0
reports a dashboard STOP as an arrival. `config/physical_nav.yaml` drives the real base; adjustment and VLA are
mock and the clearing and travel checks are asked of the operator.

Before the first run, follow room-map's procedure:

1. `~/determ/room-map-v1.0.0/start_bridge.sh` in a second terminal, left open; the dashboard shows the robot
   connected.
2. Camera feed and external tracker running (both on the workstation; LIVE source
   `http://192.168.150.159:9000`). TRACKING enabled (External); the robot's position and heading match the real
   robot. Low speeds in ROBOT > TUNING (about 0.04 m/s, 14°/s).
3. One short goal from the dashboard's NAVIGATE first. The v1.1.0 guide records an unresolved turning and
   circling problem on the real base.
4. Area clear, a hand on the power cutoff, ARM on.

```bash
cd ~/determ/robot_application
.venv/bin/robot-app --config config/physical_nav.yaml doctor      # all [ok] only with ARM on
.venv/bin/robot-app --config config/physical_nav.yaml --confirm-real-motion -v run "Go to the coffee table"
```

The run is refused unless `/health` reports `physical`, `tracking_live` and `base_port_held`. Goals are sent
with `execution_mode: "physical"`, so a disarmed service refuses them without moving. With mock adjustment and
VLA the bridge keeps the wheel port; set `navigation.base_handover: true` in a copy of the file to also exercise
the handover on a "Pick up" run.

`config/physical_adjust.yaml` adds the real alignment between the physical legs, with `base_handover` on: at the
table room-map frees the wheel port, `align_to_table.py` aligns to the tag cube (it may rotate up to 360 degrees
to find it). After the travel check the base reverses 0.15 m straight back (`BACK_OFF`, `scripts/back_off.py`,
open loop at 0.05 m/s with a verified stop) so the tray clears the table, then room-map takes the port back for
the return leg. Put the cube on the table first.

Back at the start, room-map turns the robot to the heading it had when the task began. With room-map
`feature/robot-app-integration` from 2026-11-24 that final turn holds while the robot stays within
`face_hold_radius` (0.30 m), so it no longer cycles between driving and turning near the start. To skip the
turn and stop at the start spot facing however it arrives, set `navigation.return_match_heading: false`.

```bash
.venv/bin/robot-app --config config/physical_adjust.yaml doctor
.venv/bin/robot-app --config config/physical_adjust.yaml --confirm-real-motion -v run "Pick up all cups at the coffee table"
```

Only "pick up all <object>" is accepted; "the cup" parses as quantity one and is refused.

### Stopping

Press Ctrl-C in the application first. Then, if needed, STOP in the dashboard. Pressing STOP while the application
waits on a navigation leg would be read as an arrival.

To shut everything down, follow the guide's order: STOP and ARM off, then `stop_bridge.sh`, then `stop_roommap.sh`.
Stop the bridge before room-map. `start_teleop.sh` (keyboard driving) also opens the wheel port, so do not run it
together with the bridge or an alignment.

## Before a real run

- Navigation in `physical` mode has not been hardware-tested. Fault behaviour, stopping thresholds, tracking-age
  limits, the bridge watchdog and saved-start invalidation are open on the navigation side.
- The VLA needs a Hugging Face login for the gated tokenizer, a motor calibration, cameras, and a checkpoint
  fine-tuned on this robot.
- Where the cups end up is decided by the policy checkpoint alone. The application adds no placement step.

The lists, with the questions for the navigation developer, are in
[docs/INTEGRATION_STATUS.md](docs/INTEGRATION_STATUS.md).

## Documents

| Document | Content |
| --- | --- |
| [docs/USAGE.md](docs/USAGE.md) | Startup, configuration, failure handling, the supervised run, logs, tests |
| [docs/NAVIGATION_CONTRACT.md](docs/NAVIGATION_CONTRACT.md) | The mapping onto the VLN API and every rule the application enforces |
| [docs/INTEGRATION_STATUS.md](docs/INTEGRATION_STATUS.md) | What is real, simulated or unverified, blockers, questions, changes per repository, test results |

The original task brief this README replaced is in the first commit: `git show b9b4a9e:README.md`.
