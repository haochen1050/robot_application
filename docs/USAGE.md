# Running the robot application

The application takes a command such as "Pick up all cups at table B", parses it with Qwen3 through Ollama,
validates it, and runs the pipeline: navigate, adjust to the table, run the VLA, verify, return.

**The default configuration moves nothing.** Navigation, adjustment and the VLA are all mock. Only command
parsing is real. What is real, what is simulated and what is only proposed is listed in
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
(`[SIMULATED: ...]`) and in the task log (`"mock": true` on every navigation request).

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
| 3-4 | `NAVIGATE_TO_TABLE` | Goal accepted (start pose captured), then `SUCCEEDED` + `goal_reached` + `base_stopped` |
| 5 | `ADJUST_POSE` | Adjustment reached `BASE_READY` |
| 6 | `CONFIRM_MANIPULATION_READY` | Adjustment controller exited with its final base stop confirmed |
| 7 | `VLA_PICK` | Rollout ran to the end and the rollout process exited |
| 8 | `VERIFY_CLEARED` | All cups cleared: asked separately, the rollout finishing does not count |
| 9 | `PREPARE_FOR_TRAVEL` | Ready for travel |
| 10-11 | `RETURN_TO_START` | Same arrival conditions as stage 3-4, to the saved start reference |
| 12 | report | Success only if every stage above was confirmed |

## Failure handling

- A rejection, failure, timeout or unknown result stops the pipeline at that stage. The report names the stage
  and the reason.
- If navigation may still be moving (no acknowledgement, timeout, stop not reported), the application sends a
  cancel request and waits for a final result with `base_stopped: true`. Sending the request and getting that
  confirmation are logged as separate events (`nav_cancel_requested`, `nav_cancel_confirmed` /
  `nav_cancel_unconfirmed`).
- A timeout is never taken to mean the robot stopped.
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
| `tables` | Known tables, the names operators use for them, per-table alignment arguments |
| `objects` | Supported objects, their aliases, and the instruction given to the VLA policy |
| `navigation` | `adapter: mock` or `real`, timeouts, response freshness, mock scenarios |
| `adjustment` | `adapter: mock` or `align_to_table`, and how to call the script |
| `vla` | `adapter: mock` or `lerobot_rollout`, checkpoint, robot arguments, rollout duration |
| `verification` | `operator` or `simulated` for the cups-cleared and travel-readiness checks |
| `recovery` | Whether to return after a failure at the table |
| `safety` | `allow_real_motion` |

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
and `inject_stale: true` adds stale responses that must be ignored.

### Running on the real robot

`config/robot.example.yaml` selects the real adjustment and the real VLA with mock navigation. **It has never
been run on the robot**, and with mock navigation the robot does not drive to the table: place it there by hand.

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
VLA mock. The camera must be connected. The stage is then reported as simulated.

## Logs

| Path | Content |
| --- | --- |
| `logs/tasks/<task_id>.jsonl` | Every event of one task: requests, responses, ignored responses, stages, result |
| `logs/subprocess/<task_id>_adjustment.log`, `..._vla.log` | Output of the alignment script and the rollout |
| `runtime/motion_block.json` | The motion block, when set |
| `runtime/task.lock` | The one-task-at-a-time lock |

## Tests

```bash
.venv/bin/python -m pytest              # 65 tests, about 15 s, no hardware
.venv/bin/python -m pytest -m "not ollama"   # skip the one test that calls the real Ollama server
```

All full-pipeline tests use the mocks. The subprocess adapters are tested against fake scripts that reproduce the
real scripts' exit codes and output lines.
