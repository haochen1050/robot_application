# Integration status

What is actually integrated, what is simulated, and what is only proposed. Written 2026-11-16, updated 2026-11-17.

**Nothing in this repository has been run on the robot.** No serial ports or cameras were attached to the
machine during development (`/dev/ttyACM*` did not exist).

## Summary

| Part | Status | Detail |
| --- | --- | --- |
| Command parsing (Ollama + `qwen3:8b`) | **Actual** | Runs against the local Ollama server. Checked with real model calls |
| Validation, orchestrator, task log, interlocks | **Actual** | Application code, covered by the tests |
| Adjustment adapter | **Actual, not run on hardware** | Wraps `align_to_table.py` unchanged. The real script was started through the adapter in dry-run and accepted the arguments; with `--no-head` it got as far as opening the camera, which was not attached |
| VLA adapter | **Actual, started without a robot** | Wraps `lerobot-rollout`. The real command was started with the adapter's arguments: they were accepted and the model loaded, then it stopped at a gated tokenizer download, before connecting to any robot |
| pi0.5 model | **Downloaded, loads on the GPU** | `lerobot/pi05_base`, the generic base model. Not trained for XLeRobot or for cups |
| Head-less robot type `xlerobot_nohead` | **Actual, not run on hardware** | `plugins/lerobot_robot_xlerobot_nohead`, tested against fake motor buses only |
| Navigation adapter | **Simulated** | Mock only. Selected by default and labelled as mock everywhere |
| Navigation contract, start reference, handover guarantee | **Proposed** | Defined here for the future navigation integration. See [NAVIGATION_CONTRACT.md](NAVIGATION_CONTRACT.md) |
| Real navigation adapter | **Placeholder** | `navigation.adapter: real` fails at startup with an explanation |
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

"VLA repository" in the project README is an instruction to download a pi0.5 model. The runtime that can execute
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

## Missing capabilities

| Capability | Why it matters | What is done instead |
| --- | --- | --- |
| A signal that all cups are cleared | A finished rollout proves nothing | The operator is asked. Yes continues; no or no answer fails the task at `VERIFY_CLEARED` |
| Stowing the arms, and knowing they are stowed | Driving with an arm over the table is unsafe | The operator is asked before the return. No or no answer fails at `PREPARE_FOR_TRAVEL` and the robot stays |
| Navigation | Steps 3, 4, 10 and 11 | Mock, behind the real interface |
| Start-pose capture and return | Step 2 and 10 | Proposed contract, simulated by the mock |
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
| `robot_application` (this one) | Everything except the original `README.md`, which is unchanged: `src/robot_app/`, `plugins/`, `tests/`, `config/`, `docs/`, `pyproject.toml`, `.gitignore`, a `.venv`, and `models/pi05_base/` |
| `XLeRobot` (adjustment, lerobot runtime) | **No files edited.** Packages were installed into its `.venv` (listed under "What is missing before a real run"). It had uncommitted changes before this work started; they were left alone |
| VLA | Model downloaded into `models/pi05_base/`. No code |
| Ollama (external service) | `qwen3:8b` pulled |
| `room-map-v1.0.0` | **None.** Seen next to this repository. It contains a map simulator with a planner and Qwen3 navigation parsing. The project README says navigation is unavailable, so it was not used |

## Test results

`.venv/bin/python -m pytest`: **65 passed** in about 15 s (Python 3.12, 2026-11-17). One runs the 10 tests of the
head-less robot plugin inside the XLeRobot environment. One of them calls the real
Ollama server and is skipped if it is not available.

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
| Navigation-only commands | `test_navigation_only_command_only_navigates`, `test_navigation_only_failure_is_reported` |

Also covered: concurrent tasks, the motion block surviving a restart, the contract examples from the README,
command validation, the real-motion gate, and both subprocess adapters against fake scripts.

Checked by hand, beyond the tests:

- Nine commands parsed by the real `qwen3:8b`, including "please head over to table b", "clear every mug from
  table A", and refusals for "a cup", "table Z", "plates", no table, and a non-task. All gave the expected result.
- The mock pipeline from the command line, success and timeout with unconfirmed cancel, including the motion
  block refusing the next task.
- The real `align_to_table.py` in dry-run, through the adapter without `--no-head` (stopped at "No saved head
  pose") and directly with `--no-head` (stopped at the missing camera, "No device connected").

- The real `lerobot-rollout` with `--robot.type=xlerobot_nohead` and no robot attached, as described above.

Not tested: anything on hardware, a rollout past the tokenizer download, connecting to motors or cameras.
