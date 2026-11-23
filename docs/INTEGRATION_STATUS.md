# Integration status

What is actually integrated, what is simulated, and what is only proposed. Written 2026-11-16, updated 2026-11-17
and 2026-11-19.

**Nothing in this repository has been run on the robot.** No serial ports or cameras were attached to the
machine during development (`/dev/ttyACM*` did not exist).

## Summary

| Part | Status | Detail |
| --- | --- | --- |
| Command parsing (Ollama + `qwen3:8b`) | **Actual** | Runs against the local Ollama server. Checked with real model calls |
| Validation, orchestrator, task log, interlocks | **Actual** | Application code, covered by the tests |
| Adjustment adapter | **Actual, measured on the robot** | Wraps `align_to_table.py` unchanged. On 2026-11-19 the script reached `BASE_READY` on the robot when run by hand, and a dry-run through the adapter with the same options measured the table (distance +0.8 cm, lateral -1.2 cm, heading +0.7 deg, all within tolerance). A real-motion run through the application has not been done yet |
| VLA adapter | **Actual, started without a robot** | Wraps `lerobot-rollout`. The real command was started with the adapter's arguments: they were accepted and the model loaded, then it stopped at a gated tokenizer download, before connecting to any robot |
| pi0.5 model | **Downloaded, loads on the GPU** | `lerobot/pi05_base`, the generic base model. Not trained for XLeRobot or for cups |
| Head-less robot type `xlerobot_nohead` | **Actual, not run on hardware** | `plugins/lerobot_robot_xlerobot_nohead`, tested against fake motor buses only |
| Navigation, mock adapter | **Simulated** | Still the default. Labelled as mock everywhere |
| Navigation, HTTP adapter (VLN service, simulation mode) | **Actual, software-tested** | `navigation.adapter: http`, `config/vln_sim.yaml`. Tested against a fake service and against the real room-map `web/nav_api.py` code with a stand-in simulator. Against the deployed service only `GET /health` and `GET /regions` were sent (`doctor`, 2026-11-19). No goal has been sent to it |
| Navigation, physical mode | **Not verified** | Configurable (`expected_execution_mode: physical`, behind the real-motion gate). Never run. See [the blockers](#physical-integration-blockers-navigation-side) |
| Navigation contract, start reference, handover predicate | **Implemented mapping** | Mapped onto the VLN API. See [NAVIGATION_CONTRACT.md](NAVIGATION_CONTRACT.md). The physical meaning of `control_released` is an open question |
| Cups-cleared check | **Operator confirmation** | No repository can measure it. `simulated` mode exists for mock runs only |
| Travel-readiness check | **Operator confirmation** | No repository can stow the arms or tell whether they are stowed |

## Adjustment: the interface found

Repository: `/home/hche984/determ/XLeRobot/software/examples/table_alignment` (library in
`software/src/table_alignment`, importable as `xlerobot_table_alignment`).

The interface is a command-line script, `align_to_table.py`, run from that folder with the XLeRobot Python
environment. It reads calibration and the taught target from `outputs/table_alignment/` relative to the working
directory, which is why the adapter runs it as a subprocess in that folder instead of importing it.

| What the script does | How the adapter uses it |
| --- | --- |
| Asks "Press Enter to start" | Always passes `--yes`. The application's own real-motion gate replaces the prompt |
| `--dry-run`: measures, prints the first pulse, no motion | `adjustment.align_to_table.dry_run: true`. Reported as simulated, never as aligned |
| Exit 0 | Ready only if the trial log's `summary` event also says `BASE_READY` |
| Exit 1 | Not ready. Fault, refusal to start, or interrupted; the script confirmed its final stop or never opened the wheel bus |
| Exit 2 | Final base stop not confirmed → motion block |
| Python traceback, other exit code, or no exit | Stop unknown → motion block |
| Handles SIGTERM by stopping the base | Sent on timeout and on Ctrl-C. Never SIGKILL |
| Prints `Log: <path>` | The adapter reads the `summary` event from that JSONL file |

Tag options differ per table, so they are configured per table (`tables.<id>.adjustment_args`) and must match what
was used for `teach`.

Open points, from the adjustment repository's own notes:

- It has not run on an XLeRobot. Wheel signs, minimum pulse speeds and the head tolerance are unchecked.
- The head is fixed on this robot, so the adapter passes `--no-head` (in `adjustment.align_to_table.args`). The
  script then skips the head pose hold and checks, and no `head_pose.py capture` is needed. The camera calibration
  and the taught target are valid only while the camera stays where it was when they were made.
- There is one taught target file. Several tables need one target each, passed with `--target` in
  `adjustment_args`.
- The script does not move the arms: they must already be stowed.

## VLA: the interface found

"VLA repository" in the original task brief is an instruction to download a pi0.5 model. The runtime that can execute
it is lerobot 0.7.0, installed in `/home/hche984/determ/XLeRobot/.venv`, whose command for running a policy on a
robot is `lerobot-rollout`. The adapter runs:

```
lerobot-rollout --policy.path=<checkpoint> --robot.type=xlerobot_nohead <robot args> \
    --strategy.type=base --inference.type=rtc --play_sounds=false \
    --task="<instruction>" --duration=<seconds> --return_to_initial_position=true
```

| What the command does | How the adapter uses it |
| --- | --- |
| Runs the policy for `--duration` seconds, then stops. It has no notion of the task being done | Exit 0 with "Duration limit reached" = **rollout completed**. Nothing more |
| Exit 1, "Rollout ended by a terminal fault", after teardown | Rollout failed, robot released |
| Anything else | Teardown unconfirmed → motion block |
| Teardown: arms back to the joint positions they had at start, base stopped, torque off (XLeRobot default) | Left as is |

The flag names were taken from the lerobot 0.7.0 source (`RolloutConfig`) and then checked by starting the real
command with no robot attached (2026-11-17): every argument was accepted and `pi05_base` loaded on the GPU in about
2.5 minutes. It stopped while building the preprocessor (item 1 below), before it tried to connect to a robot.

### The robot type: `xlerobot_nohead`

This robot has no head motors. The stock `xlerobot` type defines two (IDs 7 and 8 on the left-arm bus), and lerobot
refuses to connect when a defined motor does not answer. Its `connect()` also asks a question on the keyboard,
which a rollout started by the application cannot answer.

`plugins/lerobot_robot_xlerobot_nohead` (in this repository, installed into the XLeRobot environment) adds the
robot type `xlerobot_nohead`, a subclass of the stock class that changes only this:

| Change | Detail |
| --- | --- |
| No head motors | Not on the bus, not in the state, not in the action: 12 arm joints and 3 base velocities |
| `connect()` never asks | With a calibration file it writes it to the motors. Without one it fails before opening a port |
| `lock_base` (default true) | Base velocities in a policy action are sent as zero, so the rollout cannot drive the base off the aligned pose. `--robot.lock_base=false` lets the policy drive |

The stock `xlerobot` type and the XLeRobot repository are unchanged. Calibrate once with
`lerobot-calibrate --robot.type=xlerobot_nohead --robot.port1=... --robot.port2=...` (interactive, arms only).

### The model

`lerobot/pi05_base`, revision `22c30e5b`, 14.5 GB, in `models/pi05_base/` (ignored by git).

It is the generic base checkpoint. Its configuration expects three cameras named `base_0_rgb`,
`left_wrist_0_rgb` and `right_wrist_0_rgb` and a 32-value state and action. It has never seen an XLeRobot. **It
will not pick up cups.** A checkpoint fine-tuned on XLeRobot cup-picking data is needed; set
`vla.lerobot_rollout.policy_path` to it. None was found on this machine.

### What is missing before a real run

`robot-app doctor` reports these:

1. **A Hugging Face login with access to `google/paligemma-3b-pt-224`.** The pi0.5 preprocessor downloads that
   tokenizer at start, and the model is gated. Accept its terms on huggingface.co, run `hf auth login` in the
   XLeRobot environment, and start the rollout once online. Today the rollout ends there with a 401.
2. A motor calibration file for `xlerobot_nohead` (`lerobot-calibrate`, above).
3. Cameras. The XLeRobot camera configuration is empty (every camera is commented out in `config_xlerobot.py`).
   Cameras must be passed in `robot_args`, with names matching the checkpoint.
4. A checkpoint fine-tuned on this robot: cup-picking data recorded with the same 15-value state and action
   (no head) and the same cameras.

Done on 2026-11-17, in the XLeRobot environment (`/home/hche984/determ/XLeRobot/.venv`):

- `lerobot[dataset,pi,feetech]==0.7.0` and `pyzmq` installed. 30 packages were added (`datasets`, `transformers`,
  `pandas`, `scipy`, `pyarrow`, `torchcodec` and their dependencies); no existing package changed version. torch,
  CUDA and the alignment library still import.
- `lerobot_robot_xlerobot` (from the XLeRobot repository) and `lerobot_robot_xlerobot_nohead` (from this one)
  installed as editable packages. The stock plugin imports with lerobot 0.7.0; it has not driven a robot with it.

### Risks in the handover from adjustment to VLA

- **The policy could drive the base.** The action includes `x.vel`, `y.vel` and `theta.vel`. `xlerobot_nohead`
  sends them as zero unless `--robot.lock_base=false` is given, so the base stays at the aligned pose.
- **Serial ports are shared.** The alignment script and the rollout open the same two buses. The application
  runs them one after the other and starts the second only after the first process has exited.

## Navigation: the VLN service

Repository: `/home/hche984/determ/room-map-v1.0.0`, branch `feature/vln-navigation-api`. The interface is an HTTP
API on the room-map server, under `/api/v1`, written in `web/nav_api.py` and described in `docs/NAVIGATION_API.md`.
The adapter is `src/robot_app/navigation/real.py`. The mapping is in [NAVIGATION_CONTRACT.md](NAVIGATION_CONTRACT.md).

What was run, and against what:

| Check | Against | Result |
| --- | --- | --- |
| 36 tests in `tests/test_vln_http.py` | `tests/fake_vln.py`, a scripted HTTP server on 127.0.0.1 with the `nav_api.py` response shapes and rules | Pass |
| 3 tests in `tests/test_real_nav_api.py` | The real `nav_api.py`, run with room-map's `.venv` on 127.0.0.1 and an ephemeral port, with a stand-in simulator object | Pass. Full simulation pipeline with capture and return, explicit and `auto` request modes, and a `physical` request refused without a motion call |
| `robot-app --config config/vln_sim.yaml doctor` | The deployed service at `http://localhost:8000/api/v1` | `ready: true`, mode `simulation`, regions `home`, `coffee_table`, `computer_table`. Read-only: `GET /health` and `GET /regions` only |

Not done: any goal or cancel against the deployed service, any run in `physical` mode, any run with the real
robot armed. The stand-in simulator in the contract test arrives after four status reads. It does not plan, drive
or measure anything, so the test proves the HTTP contract, not navigation behaviour.

The table-to-region mapping in `config/vln_sim.yaml` (`table_A` to `coffee_table`, `table_B` to
`computer_table`) is an assumption. Confirm it with the navigation developer.

## Changes proposed to room-map (branch `feature/robot-app-integration`)

Made on 2026-11-23 in `~/determ/room-map-v1.0.0`, committed as `409ad06` on the local branch `feature/robot-app-integration` off `fda643e` (v1.1.0). Not pushed, not deployed: the folder is back on `feature/vln-navigation-api`, so a restart still loads v1.1.0. For the navigation developer to review.

| Change | Files | Fixes |
| --- | --- | --- |
| The simulator records why a goal ended (`nav_end_reason`) and counts goals (`nav_generation`); the API maps the reason to the final status. Only a real arrival is `SUCCEEDED`; STOP is `CANCELLED`/`STOPPED_BY_OPERATOR`, stall give-up `FAILED`/`STALLED`, tracking or map change `FAILED`/`INTERRUPTED`, a dashboard goal that replaces the API goal `FAILED`/`PREEMPTED`, anything unlabelled `FAILED`/`UNKNOWN_END` | `web/simulator_core.py`, `web/nav_api.py` | STOP read as an arrival (question 8) |
| `POST /api/v1/base/release` and `/base/acquire`: the bridge zeroes the wheels and closes the serial port, or reopens it, and confirms. Physical goals are refused while released. Bridge option `--start-released` | `web/nav_api.py`, `web/server.py`, `robot_base/base_bridge.py` | The wheel-port conflict between the bridge and the alignment (question 3) |
| `/health` reports `tracking_live`, `bridge_connected`, `base_port_held`. Physical `ready` also needs the bridge to hold the port | `web/nav_api.py`, `web/server.py` | `ready` true with no bridge |
| API reference updated | `docs/NAVIGATION_API.md` | |
| 23 tests, standard library only (room-map has no pytest): the real `SimulatorCore` headless, the API, and the bridge loop over a local WebSocket with the serial driver replaced | `tests/test_robot_app_integration.py` | |

The application side uses them when `navigation.base_handover: true`: stages `RELEASE_BASE` after the outbound
leg and `ACQUIRE_BASE` before the return, and a physical `CHECK_NAVIGATION` that needs `tracking_live` and
`base_port_held` to be true. A physical run with a real adjustment or VLA is refused at load time without
`base_handover`. With `base_handover` on, `CHECK_NAVIGATION` also needs `base_port_held: true` in simulation mode,
so a v1.1.0 service is refused before any goal. `config/vln_sim_handover.yaml` tests the handover with ARM off.

Checked by hand on the robot computer on 2026-11-23, branch deployed, ARM off: `/health` reported the bridge
holding the port; `POST /base/release` answered `ok` and `fuser /dev/ttyACM0` showed no holder; `POST
/base/acquire` answered `ok` and the port was held again. On v1.1.0 both routes answer 404.

Deploying needs both processes restarted together. A new server with an old bridge never gets a port status, so
`base_port_held` stays unknown and physical navigation is never ready. An old server with a new bridge ignores
the status messages.

## Physical-integration blockers (navigation side)

The adapter does not solve any of these. Each needs an answer or a change on the navigation side before
`expected_execution_mode: physical` is used.

- **Fault behaviour in physical mode.** Which error codes appear when tracking drops, the bridge disconnects, or
  the robot stalls, and whether every fault ends in `FAILED` with a measured stop. Only `NO_PATH` is defined today.
- **Stopping thresholds.** `base_stopped` comes from `api_nav_status()`: in physical mode, the last commanded
  velocity is below 1e-4. There is no dwell time and no measured wheel or pose velocity.
- **Arrival is not measured.** (Addressed on `feature/robot-app-integration`, not deployed.) `nav_api.py` reports `SUCCEEDED` with `goal_reached: true` whenever the goal is
  cleared and the base is stopped. The UI **STOP** (`estop`), a tracking toggle and the stall give-up also clear
  the goal, so each would read as an arrival, and the application would start adjustment. Read from the code, not
  observed.
- **Tracking age.** Readiness needs tracking to be "healthy", but no limit on pose age is visible to the
  application, and none is reported per operation.
- **Bridge watchdog.** (`bridge_connected` added on `feature/robot-app-integration`, not deployed.) `robot_base/base_bridge.py` stops the wheels after `idle_stop` seconds without a message and
  reconnects after sustained silence. The service cannot see whether a bridge is connected, so `ready` can be true
  with no bridge.
- **Saved-start invalidation.** Start references live in server memory and survive a map reload or a relocalisation
  without any signal. `/health` carries no server, session or map identity, so the application cannot detect
  either. A restart is detected only through 404 or `INVALID_START_REFERENCE`.

## Physical navigation on this DGX, checked against the VLN v1.0.0 User Guide

The guide (16 November 2026) describes the dashboard, not the `/api/v1` navigation API, which came later on
`feature/vln-navigation-api`. Its physical setup needs three things this deployment does not have yet (checked
2026-11-19):

| Guide requirement | State on the DGX |
| --- | --- |
| `base_bridge.py` from the robot's `xlerobot-base-control` installation, connected to `ws://<VLN host>:8000/robot` | Not running, not installed (`~/xlerobot-base-control` does not exist). The guide runs it on the robot host; the wheels are now on the DGX's USB port, so it would have to run here with `--port /dev/serial/by-id/usb-1a86_...` |
| External tracker `track_flowbit_live` sending poses to UDP 9999, TRACKING enabled with "External (WebSocket)" and A* replan | Tracking disabled, no pose stream |
| Live feed from `forward_feed_server` on port 9000 (optional for navigation) | Not reachable at `192.168.150.159:9000` (connection refused) |

Two points in the guide affect the application directly:

- **One program per serial port.** The guide says to run only one base-control program against the serial port
  at a time. The bridge holds the wheel port for as long as it runs, and the alignment script needs the same
  port. A physical pipeline therefore needs the bridge to release the port after the outbound leg and take it
  back before the return. Nothing in v1.1.0 does this (`feature/robot-app-integration` adds it), and `control_released: true` from the API does not mean the
  port is free. The application now refuses to start a real alignment while any other program has
  the wheel port open (checked through `/proc`), so with the bridge running the stage fails before anything moves.
- **The guide's stop procedure ends a leg as an arrival.** It says to click STOP, which clears the goal and
  disarms. The API then reports the operation as `SUCCEEDED` with `goal_reached: true`, in the mode it was
  submitted in. If the application is running a leg at that moment, it would start the adjustment. Until the
  navigation side reports a STOP as `CANCELLED`, stop the application with Ctrl-C first, then press STOP.

The stall seen in the simulation runs matches the guide's troubleshooting entry for a blocked route: on the way
to `computer_table` the virtual robot cuts into the planner's keep-out margin around a round obstacle at about
(0.35, 0.62) and keeps replanning without moving out. It happened in both runs, the second after a service restart.

## Questions for the navigation developer

1. Are explicit `simulation` and `physical` request modes guaranteed to stay supported? The application sends the
   mode it expects, not `"auto"`, so that a goal in the wrong mode is refused without moving.
2. Is an operation's mode locked when ARM is toggled mid-run? `nav_api.py` stores the mode at submit time. What
   happens to a `simulation` operation when the robot is armed, and to a `physical` one when it is disarmed?
3. What does `control_released: true` mean physically? `base_bridge.py` keeps the wheel serial port open and keeps
   streaming zero velocities while it is connected. The table-alignment script needs that same port. Until the
   bridge lets go of the port, adjustment cannot run after a physical leg.
4. Cancel sets `base_stopped: true` and `control_released: true` right after `api_stop()`, without a measured stop.
   Can the cancel result wait until the base is measured stopped?
5. Can `/health` report a server or map identity? Start references are in memory only and are lost on a restart.
6. If an outbound leg must be tried again in the same task with a new operation id, the same
   `capture_start_reference` is refused with `START_REFERENCE_EXISTS`. Should a capture be replaceable while the
   reference's first operation never moved, or should the application use a new reference name per attempt?
7. Is a region's `front_point`, facing the region, the pose the table alignment expects to start from? The
   alignment needs the AprilTag in the camera's view and within its range.
8. Can `goal_reached` be measured against the target pose, so that a cleared goal (UI **STOP**, tracking toggle,
   stall give-up) is not reported as `SUCCEEDED`?
9. Which region is which table? `config/vln_sim.yaml` assumes `table_A` is `coffee_table` and `table_B` is
   `computer_table`.

## Missing capabilities

| Capability | Why it matters | What is done instead |
| --- | --- | --- |
| A signal that all cups are cleared | A finished rollout proves nothing | The operator is asked. Yes continues; no or no answer fails the task at `VERIFY_CLEARED` |
| Stowing the arms, and knowing they are stowed | Driving with an arm over the table is unsafe | The operator is asked before the return. No or no answer fails at `PREPARE_FOR_TRAVEL` and the robot stays |
| Navigation | Steps 3, 4, 10 and 11 | HTTP adapter for the VLN service, software-tested in simulation mode. The mock is still the default |
| Start-pose capture and return | Step 2 and 10 | The service captures on `capture_start_reference` and returns on `SAVED_START`. Software-tested only |
| Physical navigation | Driving the real base | Not verified. See the blockers above |
| A cup-picking policy | Step 7 | Not available. The adapter takes any lerobot checkpoint |

With no terminal attached, an operator question is recorded as unknown, which fails the stage.

## Where the cups end up

The application adds no placement step. It gives the policy one instruction, `objects.cup.vla_task` (default
"pick up all the cups on the table"), and does nothing with the cups afterwards.

So the cups end up **wherever the policy checkpoint puts them**, and that is not defined today:

- `pi05_base` has no cup behaviour for this robot.
- The only cup task in the repositories is a data-collection script
  (`software/examples/8_vr_teleop_with_dataset_recording.py`, task "Grab the cup", right arm only). It defines no
  place to put the cup.
- At the end of a rollout, lerobot moves every joint, grippers included, back to where it was when the rollout
  started, then turns torque off. A cup still in a gripper at that moment is released wherever the arm is. This
  is read from the code, not observed.

`--return_to_initial_position=true` is lerobot's default and is passed explicitly so that behaviour stays as it
is. When a fine-tuned checkpoint exists, its training data decides the placement; record it here.

## Changes per repository

| Repository | Changes |
| --- | --- |
| `robot_application` (this one) | Everything. `README.md` was the task brief and was rewritten on 2026-11-19 to describe the project; the brief is in the first commit (`git show b9b4a9e:README.md`): `src/robot_app/`, `plugins/`, `tests/`, `config/`, `docs/`, `pyproject.toml`, `.gitignore`, a `.venv`, and `models/pi05_base/` |
| `XLeRobot` (adjustment, lerobot runtime) | **No files edited.** Packages were installed into its `.venv` (listed under "What is missing before a real run"). It had uncommitted changes before this work started; they were left alone |
| VLA | Model downloaded into `models/pi05_base/`. No code |
| Ollama (external service) | `qwen3:8b` pulled |
| `room-map-v1.0.0` | On request (2026-11-23), commit `409ad06` on local branch `feature/robot-app-integration` (the folder is back on `feature/vln-navigation-api`): `web/nav_api.py`, `web/server.py`, `web/simulator_core.py`, `robot_base/base_bridge.py`, `docs/NAVIGATION_API.md`, new `tests/test_robot_app_integration.py`. See "Changes proposed to room-map". The deployment's own uncommitted changes (`environments/shenzhen_1023/simulator_config.json`, the launchers) were left alone. `tests/test_real_nav_api.py` takes `web/` from that branch with `git archive` into a temporary directory and runs it in a subprocess; nothing is written to room-map |
| Deployed VLN service | `GET /health` and `GET /regions` only. No goal, no cancel, no ARM change |

## Test results

`.venv/bin/python -m pytest`: **119 passed** in about 45 s (Python 3.12, 2026-11-23). One runs the 10 tests of the
head-less robot plugin inside the XLeRobot environment. One calls the real Ollama server and is skipped if it is
not available. Four run the real room-map `web/nav_api.py` and are skipped if room-map or its `.venv` is missing.

| Required test | Where |
| --- | --- |
| Full pipeline order | `test_full_pipeline_runs_every_stage_in_order` |
| Start-reference capture and reuse | `test_start_reference_is_captured_outbound_and_reused_for_return`, `..._unique_per_task`, `test_failed_start_pose_capture_...`, `test_return_is_refused_when_the_navigation_session_changed` |
| Navigation rejection | `test_navigation_rejection_blocks_everything_after_it` |
| Feedback routing by operation ID | `test_stale_and_foreign_responses_are_ignored`, `test_result_of_a_previous_operation_cannot_complete_the_current_one`, `test_feedback_is_recorded_against_its_operation` |
| Failure and timeout block downstream | `test_navigation_failure_...`, `test_execution_timeout_...`, `test_no_acknowledgement_...`, `test_adjustment_fault_blocks_the_vla`, `test_vla_fault_...` |
| Arrival without stop confirmation | `test_arrival_without_stop_confirmation_does_not_start_adjustment`, `test_return_without_stop_confirmation_is_not_reported_as_complete` |
| Cancellation | `test_cancel_request_and_cancel_confirmation_are_separate_events`, `test_timeout_is_not_taken_as_stopped_when_cancel_is_unconfirmed` |
| Cup-clearing verification | `test_rollout_completion_is_not_cup_clearing`, `test_unknown_cup_clearing_is_not_success` |
| Travel readiness before return | `test_travel_readiness_is_required_before_return`, `test_configured_recovery_returns_only_with_travel_readiness` |
| Return failure | `test_return_navigation_failure_is_reported_as_the_failed_stage` |
| Navigation-only commands | `test_navigation_only_command_only_navigates` (mock and HTTP), `test_navigation_only_failure_is_reported` |
| HTTP adapter, every fault in the brief | `tests/test_vln_http.py`: success, rejection, `BUSY`, `ID_CONFLICT`, retried and unanswered submissions, start-reference echo, foreign ids, mode mismatch and change, missing `base_stopped` or `control_released`, `NO_PATH`, connection loss, 404 after accept, restart between legs, `CANCELLING`, return failure, malformed bodies, `CHECK_NAVIGATION` refusals, configuration checks, banner, `doctor` |
| Real `nav_api.py` | `tests/test_real_nav_api.py` |

Also covered: concurrent tasks, the motion block surviving a restart, the contract examples from the original task brief,
command validation, the real-motion gate, and both subprocess adapters against fake scripts.

Checked by hand, beyond the tests:

- Nine commands parsed by the real `qwen3:8b`, including "please head over to table b", "clear every mug from
  table A", and refusals for "a cup", "table Z", "plates", no table, and a non-task. All gave the expected result.
- The mock pipeline from the command line, success and timeout with unconfirmed cancel, including the motion
  block refusing the next task.
- The real `align_to_table.py` in dry-run, through the adapter without `--no-head` (stopped at "No saved head
  pose") and directly with `--no-head` (stopped at the missing camera, "No device connected").

- The real `lerobot-rollout` with `--robot.type=xlerobot_nohead` and no robot attached, as described above.

- `robot-app --config config/vln_sim.yaml doctor` against the deployed VLN service, read-only, 2026-11-19 (see
  [Navigation: the VLN service](#navigation-the-vln-service)).

Not tested: anything on hardware, a rollout past the tokenizer download, connecting to motors or cameras, a goal
sent to the deployed navigation service, and physical navigation.
