# Running the robot application

The application takes a command such as "Pick up all cups at table B", parses it with Qwen3 through Ollama,
validates it, and runs the pipeline: navigate, adjust to the table, run the VLA, verify, return.

**The default configuration moves nothing.** Navigation, adjustment and the VLA are all mock. Only command
parsing is real. `config/vln_sim.yaml` connects navigation to the VLN navigation service in simulation mode,
where the service drives its virtual robot only. What is real, what is simulated and what is proposed is listed in
[INTEGRATION_STATUS.md](INTEGRATION_STATUS.md).

## Install

```bash
cd /home/hche984/determ/robot_application
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"
```

Ollama runs as an external service. The application never starts it.

```bash
systemctl is-active ollama || sudo systemctl start ollama
ollama pull qwen3:8b
```

## Start

```bash
.venv/bin/robot-app doctor                                   # configuration, Ollama, adapters
.venv/bin/robot-app run "Pick up all cups at table B"        # full pipeline (mock)
.venv/bin/robot-app run "Go to table A"                      # navigation only
.venv/bin/robot-app shell                                    # one command per line
.venv/bin/robot-app parse "Pick up a cup at table B"         # parse and validate, run nothing
.venv/bin/robot-app run --json '{"intent":"pick_up_all","table_id":"table_B","object":"cup"}'   # typed command, no LLM
```

Every start prints what is connected. Mock navigation is named in that banner, in the task report
(`[SIMULATED: ...]`) and in the task log (`"mock": true` on every navigation request). With the HTTP adapter the
banner shows the service URL and the expected execution mode, and `[REAL MOTION]` only for `physical`.

`run` exits 0 on success and 1 on failure. `--report-json` prints the report as JSON; `-v` logs every event.

## Commands the pipeline accepts

| Command | Example | What runs |
| --- | --- | --- |
| Navigate | "Go to table A" | Navigation to the table. No adjustment, no VLA, no return. |
| Pick up all | "Pick up all cups at table B" | The full pipeline below. |

Anything else is refused at validation and nothing moves: an unknown table, an unsupported object, "pick up
*a* cup", two tables in one command, or a table or object the language model named but the operator did not.

## The full pipeline

| # | Stage in the report | What must be confirmed before the next stage |
| --- | --- | --- |
| 1 | `PARSE_COMMAND`, `VALIDATE_COMMAND` | A typed command for a configured table and object |
| 2 | `START_TASK` | No other task running, motion not blocked |
| 2 | `CHECK_NAVIGATION` | Navigation ready, in the expected execution mode, and the table's region known |
| 3-4 | `NAVIGATE_TO_TABLE` | Goal accepted in the expected mode with the start reference echoed, then `SUCCEEDED` + `goal_reached` + `base_stopped` + `control_released` |
| 5 | `ADJUST_POSE` | Adjustment reached `BASE_READY` |
| 6 | `CONFIRM_MANIPULATION_READY` | Adjustment controller exited with its final base stop confirmed |
| 7 | `VLA_PICK` | Rollout ran to the end and the rollout process exited |
| 8 | `VERIFY_CLEARED` | All cups cleared: asked separately, the rollout finishing does not count |
| 9 | `PREPARE_FOR_TRAVEL` | Ready for travel |
| 10-11 | `RETURN_TO_START` | Same arrival conditions as stage 3-4, to the saved start reference |

A navigation-only command runs `START_TASK`, `CHECK_NAVIGATION` and `NAVIGATE_TO_TABLE`, and nothing else.
| 12 | report | Success only if every stage above was confirmed |

## Failure handling

- A rejection, failure, timeout or unknown result stops the pipeline at that stage. The report names the stage
  and the reason.
- If navigation may still be moving, the application sends a cancel request. That covers no acknowledgement, a
  timeout, stop or release not reported, an unexpected execution mode, a lost connection, and a goal submission
  that got no answer. It then waits for a final result with `base_stopped: true` and `control_released: true`.
  Sending the request and getting that confirmation are logged as separate events (`nav_cancel_requested`, then
  `nav_cancel_confirmed` or `nav_cancel_unconfirmed`). `CANCELLING` is not confirmation.
- A timeout or a lost connection is never taken to mean the robot stopped.
- If a stop cannot be confirmed (navigation, adjustment or VLA), the **motion block** is set. No task starts
  while it is set, and it survives a restart. After checking the robot: `robot-app clear-motion-block`.
- After a failure at the table the robot stays there. It drives back only if
  `recovery.return_after_manipulation_failure: true` **and** travel readiness is confirmed. The task is still
  reported as failed.
- One task at a time. A second task is refused, including from another process on the same machine.
- Ctrl-C during a task sends a cancel to navigation, or SIGTERM to the adjustment or rollout process, and waits
  for it. Child processes are never killed with SIGKILL, because that could leave motors at their last command.

## Configuration

`config/default.yaml` is used unless `--config` is given. Relative `log_dir` and `runtime_dir` are resolved
against the repository root.

| Section | What it sets |
| --- | --- |
| `ollama` | Server URL, model (`qwen3:8b`), timeout |
| `tables` | Known tables, the names operators use for them, per-table alignment arguments, `navigation_region` |
| `objects` | Supported objects, their aliases, and the instruction given to the VLA policy |
| `navigation` | `adapter: mock` or `http`, `expected_execution_mode`, timeouts, response freshness, mock scenarios, HTTP settings |
| `adjustment` | `adapter: mock` or `align_to_table`, and how to call the script |
| `vla` | `adapter: mock` or `lerobot_rollout`, checkpoint, robot arguments, rollout duration |
| `verification` | `operator` or `simulated` for the cups-cleared and travel-readiness checks |
| `recovery` | Whether to return after a failure at the table |
| `safety` | `allow_real_motion`, and the bench override `allow_real_stages_without_navigation_motion` |

### Mock navigation scenarios

Set `navigation.mock.outbound` and `navigation.mock.return` to one of:

| Value | Scenario |
| --- | --- |
| `success` | Accepted, progress, reached and stopped |
| `rejected` | Goal rejected |
| `failure` | Accepted, then navigation failure |
| `no_ack` | No acknowledgement |
| `execution_timeout` | Accepted, progress, never finishes |
| `stop_unconfirmed` | Goal reached but `base_stopped` not reported |

`navigation.mock.cancel` is `confirmed` (cancellation completed) or `unconfirmed` (no response to the cancel).
"Return navigation failure" is `return: failure`. `capture_fails: true` simulates a failed start-pose capture,
`inject_stale: true` adds stale responses that must be ignored, and `ready: false` makes `CHECK_NAVIGATION` fail.

### Navigation over HTTP (the VLN service)

`navigation.adapter: http` talks to the VLN navigation service (room-map `web/nav_api.py`). The mapping and every
rule are in [NAVIGATION_CONTRACT.md](NAVIGATION_CONTRACT.md).

#### The service is managed separately

The application never starts, stops or restarts the navigation service, and never changes ARM. On the DGX the
service is started and stopped by hand:

```bash
cd ~/determ/room-map-v1.0.0
./start_roommap.sh      # dashboard and navigation API on port 8000, environment shenzhen_1023
./stop_roommap.sh
```

It keeps running after the terminal closes. `start_roommap.sh` stops a running server before it starts a new one,
and a restart discards every operation and saved start reference, so do not run it while a task is active: the
task then fails (`CONNECTION_LOST`) and its start reference is not reused.

| Where the application runs | `navigation.http.base_url` |
| --- | --- |
| On the DGX itself | `http://localhost:8000/api/v1` |
| Elsewhere on the LAN | `http://192.168.150.220:8000/api/v1` |
| In a container | A reachable DGX address. `localhost` there is the container itself |

The navigation developer's manual test console is `http://192.168.150.220:8000/static/navtest.html`. It sends
real goals, so use it only under the same supervision as a run.

Regions are read from `GET /regions` at the start of every task, never assumed. `home` is an ordinary named
region. It is not the task's starting pose: the return leg always goes to the start reference captured for that
task.

`ready: true` from the service does not mean physical: simulation is ready too. The application compares the
reported mode with `navigation.expected_execution_mode`.

#### Settings

| Key | Default | Meaning |
| --- | --- | --- |
| `navigation.expected_execution_mode` | `simulation` | `simulation` or `physical`. `physical` counts as real robot motion |
| `navigation.execution_timeout_s` | `300` | Deadline for one leg, from acceptance to final result |
| `navigation.http.base_url` | `http://localhost:8000/api/v1` | Already includes `/api/v1` |
| `navigation.http.poll_interval_s` | `0.5` | Time between polls of the running operation |
| `navigation.http.request_timeout_s` | `5` | Timeout of one HTTP request |
| `navigation.http.submit_retries` | `2` | Repeats of an unanswered POST, same operation id and identical body |
| `navigation.http.connection_loss_timeout_s` | `10` | Failed polls for this long end the leg as `CONNECTION_LOST` |
| `navigation.http.request_mode` | `expected` | `expected` sends the expected mode, so the service refuses a goal in the wrong mode. `auto` sends `"auto"` |
| `navigation.base_handover` | `false` | Release the wheel port at the table (`POST /base/release`) and take it back before returning (`POST /base/acquire`). Needs room-map `feature/robot-app-integration` |
| `tables.<id>.navigation_region` | none | Region id from `GET /regions`. Required for every table with the `http` adapter |

Configuration load refuses:

- `physical` with the mock adapter.
- A real adjustment or a real VLA stage with `simulation` navigation. The one exception is the bench override,
  which is valid with the mock adapter only.
- `physical` without an explicit `adjustment.adapter` and `vla.adapter`.
- The `http` adapter with a table that has no `navigation_region`.
- `physical` with a real adjustment or VLA stage and `navigation.base_handover: false`.

### Supervised simulation integration run

This run sends real goals to the deployed VLN service in simulation mode. The service moves its virtual robot.
Adjustment, the VLA and both checks stay mock. Nothing in the application can move the real base in this
configuration, provided the robot is disarmed.

1. In the room-map UI, confirm that the robot is **disarmed**. Keep it disarmed for the whole run. Disarmed makes
   the service's effective mode `simulation`.
2. Confirm with the navigation developer that `table_A` is `coffee_table` and `table_B` is `computer_table`. If
   not, change `tables.<id>.navigation_region` in `config/vln_sim.yaml`.
3. Run the read-only check. It sends `GET /health` and `GET /regions` and nothing else.

   ```bash
   .venv/bin/robot-app --config config/vln_sim.yaml doctor
   ```

   Every line under `Navigation` must show `[ok]`: `ready: true`, `effective execution mode: simulation (expected
   simulation)`, and `found` for both tables.
4. Send one navigation-only goal and watch the virtual robot in the room-map UI.

   ```bash
   .venv/bin/robot-app --config config/vln_sim.yaml -v run "Go to table B"
   ```

5. Run the full command. Navigation captures the start pose, drives the virtual robot to the table, waits through
   the mock stages, then drives it back to the captured pose.

   ```bash
   .venv/bin/robot-app --config config/vln_sim.yaml -v run "Pick up all cups at table B"
   ```

What to watch:

- The banner says `expected execution mode simulation (virtual robot only, no real base motion)`.
- `-v` prints every `nav_response` with its `phase`, `status` and `message`, and the final result with
  `goal_reached`, `base_stopped` and `control_released`.
- The report marks every navigation stage `(simulated)`. A success here is not a real-robot success.
- `logs/tasks/<task_id>.jsonl` has every request and response.

To stop:

- Press Ctrl-C once in the application. During a navigation leg it sends a cancel and waits up to
  `cancel_timeout_s` for confirmation.
- Stop the application before you press **STOP** in the room-map UI. Read from `nav_api.py` and
  `simulator_core.py`, not observed: STOP clears the goal, and `nav_api.py` reports a cleared goal with a stopped
  base as `SUCCEEDED` with `goal_reached: true`. A running application would take that as arrival and go on to the
  next stage.
- If the motion block is set afterwards, check the robot and the room-map UI, then run
  `.venv/bin/robot-app --config config/vln_sim.yaml clear-motion-block`.

If the robot is armed, `CHECK_NAVIGATION` fails because the service reports `physical`. If it is armed after that
check, the service refuses the goal without moving (`MODE_MISMATCH`), because the goal asks for `simulation`.

### Running on the real robot

`config/robot.example.yaml` selects the real adjustment and the real VLA with mock navigation. **It has never
been run on the robot**, and with mock navigation the robot does not drive to the table: place it there by hand.
For that reason it sets the bench override `safety.allow_real_stages_without_navigation_motion: true`; without
it the configuration is refused.

Real motion needs both `safety.allow_real_motion: true` in the file and `--confirm-real-motion` on the command
line. Without both, the application refuses to start. Real stages also require `operator` verification, and the
real VLA requires the real adjustment.

```bash
cp config/robot.example.yaml config/robot.yaml      # then fill in every value marked CHECK
.venv/bin/robot-app --config config/robot.yaml doctor
.venv/bin/robot-app --config config/robot.yaml --confirm-real-motion run "Pick up all cups at table B"
```

The example uses the robot type `xlerobot_nohead` (no head motors, base held still during the rollout). It lives
in `plugins/lerobot_robot_xlerobot_nohead` and is installed into the XLeRobot environment with:

```bash
uv pip install --python /home/hche984/determ/XLeRobot/.venv/bin/python --no-deps -e plugins/lerobot_robot_xlerobot_nohead
```

Before a real run works, `doctor` must show no problems for the VLA. Today it reports a gated tokenizer that
needs a Hugging Face login; see [INTEGRATION_STATUS.md](INTEGRATION_STATUS.md#what-is-missing-before-a-real-run).

To measure the alignment without moving the base, set `adjustment.align_to_table.dry_run: true` and keep the
VLA mock. The camera must be connected. The stage is then reported as simulated. A dry-run that cannot see the tag
fails the stage: it measured nothing.

`config/adjust_bench.yaml` tests the real alignment alone: mock navigation (place the robot in front of table B by
hand), real `align_to_table.py` with the options confirmed on the robot on 2026-11-19, mock VLA, operator checks.

```bash
.venv/bin/robot-app --config config/adjust_bench.yaml doctor
.venv/bin/robot-app --config config/adjust_bench.yaml --confirm-real-motion -v run "Pick up all cups at table B"
```

The base moves in short pulses and may rotate to search for the tag. Keep a hand on the power cutoff; Ctrl-C stops
the script, which stops the base. With `--retries`, only the last attempt's result counts.

## Logs

| Path | Content |
| --- | --- |
| `logs/tasks/<task_id>.jsonl` | Every event of one task: requests, responses, ignored responses, stages, result |
| `logs/subprocess/<task_id>_adjustment.log`, `..._vla.log` | Output of the alignment script and the rollout |
| `runtime/motion_block.json` | The motion block, when set |
| `runtime/task.lock` | The one-task-at-a-time lock |

## Tests

```bash
.venv/bin/python -m pytest              # 121 tests, about 45 s, no hardware
.venv/bin/python -m pytest -m "not ollama"   # skip the one test that calls the real Ollama server
```

Full-pipeline tests use the mock adjustment and VLA. Navigation runs either on the mock, on a fake VLN service
(`tests/fake_vln.py`, a local HTTP server on 127.0.0.1), or on the real room-map `web/nav_api.py` with a stand-in
simulator (`tests/test_real_nav_api.py`, skipped if room-map or its `.venv` is missing). No test contacts the
deployed navigation service. The subprocess adapters are tested against fake scripts that reproduce the real
scripts' exit codes and output lines.
